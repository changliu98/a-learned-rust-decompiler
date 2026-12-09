"""Learner-authored reconstruction steps: complete Rust in and out, after emission, before the oracle.

A reconstruction step (DESIGN 20.224; "the optimization pass" until then, and still by its
control name, protocol ids and receipt) rewrites the complete Rust in the reconstruct phase.
Its implementation and relation bindings live in interfaces/*.yaml in RULES.log.
The framework supplies snapshots, isolation, validation and atomic publication;
it supplies no reconstruction algorithm. See contracts/reconstruction.md.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from ..kept import MISSING, Kept
from ..steps import Substep, SubstepError

VERSION = 'rlcrafter.rulebase.optimization.v1'
RECEIPT = 'optimization_receipt'
RUNNER = Path(__file__).with_name('optimization_runner.py')
ISOLATOR = Path(__file__).resolve().parents[2] / 'toolchain/fs_isolate.c'


def _memo_bound():
    from ..limits import get
    return int(get('pipeline.stage_memo_mib')) << 20


# What the isolated runner answered for one job (DESIGN 20.222; Chang, 2026-11-19: "Yes, memory only").
# A learner's Python stage is run on a job: its source, its typed input rows, its limits and, where
# its protocol has them, the binary and the syntax service. The same runner given the same job
# answered the same in all 6,298 repeats of the launch that was measured, and 582 to 624 of the 640
# stage runs of an evaluation were such repeats. The answer is kept as the text the runner wrote,
# under the digest of the job and the identity of every file the run reads; it is decoded and
# validated again on each use exactly as a fresh answer is. Only a complete, accepted answer is
# kept, nothing is written to disk, and pipeline.stage_memo_mib 0 runs every stage again.
_RUNS = Kept(_memo_bound)


def _reading_bound():
    from ..limits import get
    return int(get('pipeline.reading_cache_mib')) << 20


# Optimization sources that passed ``validate_source`` (DESIGN 20.222).
_LINTED = Kept(_reading_bound)


def _file_identity(path):
    state = os.stat(path)
    return (str(path), state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


@lru_cache(maxsize=1)
def environment_identity():
    """Bind the executing image, not just the human-readable tool versions."""
    from ..sandbox.container import sandbox_level, toolchain_receipt
    level, detail = sandbox_level()
    image = ''
    if level == 'docker':
        try:
            result = subprocess.run(['docker', 'image', 'inspect', detail, '--format', '{{.Id}}'],
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SubstepError(f'optimization cannot identify its toolchain image: {error}') from None
        if result.returncode or not result.stdout.strip().startswith('sha256:'):
            raise SubstepError('optimization cannot identify its toolchain image')
        image = result.stdout.strip()
    elif level == 'image':
        from ..training_isolation import require_training_runtime, IsolationError
        try:
            image = require_training_runtime()['image']
        except IsolationError as error:
            raise SubstepError(f'optimization requires training isolation or toolchain/run.sh --docker: {error}') from None
    return {'image': image, 'toolchain': toolchain_receipt(), 'boundary': level}


def specification(value):
    """Normalize an explicit implementation contract without executing its code."""
    from .rust_optimization import VERSIONS as RUST_VERSIONS, specification as rust_specification
    if isinstance(value, dict) and value.get('protocol') in RUST_VERSIONS:
        return rust_specification(value)
    raise SubstepError(f'a reconstruction step uses a protocol in {RUST_VERSIONS} (contracts/reconstruction.md)')


def validate_source(source):
    """Shared capability lint; execution still requires the isolated runner."""
    if not isinstance(source, str) or not source.strip():
        raise SubstepError('optimization source must be nonempty Python')
    # The lint reads the source text alone; a text that passed it passes it again (DESIGN 20.222).
    if _LINTED.get(source) is not MISSING:
        return
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise SubstepError(f'optimization source line {error.lineno}: {error.msg}') from None
    # This is a capability lint, not the isolation boundary or a determinism proof.
    from ..reader.extension import ALLOWED_MODULES, FORBIDDEN_NAMES
    allowed = ALLOWED_MODULES - {'capstone'}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or '']
            if any(n.split('.')[0] not in allowed for n in names) or getattr(node, 'level', 0):
                raise SubstepError(f'optimization source line {node.lineno}: import outside pure helper modules')
        if ((isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES)
                or (isinstance(node, ast.Attribute) and node.attr.startswith('__'))):
            raise SubstepError(f'optimization source line {node.lineno}: file/process/interpreter access is unavailable')
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'optimize']
    if len(functions) != 1:
        raise SubstepError('optimization source must define one optimize(snapshot) function')
    _LINTED.put(source, True, len(source))


def document(*, guideline, implementation):
    from ..steps import PASSES, _dump
    spec = specification(implementation)
    return _dump({'pass': PASSES[0], 'guideline': guideline,
                  'inputs': list(spec['inputs']), 'outputs': list(spec['outputs']),
                  'implementation': spec})


@dataclass(frozen=True, kw_only=True)
class OptimizationPass(Substep):
    """A reconstruction step's declaration; ``rust_optimization.RustOptimizationPass`` runs it after emission."""
    implementation: str

    @property
    def spec(self):
        return json.loads(self.implementation)


