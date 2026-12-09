"""The evaluator process: a shared team's function programs and oracle readings (DESIGN 20.107).

Chang, 2026-10-31: "run batch eval in a separate process", including the
learners' own evaluations.  On 2026-10-31 a background 192-input cohort check
put 128 evaluation threads into the free-threaded process that also ran the
four learner controllers: tool calls whose own work took 0.1-0.2 s waited 50-67 s
to be accepted and about 58 s to regain the native gate, and no controller
finished a turn from 19:08:25 to 19:11:10.

The native learner process (``rlcrafter.cli`` with ``--llm-team``) starts one
long-lived evaluator with its own arguments before it loads the round's input,
so both loads overlap.  The evaluator loads the same input, oracle and shipped
rules and then serves two kinds of call over a private socket:

* ``evaluate``: ``perfunction.run_functions`` over the program a caller sends
  (its sources and revision, rebuilt here and verified), with this process's
  own completed-program reuse.  The completed graphs return as linked views
  (``workspace/handoff.py``).
* the oracle's readings (``judge_runs``, ``grade_readability``, ``_judge_level``)
  over emitted levels, with no graph.

Everything else -- the conversations, the native gate, the workspace ledger and
lanes, tool state, rendering, publication of the oracle's findings into the
caller's graphs, and queries of retained graphs -- stays in the learner process
(``LLMTools._evaluate`` and ``RemoteJudge``).  The evaluator runs at a lower
CPU priority and asks to be the kernel's first out-of-memory victim.  A call
the evaluator could not finish fails by name (``EvaluatorLost``).  After an
out-of-memory kill the client starts a new evaluator within the supervisor's
restart budget (``oom_restarts`` per ``oom_window_seconds``); past it, or after
any other exit, the team fails as a native crash does.  The evaluator ends with
STOP or when the learner process closes its socket.

The evaluator is its own process group with its own scratch directory (its
``TMPDIR``, under the client's import root): when it ends, however it ends,
the client kills what remains of the group -- a FlowLog stage or a Cargo build
it started -- and removes the scratch, so neither an out-of-memory kill nor a
stop strands its knowledge snapshots and engine work directories.  The import
root, holding the links the learner process still reads, goes with the learner
process: the client holds a lock on it for its lifetime and removes it when
closed, and a root whose lock nobody holds (its learner process was killed, or
its container stopped) is removed by the next client that starts beside it
(``sweep_stale_scratch``).  An out-of-memory kill is also reported to the workspace's memory
ledger before the lost calls fail, so the evaluations it ended fail as
``OutOfMemory`` by name, the opening or cohort measurement lost with it is not
measured again at that revision automatically, and every learner is told once
which relations held the memory, exactly as for a kill of the native process.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import itertools
import json
import os
from pathlib import Path
import pickle
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from . import handoff

_HEADER = 8
_CALLS = ("input", "evaluate", "judge_runs", "grade_readability", "judge_level")
_CLOSE_GRACE = 5.0   # seconds an evaluator asked to stop gets before its group is killed
_SCRATCH_PREFIX = "rlcrafter-evaluator-"   # a client's import root and its evaluators' scratch, in TMPDIR


def sweep_stale_scratch(directory=None) -> list[dict]:
    """Remove the evaluator scratch roots in ``directory`` (TMPDIR) whose owner no longer runs.

    A client holds an exclusive lock on its root for its lifetime; the lock dies with
    its process, so a root whose lock can be taken belongs to nobody -- a learner
    process that was killed or a container that was stopped left it.  Returns what
    was removed: path, files and bytes.
    """
    directory = Path(directory or tempfile.gettempdir())
    removed = []
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return removed
    for entry in entries:
        if not entry.name.startswith(_SCRATCH_PREFIX) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            fd = os.open(entry, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue   # its owner still runs
            files = size = 0
            for root, _, names in os.walk(entry):
                for name in names:
                    files += 1
                    try:
                        size += os.lstat(os.path.join(root, name)).st_size
                    except OSError:
                        pass
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(dict(path=str(entry), files=files, bytes=size))
        finally:
            os.close(fd)
    return removed


# ------------------------------------------------------------------ framing


def _send(sock: socket.socket, lock: threading.Lock, message, *, timeout=None) -> None:
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    deadline = None if timeout is None else time.monotonic() + timeout
    acquired = lock.acquire() if deadline is None else lock.acquire(timeout=max(0, deadline - time.monotonic()))
    if not acquired:
        raise TimeoutError('transport send lock did not become available before shutdown deadline')
    try:
        for payload in (len(data).to_bytes(_HEADER, 'big'), data):
            if deadline is None:
                sock.sendall(payload)
                continue
            view = memoryview(payload)
            while view:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [sock], [], remaining)[1]:
                    raise TimeoutError('transport send exceeded shutdown deadline')
                try:
                    sent = sock.send(view, socket.MSG_DONTWAIT)
                except BlockingIOError:
                    continue
                if not sent:
                    raise ConnectionError('transport closed during send')
                view = view[sent:]
    finally:
        lock.release()


def _exact(sock: socket.socket, size: int) -> bytes | None:
    chunks, remaining = [], size
    while remaining:
        chunk = sock.recv(min(remaining, 1 << 22))
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _receive(sock: socket.socket):
    header = _exact(sock, _HEADER)
    if header is None:
        return None
    data = _exact(sock, int.from_bytes(header, "big"))
    return None if data is None else pickle.loads(data)


def backend_identity(backend) -> str:
    """A backend as both processes name it: its CLI name or its class's qualified name."""
    if isinstance(backend, str):
        return backend
    return f"{getattr(backend, '__module__', '')}.{getattr(backend, '__qualname__', type(backend).__qualname__)}"


