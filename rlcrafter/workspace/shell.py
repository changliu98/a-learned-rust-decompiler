"""A general shell inside training, isolated from evaluator state and peers."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

from ..sandbox.container import DIRECT_ENVIRONMENT

# The image's toolchain environment, as the direct sandbox level passes it (DESIGN 20.28):
# the engine, metrics and Oxidizer-eval binaries beside the compilers. The coreutils source
# path is the oracle's data, not a tool, and stays out as before.
ENVIRONMENT = tuple(sorted((set(DIRECT_ENVIRONMENT) - {'RLCRAFTER_COREUTILS_SRC'})
                           | {'LANG', 'LC_ALL', 'LD_LIBRARY_PATH', 'RUSTUP_TOOLCHAIN'}))


def environment(source=os.environ):
    """The image's toolchain environment for a shell command, with the LLVM tools by their plain names.

    The image keeps LLVM's unversioned tools (llvm-objdump, clang, opt, ...) in RLCRAFTER_LLVM_BIN, off its
    PATH; run_toolchain appends that directory (sandbox/container.py ``_with_llvm_path``) and so does this
    shell, after everything already on PATH, so no other name changes meaning."""
    env = {k: v for k, v in source.items() if k in ENVIRONMENT}
    llvm = env.get('RLCRAFTER_LLVM_BIN')
    if llvm:
        env['PATH'] = (env.get('PATH') or os.defpath) + ':' + llvm
    return env


def command(workspace, script, *, app=Path('/rlcrafter'), training=Path('/training')):
    workspace = Path(workspace).resolve()
    args = [str(app / 'toolchain/fs-isolate'), '--local-ipc', '--job-signals']
    # No /state, /proc, /sys, host checkout, home, credentials or Docker socket.
    # /opt/coreutils is hidden by the mandatory training-container preflight.
    roots = [app, training, Path('/usr'), Path('/bin'), Path('/lib'), Path('/lib64'),
             Path('/opt'), Path('/etc'), Path('/dev/null'), Path('/dev/urandom')]
    # The one exception, read-only: training's current-source rustmetrics build (RLCRAFTER_RUSTMETRICS_TARGET,
    # the state's cache/rustmetrics), so emit.rust_spans and the readability modules a command imports run the
    # build evaluation runs; that variable alone pointed into the hidden /state (DESIGN 20.144).
    target = os.environ.get('RLCRAFTER_RUSTMETRICS_TARGET')
    if target:
        roots.append(Path(target))
    for root in roots:
        if root.exists():
            args.extend(('--ro', str(root)))
    args += ['--rw', str(workspace), '--', '/bin/bash', '--noprofile', '--norc', '-c', script]
    return args


def run(workspace, request, artifacts, stopped, *, cancel=lambda: False):
    from ..training_isolation import require_training_runtime
    require_training_runtime()
    if not isinstance(request.get('command'), str) or not request['command'].strip():
        raise ValueError('shell command must be nonempty text')
    seconds = request.get('seconds', 0)
    if type(seconds) not in (int, float) or seconds < 0:
        raise ValueError('seconds must be nonnegative; zero means until completion or cancellation')
    workspace, artifacts = Path(workspace), Path(artifacts)
    workspace.mkdir(parents=True, exist_ok=True)
    from .files import open_directory
    for name in ('tmp', 'home', 'cargo'):
        descriptor = open_directory(workspace, name, create=True)
        try:
            if name == 'cargo':
                for child in ('registry', 'git'):
                    try:
                        os.symlink('/opt/cargo/' + child, child, dir_fd=descriptor)
                    except FileExistsError:
                        pass
        finally:
            os.close(descriptor)
    env = environment()
    env.update(HOME=str(workspace / 'home'), TMPDIR=str(workspace / 'tmp'),
               CARGO_HOME=str(workspace / 'cargo'), CARGO_TARGET_DIR=str(workspace / 'target'),
               CARGO_NET_OFFLINE='true', PYTHONPATH='/rlcrafter', PYTHONDONTWRITEBYTECODE='1')
    started = time.monotonic()
    reason = None
    if stopped() or cancel():
        return dict(status='stopped' if stopped() else 'cancelled', returncode=None, seconds=0)
    with (artifacts / 'stdout').open('wb') as out, (artifacts / 'stderr').open('wb') as err:
        process = subprocess.Popen(command(workspace, request['command']), cwd=workspace, env=env,
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        try:
            while process.poll() is None:
                if stopped() or cancel() or (seconds and time.monotonic() - started >= seconds):
                    reason = 'stopped' if stopped() else 'cancelled' if cancel() else 'timeout'
                    break
                try:
                    process.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            # The trusted isolator supervises the whole session, including
            # children that changed process group. Let it kill and reap them;
            # killing the supervisor itself would abandon that cleanup.
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            process.wait()
    return dict(returncode=process.returncode, status=reason or 'finished',
                seconds=time.monotonic() - started, stdout_bytes=(artifacts / 'stdout').stat().st_size,
                stderr_bytes=(artifacts / 'stderr').stat().st_size,
                output='complete streams retained; page stdout and stderr artifacts')