def measure(job, spec, *, encoded=None, timing=None, check_deadline=lambda: None, cancelled=None,
            artifacts=None, reuse=True):
    """Validate the input once, run one fresh bounded process, validate its output.

    Until 2026-10-31 two processes ran and their outputs were compared, which
    doubled every optimization pass's cost (Chang: no integrity checks unless
    necessary). The process may be spared for a job the runner already answered
    in this process (``execute``, DESIGN 20.222); its answer is validated here
    all the same.
    """
    from ..pipeline import budget
    from .rust_optimization import validate as validate_input, validate_output as validate_result
    timing = {} if timing is None else timing
    began = time.monotonic()
    runs = timing['runs'] = [{}]
    try:
        started = time.monotonic()
        try:
            before = validate_input(job['snapshot'], spec['inputs'], 'input', check_deadline=check_deadline)
        finally:
            timing['validate_input_seconds'] = time.monotonic() - started
        check_deadline()
        if encoded is None:
            started = time.monotonic()
            encoded = _json(job)
            timing['encoding_seconds'] = time.monotonic() - started

        def run(index):
            metrics = runs[index]
            started = time.monotonic()
            try:
                executing = time.monotonic()
                try:
                    if spec['language'] == 'datalog':
                        from . import datalog_reconstruction
                        output, isolation = datalog_reconstruction.execute(job, spec, cancelled=cancelled)
                    else:
                        output, isolation = execute(job, protocol=job['protocol'], encoded=encoded,
                                                    diagnostics=metrics, cancelled=cancelled, reuse=reuse)
                finally:
                    metrics['execution_seconds'] = time.monotonic() - executing
                    from .optimization_evidence import save_transcripts
                    saving = time.monotonic()
                    try:
                        save_transcripts(artifacts, metrics, run=index)
                    finally:
                        metrics['transcript_seconds'] = time.monotonic() - saving
                budget.check()
                validating = time.monotonic()
                try:
                    output = validate_result(output, job['snapshot'], spec, before, check_deadline=budget.check)
                finally:
                    metrics['validation_seconds'] = time.monotonic() - validating
                hashing = time.monotonic()
                digest = _digest(output)
                metrics['hash_seconds'] = time.monotonic() - hashing
                metrics['status'] = 'validated'
                return output, isolation, digest
            except BaseException as error:
                metrics.update(status='failed', error=str(error))
                raise
            finally:
                metrics['seconds'] = time.monotonic() - started

        started = time.monotonic()
        timing['parallel_runs'] = 1
        try:
            first = run(0)
        finally:
            timing['replay_wall_seconds'] = time.monotonic() - started
        check_deadline()
        return first
    finally:
        timing['measure_seconds'] = time.monotonic() - began