# ------------------------------------------------------------------ client


class EvaluatorLost(RuntimeError):
    """The evaluator process ended before it answered this call.

    ``out_of_memory`` says the kernel's out-of-memory killer ended it, and
    ``record`` is then the kill as the memory ledger recorded it (DESIGN 20.37).
    """

    def __init__(self, message: str, *, out_of_memory: bool = False, record: dict | None = None):
        super().__init__(message)
        self.out_of_memory, self.record = bool(out_of_memory), record


class _Incarnation:
    def __init__(self, process, sock, kills, *, scratch=None, group=False):
        self.process, self.sock, self.kills = process, sock, kills
        # Set only for a process this client spawned: its scratch directory and
        # whether it leads its own process group (what the client may kill).
        self.scratch, self.group = scratch, group
        self.send_lock = threading.Lock()
        self.ready = threading.Event()
        self.info: dict | None = None
        self.pending: dict[int, Future] = {}
        self.lock = threading.Lock()
        self.lost: str | None = None
        self.ended = threading.Event()
        self.inputs = set()
        self.input_lock = threading.Lock()


class EvaluatorClient:
    """The learner process's handle on its evaluator: start, call, restart, stop."""

    def __init__(self, native_argv, *, budget=(3, 3600.0), on_fatal=None, on_out_of_memory=None, python=None):
        self.native_argv = [str(item) for item in native_argv]
        self.python = python or sys.executable
        self.restarts, self.window = int(budget[0]), float(budget[1])
        self.on_fatal = on_fatal
        self.on_out_of_memory = on_out_of_memory
        self._imports_root = tempfile.TemporaryDirectory(prefix=_SCRATCH_PREFIX, ignore_cleanup_errors=True)
        # Held for the client's lifetime: the root is nobody's once this process is gone.
        self._scratch_lock = os.open(self._imports_root.name, os.O_RDONLY)
        fcntl.flock(self._scratch_lock, fcntl.LOCK_EX)
        self.swept = sweep_stale_scratch(Path(self._imports_root.name).parent)
        self.imports = handoff.Imports(self._imports_root.name)
        self.ids = itertools.count(1)
        self.lock = threading.Condition()
        self.current: _Incarnation | None = None
        self.losses: list[float] = []
        self.fatal: str | None = None
        self.closing = False
        self._close_lock = threading.Lock()
        self._stop_reaper = None
        self.started = 0

    # -- lifecycle

    def start(self) -> "EvaluatorClient":
        with self.lock:
            self._spawn()
        return self

    def _spawn(self) -> None:
        from ..pipeline.memory import oom_kills
        scratch = Path(self._imports_root.name) / f"scratch-{self.started + 1}"
        scratch.mkdir()
        parent, child = socket.socketpair()
        command = [self.python, "-u", "-m", "rlcrafter.workspace.evaluator", "--fd", str(child.fileno()),
                   "--imports", str(self.imports.directory), "--", *self.native_argv]
        # Its own scratch (knowledge snapshots, engine work directories) on the
        # same filesystem as the import root, so a completed graph links across;
        # its own session, so what it started can be ended with it.
        environment = dict(os.environ, TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch))
        try:
            process = subprocess.Popen(command, pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                                       close_fds=True, start_new_session=True, env=environment)
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        finally:
            child.close()
        self._adopt(parent, process, oom_kills(), scratch=scratch, group=True)

    def _adopt(self, sock, process, kills=None, *, scratch=None, group=False) -> None:
        """Serve calls through ``sock`` to ``process`` (a started evaluator), from now on."""
        incarnation = _Incarnation(process, sock, kills, scratch=scratch, group=group)
        self.current = incarnation
        self.started += 1
        threading.Thread(target=self._read, args=(incarnation,), name="rlcrafter-evaluator-reader",
                         daemon=True).start()

    @staticmethod
    def _end(incarnation: _Incarnation, *, grace: float) -> int | None:
        """Wait ``grace`` seconds for the process to exit, then kill it; end what is left of its group."""
        try:
            code = incarnation.process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            incarnation.process.kill()
            code = None
        if incarnation.group:
            # The group's other members: a FlowLog stage or a Cargo build the
            # evaluator started and can no longer wait for.
            try:
                os.killpg(incarnation.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if code is None:
            try:
                code = incarnation.process.wait(timeout=max(grace, _CLOSE_GRACE))
            except subprocess.TimeoutExpired:
                # A kernel I/O wait can outlive SIGKILL. Do not block callers
                # forever or remove scratch that a live process still owns.
                pass
        return code

    def _read(self, incarnation: _Incarnation) -> None:
        reason = "the evaluator process closed its socket"
        try:
            while True:
                message = _receive(incarnation.sock)
                if message is None:
                    break
                if message[0] == "ready":
                    incarnation.info = message[1]
                    incarnation.ready.set()
                    with self.lock:
                        self.lock.notify_all()
                elif message[0] == "result":
                    _, identifier, ok, payload = message
                    with incarnation.lock:
                        future = incarnation.pending.pop(identifier, None)
                    if future is not None:
                        future.set_result((ok, payload))
                    future = payload = None
                # The blocking receive must not hold the preceding response.
                message = None
        except Exception as error:  # a malformed response must also release every waiting caller
            reason = f"the evaluator's socket failed: {type(error).__name__}: {error}"
        code = self._end(incarnation, grace=_CLOSE_GRACE if self.closing else 30.0)
        from ..pipeline.memory import oom_kills
        kills = oom_kills()
        oom = (code == -9 and kills is not None and incarnation.kills is not None and kills > incarnation.kills)
        reason = (f"the evaluator process was killed by the kernel's out-of-memory killer (exit {code})" if oom
                  else f"{reason}; the evaluator exited with status {code}")
        if incarnation.scratch is not None and incarnation.process.poll() is not None:
            shutil.rmtree(incarnation.scratch, ignore_errors=True)
        # What follows the loss is decided before the lost calls fail, so a
        # kill reaches the memory ledger before the jobs it ended report it.
        action, fatal = self._decide(incarnation, oom, reason)
        record = None
        if oom and action != "closing":
            record = dict(at=datetime.now(timezone.utc).isoformat(), epoch=time.time(), returncode=code,
                          pid=getattr(incarnation.process, "pid", None), before=incarnation.kills, after=kills,
                          action="restarted" if action == "restart" else "failed",
                          restarts_in_window=len(self.losses), limit=self.restarts, window=self.window,
                          reason=reason)
            if self.on_out_of_memory is not None:
                try:
                    self.on_out_of_memory(record)
                except Exception as error:  # noqa: BLE001 - the ledger never decides the loss
                    print(f"rlcrafter evaluator: out-of-memory record failed: {type(error).__name__}: {error}",
                          file=sys.stderr, flush=True)
        with incarnation.lock:
            incarnation.lost = reason
            pending, incarnation.pending = incarnation.pending, {}
        for future in pending.values():
            future.set_exception(EvaluatorLost(reason + "; this call has no result and was not repeated",
                                               out_of_memory=oom, record=record))
        incarnation.ready.set()
        try:
            incarnation.sock.close()
        except OSError:
            pass
        with self.lock:
            if action == "restart" and not self.closing:
                try:
                    self._spawn()
                except Exception as error:
                    self.fatal = fatal = f'could not restart the evaluator: {type(error).__name__}: {error}'
            self.lock.notify_all()
        incarnation.ended.set()
        if fatal is not None and self.on_fatal is not None:
            self.on_fatal("evaluator process failed: " + fatal)

    def _decide(self, incarnation, oom, reason) -> tuple[str, str | None]:
        """What follows a loss: ``restart`` (an out-of-memory kill within budget), ``fatal`` or ``closing``."""
        with self.lock:
            if self.closing or self.current is not incarnation:
                return "closing", None
            now = time.monotonic()
            self.losses = [at for at in self.losses if now - at < self.window] + [now]
            if oom and len(self.losses) <= self.restarts:
                return "restart", None
            why = ("out-of-memory kills exceeded the restart budget "
                   f"({self.restarts} per {self.window:.0f} s)" if oom else "it exited unexpectedly")
            self.fatal = f"{reason}; {why}"
            return "fatal", self.fatal

    def set_on_fatal(self, callback) -> None:
        """Report a loss the client cannot recover from; one that already happened is reported now."""
        with self.lock:
            self.on_fatal = callback
            fatal = self.fatal
        if fatal is not None and callback is not None:
            callback("evaluator process failed: " + fatal)

    def set_on_out_of_memory(self, callback) -> None:
        """Record each out-of-memory kill of the evaluator (the workspace's memory ledger)."""
        with self.lock:
            self.on_out_of_memory = callback

    def _ready(self) -> _Incarnation:
        with self.lock:
            while True:
                if self.fatal is not None:
                    raise EvaluatorLost(self.fatal)
                if self.closing:
                    raise EvaluatorLost("the evaluator was stopped")
                incarnation = self.current
                if incarnation is not None and incarnation.info is not None and incarnation.lost is None:
                    return incarnation
                self.lock.wait(1.0)

    def info(self) -> dict:
        return dict(self._ready().info)

    def serves(self, module) -> bool:
        """Bind another immutable batch from the same frozen inventory on demand."""
        from ..agent.inputs import _source_digest
        from ..reader.training import Batch
        try:
            digest = _source_digest(module)
        except Exception:  # noqa: BLE001 - an input without a digest is evaluated in place
            return False
        incarnation = self._ready()
        with incarnation.input_lock:
            if digest == incarnation.info.get('digest') or digest in incarnation.inputs:
                return True
            if not isinstance(module, Batch) or str(Path(module.source_name).resolve()) != incarnation.info.get('training'):
                return False
            self.call('input', dict(input=digest, labels=[item.label for item in module.binaries]))
            incarnation.inputs.add(digest)
            return True

    def close(self, reason="stopped", *, grace: float = _CLOSE_GRACE) -> None:
        """Stop the evaluator and end it: its in-flight calls fail as lost, no restart follows.

        The evaluator is asked to stop and given ``grace`` seconds to exit;
        then it and what remains of its group are killed.  Nothing it still
        held is needed: its results are with the learner process or lost with
        the stop.  Its scratch goes with it, so a stop strands no snapshot.
        """
        incarnation = self._request_stop(reason)
        with self._close_lock:
            if incarnation is not None and incarnation.group:
                self._end(incarnation, grace=grace)
            if incarnation is None or incarnation.process.poll() is not None:
                self._release_root()

    def _request_stop(self, reason):
        """Cancel calls and break transport I/O without acquiring its send lock.

        EOF makes the server set its stop event. SHUT_RDWR also wakes a client
        sender blocked behind a large request/result, so the kill grace always
        starts. No cooperative message has to fit through a blocked channel.
        """
        with self.lock:
            self.closing = True
            incarnation = self.current
            self.lock.notify_all()
        if incarnation is not None:
            with incarnation.lock:
                incarnation.lost = f'the evaluator was stopped: {reason}'
                pending, incarnation.pending = incarnation.pending, {}
            for future in pending.values():
                future.set_exception(EvaluatorLost(incarnation.lost + '; this call has no result and was not repeated'))
            incarnation.ready.set()
            try:
                incarnation.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return incarnation

    def _release_root(self) -> None:
        """Remove the import root (its links, any scratch left in it) and release its lock."""
        self._imports_root.cleanup()
        if self._scratch_lock is not None:
            os.close(self._scratch_lock)
            self._scratch_lock = None

    def stop(self, reason="stopped") -> None:
        """Terminal cancellation; reap the owned process without delaying STOP delivery."""
        self._request_stop(reason)
        with self.lock:
            if self._stop_reaper is None:
                self._stop_reaper = threading.Thread(target=self.close, args=(reason,),
                                                     name='rlcrafter-evaluator-stop', daemon=True)
                self._stop_reaper.start()

    # -- calls

    def call(self, kind: str, request: dict):
        if kind not in _CALLS:
            raise ValueError(f"unknown evaluator call: {kind}")
        from ..pipeline import phase
        from ..pipeline.function_queue import current_request
        data = handoff.dumps(dict(request, _phase_round=phase.current_round(),
                                  _function_request=current_request()), drop=True)
        incarnation = self._ready()
        identifier = next(self.ids)
        future: Future = Future()
        with incarnation.lock:
            if incarnation.lost is not None:
                raise EvaluatorLost(incarnation.lost)
            incarnation.pending[identifier] = future
        try:
            _send(incarnation.sock, incarnation.send_lock, ("call", identifier, kind, data))
        except OSError as error:
            with incarnation.lock:
                incarnation.pending.pop(identifier, None)
            raise EvaluatorLost(f"the evaluator's socket failed: {error}") from error
        data = None
        ok, payload = future.result()
        try:
            value = handoff.loads(payload, imports=self.imports)
        except Exception as error:  # noqa: BLE001 - an answer this process cannot read is reported by name
            raise handoff.RemoteError(type(error).__name__,
                                      f"the evaluator's {kind} answer could not be read here: {error}") from error
        if not ok:
            raise value
        return value


class RemoteJudge:
    """The oracle as the learner process asks it: readings run in the evaluator, the rest here.

    Publication of the findings into the caller's graphs (``judge._publish``)
    stays with the caller; the requests carry emitted levels, never a graph.
    """

    def __init__(self, local, client: EvaluatorClient):
        self._local, self._client = local, client

    def judge_runs(self, runs, *, source="", tool="", levels=None):
        return self._client.call("judge_runs", dict(runs=list(runs), source=source, tool=tool,
                                                    levels=None if levels is None else tuple(levels)))

    def grade_readability(self, *args, **kwargs):
        return self._client.call("grade_readability", dict(args=args, kwargs=kwargs))

    def _judge_level(self, *args, **kwargs):
        return self._client.call("judge_level", dict(args=args, kwargs=kwargs))

    def __getattr__(self, name):
        return getattr(self._local, name)


_CLIENT: EvaluatorClient | None = None


def attach(client: EvaluatorClient | None) -> None:
    """Make ``client`` this process's evaluator (``LLMTools._evaluate`` asks it)."""
    global _CLIENT
    _CLIENT = client


def attached() -> EvaluatorClient | None:
    return _CLIENT


def budget_of(team: dict) -> tuple[int, float]:
    """The supervisor's out-of-memory restart budget, as the team runtime file carries it."""
    return int(team.get("oom_restarts", 3)), float(team.get("oom_window_seconds", 3600))


# ------------------------------------------------------------------ server


class Server:
    """The evaluator's side: one loaded input, oracle and rule tree; calls served on worker threads."""

    def __init__(self, sock, *, imports, module, oracle, rules, backend, stop_paths=(), deadline_epoch=None,
                 training=None):
        from ..agent.inputs import _source_digest
        from ..limits import get as get_limit
        from ..pipeline.reuse import CompletedPrograms
        self.sock, self.imports = sock, Path(imports)
        self.module, self.oracle, self.rules, self.backend = module, oracle, rules, backend
        self.digest = _source_digest(module)
        self.training = training
        self.modules = {self.digest: module}
        self.input_lock = threading.Lock()
        self.stop_paths = tuple(str(path) for path in stop_paths or ())
        self.deadline_epoch = deadline_epoch
        self.stop_event = threading.Event()
        self.send_lock = threading.Lock()
        self.evaluations = CompletedPrograms(get_limit("pipeline.completed_programs"), stopped=self.stopped)
        self.programs: OrderedDict = OrderedDict()
        self.programs_lock = threading.Lock()
        from .requests import RequestThreads
        self.pool = RequestThreads('evaluator-request')

    def stopped(self) -> bool:
        return (self.stop_event.is_set() or any(Path(path).exists() for path in self.stop_paths)
                or (self.deadline_epoch is not None and time.time() >= self.deadline_epoch))

    def serve(self) -> int:
        _send(self.sock, self.send_lock, ("ready", dict(pid=os.getpid(), digest=self.digest,
                                                       training=str(self.training.path) if self.training is not None else None,
                                                       backend=backend_identity(self.backend),
                                                       rules=str(self.rules), tmp=tempfile.gettempdir())))
        try:
            while True:
                message = _receive(self.sock)
                if message is None:
                    break   # the learner process is gone
                if message[0] == "stop":
                    self.stop_event.set()
                elif message[0] == "call":
                    self.pool.submit(self._call, *message[1:])
                message = None
        finally:
            self.stop_event.set()
            self.pool.shutdown(wait=False, cancel_futures=True)
        return 0

    def _call(self, identifier, kind, payload) -> None:
        try:
            request = handoff.loads(payload)
            payload = None
            from ..pipeline import phase
            from ..pipeline.function_queue import request_scope
            with phase.round_scope(request.pop('_phase_round', None)), \
                    request_scope(**request.pop('_function_request', {})):
                value = self._request(kind, request)
            data, ok = handoff.dumps(value, directory=self.imports), True
        except BaseException as error:  # noqa: BLE001 - every failure returns to its caller by name
            data, ok = handoff.dumps_error(error), False
        try:
            _send(self.sock, self.send_lock, ("result", identifier, ok, data))
        except OSError:
            pass

    def _request(self, kind, request):
        if kind == 'input':
            from ..agent.inputs import _source_digest
            with self.input_lock:
                if request['input'] not in self.modules:
                    if self.training is None:
                        raise ValueError('evaluator has no frozen inventory for this input')
                    module = self.training.select(request['labels'])
                    if _source_digest(module) != request['input']:
                        raise ValueError('evaluator input differs from the accepted immutable input')
                    self.modules[request['input']] = module
            return dict(input=request['input'])
        if kind == 'evaluate':
            return self.evaluate(request)
        if kind == 'judge_runs':
            return self.oracle.judge_runs(request['runs'], source=request['source'], tool=request['tool'],
                                          levels=request['levels'])
        if kind == 'grade_readability':
            return self.oracle.grade_readability(*request['args'], **request['kwargs'])
        if kind == 'judge_level':
            return self.oracle._judge_level(*request['args'], **request['kwargs'])
        raise ValueError(f'unknown evaluator call: {kind}')

    def program(self, spec: dict):
        """The caller's program, rebuilt from its sources and checked against its revision."""
        from ..engine.engine import load_program_sources
        revision = spec["revision"]
        with self.programs_lock:
            found = self.programs.get(revision)
            if found is not None:
                self.programs.move_to_end(revision)
                return found
        # Exactly as the caller's program was built: its own rule directory, or none.
        program = load_program_sources(spec["sources"], rule_directory=spec.get("rule_directory") or None)
        if program.revision != revision:
            raise ValueError(f"the evaluator rebuilt revision {program.revision}, not the caller's {revision}; "
                             "the two processes disagree about the rule tree or pipeline policy")
        with self.programs_lock:
            self.programs[revision] = program
            while len(self.programs) > 8:
                self.programs.popitem(last=False)
        return program

    def evaluate(self, request: dict):
        from ..limits import fingerprint as limits_fingerprint
        from ..pipeline import memory as memory_watch, perfunction
        from ..pipeline.decompiler import Decompiler
        with self.input_lock:
            module = self.modules.get(request['input'])
        if module is None:
            raise ValueError("the evaluator does not hold the caller's immutable input")
        spec = request["decompiler"]
        if spec["backend"] != backend_identity(self.backend):
            raise ValueError(f"the evaluator's backend is {backend_identity(self.backend)}, not {spec['backend']}")
        program = self.program(request["program"])
        evidence = spec.get("optimization_evidence")

        def make():
            return Decompiler(self.rules, backend=self.backend, max_facts=spec["max_facts"],
                              max_derivations=spec["max_derivations"],
                              oracle=None, program=program,
                              evaluation_mode=spec["evaluation_mode"],
                              optimization_evidence=None if evidence is None else Path(evidence))

        reuse = self.evaluations if request.get("reuse") else None
        # The caller's key, as LLMTools._evaluate forms it, with this process's backend object.
        reuse_key = ((program.revision, self.backend, spec["max_facts"], spec["max_derivations"],
                      spec["evaluation_mode"], limits_fingerprint(),
                      tuple(sorted((key, value) for key, value in os.environ.items()
                                   if key.startswith("RLCRAFTER_"))))
                     if reuse is not None else None)
        with ExitStack() as scope:
            sink = request.get("sink")
            if sink:
                scope.enter_context(memory_watch.samples_into(sink["directory"], **sink["evaluation"]))
            if request.get("label"):
                scope.enter_context(memory_watch.evaluating(**request["label"]))
            return perfunction.run_functions(make, module, list(request["names"]), reuse=reuse,
                                             reuse_key=reuse_key, stopped=self.stopped)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rlcrafter.workspace.evaluator",
                                     description="The evaluator process of a shared native team (DESIGN 20.107).")
    parser.add_argument("--fd", type=int, required=True, help="the socket inherited from the learner process")
    parser.add_argument("--imports", type=Path, required=True, help="the learner process's import directory")
    parser.add_argument("native", nargs=argparse.REMAINDER, help="-- and the native CLI's own arguments")
    options = parser.parse_args(argv)
    native = options.native[1:] if options.native[:1] == ["--"] else options.native
    sock = socket.socket(fileno=options.fd)
    try:
        os.nice(10)
    except OSError:
        pass
    from ..pipeline.memory import prefer_victim
    prefer_victim(1000)
    from .. import cli
    from ..agent.judge import RustJudge
    args = cli._parser().parse_args(native)
    if args.train is None:
        print("rlcrafter evaluator: a shared team's evaluator serves a --train round", file=sys.stderr)
        return 2
    os.environ["RLCRAFTER_READABILITY_THRESHOLD"] = repr(float(args.readability_threshold))
    backend = cli._datalog_backend(args.datalog_backend)
    rules = args.rules or cli.STEP_DIRECTORY
    corpus = args.check_corpus or args.train or cli._pool_check_corpus(args.llm_repo, args.llm_track)
    records = cli._corpus_records(args.corpus_records, corpus)
    oracle = RustJudge(records, track=args.llm_track or "cli") if records is not None else None
    from ..reader.training import TrainingSet
    training = TrainingSet.load(args.train)
    loaded = cli._draw_training_batch(
        args.train.resolve(), functions=tuple(args.function), batch_functions=args.batch_functions,
        seed=cli._track_seed(args.llm_track) + args.function_seed * 2_654_435_761, training=training)
    team = json.loads(args.llm_team.read_text()) if args.llm_team is not None else {}
    server = Server(sock, imports=options.imports, module=loaded.llvm, oracle=oracle, rules=rules, backend=backend,
                    stop_paths=team.get("stop_paths") or (), deadline_epoch=team.get("deadline_epoch"), training=training)
    print(f"rlcrafter evaluator: pid {os.getpid()} serves {len(loaded.llvm.inputs)} function input(s)",
          file=sys.stderr, flush=True)
    return server.serve()


__all__ = ["EvaluatorClient", "EvaluatorLost", "RemoteJudge", "Server", "attach", "attached", "backend_identity",
           "budget_of", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
