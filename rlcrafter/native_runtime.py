"""Resident native CLI process, owned by the existing authorized supervisor.

Controllers still close one cumulative batch at a time. The workspace, input
reader and evaluator live until STOP, a failure, or the end of the schedule.
The supervisor remains outside this process and keeps its clock/OOM policy.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import threading
import time


class Runtime:
    def __init__(self):
        self.workspace = None
        self.repositories = {}
        self.training_sets = {}
        self.oracles = {}

    def repository(self, directory, shipped_rules, *, track=None):
        from .rulebase.repository import RuleRepository
        key = (str(Path(directory).resolve()), str(Path(shipped_rules).resolve()), track)
        if key not in self.repositories:
            self.repositories[key] = RuleRepository(directory, shipped_rules, track=track)
        return self.repositories[key]

    def training(self, path):
        from .reader.training import TrainingSet
        path = Path(path).resolve()
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        old = self.training_sets.get(path)
        if old is None or old[0] != identity:
            self.training_sets[path] = (identity, TrainingSet.load(path))
        return self.training_sets[path][1]

    def oracle(self, records, track):
        from .agent.judge import RustJudge
        key = (str(Path(records).resolve()), track)
        if key not in self.oracles:
            self.oracles[key] = RustJudge(records, track=track)
        return self.oracles[key]

    def close(self):
        from .workspace import evaluator
        if self.workspace is not None:
            self.workspace.close(wait=False)
        if evaluator.attached() is not None:
            evaluator.attached().close('native runtime ended')
            evaluator.attach(None)
        for repository in self.repositories.values():
            repository.release_track()


class NativeProcess:
    """A subprocess-compatible round result, keeping its child after success."""
    def __init__(self, *, python=sys.executable, cwd=None):
        self.python, self.cwd = python, cwd
        self.process = self.sock = None
        self.returncode = None
        self.running = False
        self.send_lock = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def run(self, command, *, env, log):
        from .workspace.evaluator import _send
        if self.running:
            raise RuntimeError('native round already running')
        if command[1:4] != ['-u', '-m', 'rlcrafter.cli']:
            raise ValueError('resident native process accepts the existing CLI command only')
        # Preserve exclusive log creation and the supervisor's exact argv.
        with Path(log).open('x') as stream:
            if self.process is None or self.process.poll() is not None:
                if self.sock is not None:
                    self.sock.close()
                parent, child = socket.socketpair()
                try:
                    self.process = subprocess.Popen(
                        [self.python, '-u', '-m', 'rlcrafter.native_runtime', '--fd', str(child.fileno())],
                        cwd=self.cwd, env=env, pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                        stdout=stream, stderr=subprocess.STDOUT)
                finally:
                    child.close()
                self.sock = parent
        environment = {k: v for k, v in env.items() if k.startswith('RLCRAFTER_PHASE_')}
        _send(self.sock, self.send_lock, ('run', command[4:], environment, str(Path(log).resolve())))
        self.running, self.returncode = True, None
        return self

    @property
    def pid(self):
        return self.process.pid if self.process is not None else None

    def wait(self, timeout=None):
        from .workspace.evaluator import _receive
        if not self.running:
            return self.returncode
        if not select.select([self.sock], [], [], timeout)[0]:
            raise subprocess.TimeoutExpired('native round', timeout)
        try:
            message = _receive(self.sock)
        except (ConnectionResetError, BrokenPipeError):
            message = None
        if message is None:
            self.returncode = self.process.wait(timeout=timeout)
        else:
            if message[0] != 'finished':
                raise RuntimeError('invalid resident native response')
            self.returncode = int(message[1])
        self.running = False
        return self.returncode

    def close(self):
        from .workspace.evaluator import _send, _CLOSE_GRACE
        if self.sock is not None:
            try:
                _send(self.sock, self.send_lock, ('close',), timeout=_CLOSE_GRACE)
            except OSError:
                pass
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.sock.close()
            self.sock = None
        if self.process is not None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    try:
                        self.process.wait(timeout=_CLOSE_GRACE)
                    except subprocess.TimeoutExpired:
                        pass


def main(argv=None):
    from . import cli
    from .pipeline import phase
    from .workspace.evaluator import _receive, _send
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fd', type=int, required=True)
    args = parser.parse_args(argv)
    sock = socket.socket(fileno=args.fd)
    runtime = Runtime()
    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, interrupted)
    send_lock = threading.Lock()
    rounds = 0
    try:
        while (request := _receive(sock)) is not None:
            if request[0] == 'close':
                break
            if request[0] != 'run':
                raise ValueError('invalid native request')
            _, native, environment, log = request
            if any(not name.startswith('RLCRAFTER_PHASE_') for name in environment):
                raise ValueError('native request may only update round telemetry')
            for name in tuple(os.environ):
                if name.startswith('RLCRAFTER_PHASE_'):
                    del os.environ[name]
            os.environ.update(environment)
            sys.stdout.flush()
            sys.stderr.flush()
            with open(log, 'a') as stream:
                os.dup2(stream.fileno(), 1)
                os.dup2(stream.fileno(), 2)
            started = time.monotonic()
            phase.note('native_round_start', reused_process=bool(rounds))
            code = cli.main(native, runtime=runtime)
            rounds += 1
            phase.note('native_round_end', returncode=code, seconds=time.monotonic() - started)
            sys.stdout.flush()
            sys.stderr.flush()
            _send(sock, send_lock, ('finished', code))
            if code:
                break  # failures never reuse a partially initialized runtime
    finally:
        runtime.close()
        sock.close()
    return 0


if __name__ == '__main__':
    code = 1
    try:
        code = main()
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else 1
    except BaseException:
        import traceback
        traceback.print_exc()
    finally:
        # STOP may leave cancelled Python executor threads; no next batch may
        # inherit them. Owned evaluator descendants were closed above.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