def build(name, declaration):
    spec = specification(declaration.get('implementation'))
    if set(declaration['inputs']) != set(spec['inputs']) or set(declaration['outputs']) != set(spec['outputs']):
        raise SubstepError(f'reconstruction step {name!r}: declared relations must exactly match implementation bindings')
    if declaration.get('vocabulary') or declaration.get('control', 'fixpoint') != 'fixpoint':
        raise SubstepError(f'reconstruction step {name!r} declares no vocabulary or Datalog control')
    from ..steps import STEP_PHASE
    from .rust_optimization import RustOptimizationPass
    return RustOptimizationPass(name=name, guideline=declaration['guideline'], step=STEP_PHASE,
                                role=declaration.get('role', 'analysis'), group=declaration.get('group', ''),
                                representation=declaration.get('representation', ''),
                                inputs=tuple(spec['inputs']), outputs=tuple(spec['outputs']),
                                publishes=(), controls=(RECEIPT,),
                                control='optimization', implementation=_json(spec))


def execute(job, *, runner=RUNNER, protocol=VERSION, compiler=False, encoded=None, diagnostics=None, cancelled=None,
            reuse=True):
    """Run inside the toolchain boundary with only the declared protocol's services.

    ``reuse`` admits the answer the runner already gave this job in this process (``_RUNS``). A replay
    a learner asks for passes False: it is their measurement of the code, and always runs.
    """
    from ..sandbox.container import sandbox_level, run_in_container, SandboxError
    level, detail = sandbox_level()
    from ..pipeline import budget
    seconds = min(job['limits']['seconds'], budget.remaining())
    budget.check()
    if cancelled is not None and cancelled():
        raise SubstepError('optimization cancelled')
    if compiler or job.get('language') == 'rust':
        from .imperative import NO_RUST
        raise SubstepError('a Rust implementation is not executed. ' + NO_RUST)
    extra_mounts = []
    if 'binary' in job:
        from .imperative import CONTEXT_VERSION, SYNTAX_VERSION
        if protocol not in (CONTEXT_VERSION, SYNTAX_VERSION):
            raise SubstepError('only v2/v3 relation protocols admit binary context')
        reader = Path(__file__).resolve().parent.parent / 'reader'
        sources = [(Path(job['binary']['path']), '/sandbox/input.elf'),
                   (reader / 'binary_service.py', '/sandbox/binary_service.py'),
                   (reader / 'extension_runner.py', '/sandbox/extension_runner.py')]
        extra_mounts = [(path, destination, True) for path, destination in sources]
        job = dict(job, binary=dict(job['binary']),
                   binary_service='/sandbox/binary_service.py' if level == 'docker' else str(reader / 'binary_service.py'))
        if level == 'docker':
            job['binary']['path'] = '/sandbox/input.elf'
        encoded = None
    from .imperative import SYNTAX_VERSION as RELATION_SYNTAX_VERSION
    from .rust_optimization import SYNTAX_VERSION as OPTIMIZATION_SYNTAX_VERSION
    if protocol in (RELATION_SYNTAX_VERSION, OPTIMIZATION_SYNTAX_VERSION):
        from ..emit.rust_syntax import descriptor
        syntax = descriptor()
        for key, destination in (('helper', '/sandbox/syntax_service.py'), ('tool', '/sandbox/rustmetrics')):
            extra_mounts.append((Path(syntax[key]), destination, True))
            if level == 'docker':
                syntax[key] = destination
        job = dict(job, rust_syntax=syntax)
        encoded = None
        seconds = min(seconds, budget.remaining())
    encoded = _json(job) if encoded is None else encoded
    environment = {'PYTHONHASHSEED': '0', 'LANG': 'C.UTF-8', 'TZ': 'UTC'}
    if compiler:
        environment.update({k: os.environ[k] for k in ('PATH', 'RUSTUP_HOME', 'RLCRAFTER_RUST_TOOLCHAIN',
                                                      'RLCRAFTER_LLVM_BIN') if k in os.environ})
    key, kept, began = None, MISSING, time.monotonic()
    if reuse and level in ('docker', 'image') and not job.get('profile') and _memo_bound() > 0:
        try:
            key = (level, protocol, hashlib.sha256(encoded.encode()).hexdigest(), _file_identity(runner),
                   _file_identity(ISOLATOR), tuple(_file_identity(path) for path, _, _ in extra_mounts),
                   tuple(sorted(environment.items())))
        except OSError:
            key = None  # a file the run reads cannot be named: run it, and let the run say so
        if key is not None:
            kept = _RUNS.get(key)
    try:
        if kept is not MISSING:
            stdout, stderr, isolation, took = kept  # type: ignore[misc]
            code = 0
            # What the answer cost when it was computed stays part of this function's cost.
            budget.credit(took)
            if diagnostics is not None:
                diagnostics.update(reused=True, reused_seconds=round(took, 3))
        elif level == 'docker':
            # Apply the training file/IPC wall against image-baked files too.
            # Compile the trusted isolator offline in this disposable container.
            command = '''cc -O2 /sandbox/fs_isolate.c -o /tmp/fs-isolate || exit 125
set -- /tmp/fs-isolate
for path in /usr /lib /lib64 /bin /opt/python /etc/ld.so.cache /etc/localtime /dev/null /sandbox/runner.py; do
  if [ -e "$path" ]; then set -- "$@" --ro "$path"; fi
done
exec "$@" -- python3 -P -s /sandbox/runner.py'''
            if compiler:
                command = command.replace('set -- /tmp/fs-isolate', 'set -- /tmp/fs-isolate --local-ipc')
                command = command.replace('/opt/python ', '/opt/python /opt/rustup /opt/cargo /dev/urandom ')
                command = command.replace('exec "$@" --', 'exec "$@" --rw /tmp --')
            if extra_mounts:
                import shlex
                command = command.replace('/sandbox/runner.py; do',
                    '/sandbox/runner.py ' + ' '.join(shlex.quote(dest) for _, dest, _ in extra_mounts) + '; do')
            def check_cancelled():
                budget.check()
                if cancelled is not None and cancelled():
                    raise SubstepError('optimization cancelled')

            code, stdout, stderr, timed_out = run_in_container(
                ['sh', '-c', command], mounts=[(runner, '/sandbox/runner.py', True),
                                             (ISOLATOR, '/sandbox/fs_isolate.c', True), *extra_mounts],
                stdin=encoded, seconds=seconds, memory_mib=job['limits']['memory_mib'],
                pids=128 if compiler else 32, cpus=1.0, prefix='rlcrafter-optimization', env=environment,
                check_cancelled=check_cancelled)
            if timed_out:
                if diagnostics is not None:
                    diagnostics.update(stdout=stdout, stderr=stderr, timed_out=True)
                raise SubstepError(f'optimization exceeded {seconds:g}s (optimization.seconds)\n{stdout}\n{stderr}')
            isolation = 'toolchain-docker/network-none/landlock/seccomp'
        elif level == 'image':
            from ..training_isolation import reader_command, IsolationError
            with tempfile.TemporaryDirectory(prefix='rlcrafter-optimization-') as directory:
                scratch = Path(directory)
                try:
                    command = reader_command(runner, scratch)
                    if extra_mounts:
                        boundary = command.index('--')
                        command[boundary:boundary] = [part for path, _, _ in extra_mounts for part in ('--ro', str(path))]
                    if compiler:
                        command.insert(1, '--local-ipc')
                        boundary = command.index('--')
                        extra = [part for path in ('/opt/rustup', '/opt/cargo', '/dev/urandom')
                                 if Path(path).exists() for part in ('--ro', path)]
                        command[boundary:boundary] = extra
                    command = [part for arg in command for part in (['-P', '-s'] if arg == '-I' else [arg])]
                except IsolationError as error:
                    raise SubstepError(f'optimization requires training isolation or toolchain/run.sh --docker: {error}') from None
                try:
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE, text=True, start_new_session=True,
                                               cwd=scratch, env={'PATH': '/usr/bin:/bin', **environment,
                                                                 'HOME': directory, 'TMPDIR': directory})
                    try:
                        expires = time.monotonic() + seconds
                        pending = encoded
                        while True:
                            budget.check()
                            if cancelled is not None and cancelled():
                                raise SubstepError('optimization cancelled')
                            remaining = expires - time.monotonic()
                            if remaining <= 0:
                                raise subprocess.TimeoutExpired(command, seconds)
                            try:
                                stdout, stderr = process.communicate(pending, timeout=min(.2, remaining))
                                break
                            except subprocess.TimeoutExpired:
                                pending = None
                        code = process.returncode
                    finally:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                except subprocess.TimeoutExpired:
                    stdout, stderr = process.communicate()
                    if diagnostics is not None:
                        diagnostics.update(stdout=stdout, stderr=stderr, timed_out=True)
                    raise SubstepError(f'optimization exceeded {seconds:g}s (optimization.seconds)\n{stdout}\n{stderr}') from None
            isolation = 'training-docker/network-none/landlock/seccomp'
        else:
            raise SubstepError(f'optimization needs the Docker toolchain boundary: {detail}')
    except SandboxError as error:
        raise SubstepError(f'optimization sandbox: {error}') from None
    decoding = time.monotonic()
    if diagnostics is not None:
        diagnostics['stderr'] = stderr
    try:
        response = json.loads(stdout)
    except ValueError:
        if diagnostics is not None:
            diagnostics['stdout'] = stdout
        raise SubstepError(f'optimization sandbox returned no protocol result (exit {code}; {stderr}; {stdout})') from None
    finally:
        if diagnostics is not None:
            diagnostics['decode_seconds'] = time.monotonic() - decoding
    if diagnostics is not None and isinstance(response, dict) and job.get('profile'):
        diagnostics['profile'] = response.get('profile')
    if not isinstance(response, dict) or response.get('error') or code:
        if diagnostics is not None:
            diagnostics['response'] = response
        reason = response.get('error', f'exit {code}') if isinstance(response, dict) else 'invalid envelope'
        raise SubstepError(f'optimization execution failed: {reason}\n{stderr}\n'
                           + (response.get('traceback', '') if isinstance(response, dict) else ''))
    expected = ({'protocol', 'rows'} | ({'profile'} if job.get('profile') else set())
                | ({'binary_queries'} if 'binary' in job else set())
                | ({'syntax_queries'} if 'rust_syntax' in job else set()))
    if protocol in ('rlcrafter.relations.v1', 'rlcrafter.relations.v2', RELATION_SYNTAX_VERSION) and 'explanations' in response:
        if not isinstance(response['explanations'], list):
            raise SubstepError('relation pass explanations must be an array')
        expected.add('explanations')
        if diagnostics is not None:
            diagnostics['explanations'] = response['explanations']
    if response.get('protocol') != protocol or set(response) != expected:
        raise SubstepError('optimization sandbox returned an invalid protocol envelope')
    if 'binary' in job:
        if not isinstance(response.get('binary_queries'), list):
            raise SubstepError('relation pass returned an invalid binary query transcript')
        if diagnostics is not None:
            diagnostics['binary_queries'] = response['binary_queries']
    if 'rust_syntax' in job:
        if not isinstance(response.get('syntax_queries'), list):
            raise SubstepError('pass returned an invalid Rust syntax query transcript')
        if diagnostics is not None:
            diagnostics['syntax_queries'] = response['syntax_queries']
    if key is not None and kept is MISSING:
        _RUNS.put(key, (stdout, stderr, isolation, time.monotonic() - began), len(stdout) + len(stderr))
    return response['rows'], isolation
