"""A source-level contextual Cargo oracle for a prepared function or method.

Bind the emitted symbol without rewriting it in a private source copy, compile the crate's
native tests, and run each discovered test in a separate process. No signature
repair or function-pointer cast is performed. The prepared target tests must
actually be present; compiler success or a zero-test invocation is not a pass.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
import uuid

from ..limits import get as get_limit
from ..training_bundle import copy_file, copy_tree
from .inflight import holding
from .rust import TEST_CONTRACT, STATUSES, RustCase, RustCommand, RustDiagnostic, RustOracleResult
BINDING_CONTRACT = 'rlcrafter.cargo-name-binding.v1'


def build_slots() -> int:
    """How many candidate builds compile at once in one oracle root (``concurrency.cargo_builds``)."""
    return max(1, int(get_limit('concurrency.cargo_builds')))


def build_slot(root, index: int) -> tuple[Path, Path]:
    """Build directory ``index`` of ``root``: its lock file and its Cargo target directory.

    Directory 0 keeps the names of the single build directory used before DESIGN 20.57,
    so its warm cache serves first and ``concurrency.cargo_builds: 1`` builds as before.
    """
    root = Path(root).resolve()
    if index == 0:
        return root / 'cargo-build.lock', root / 'cargo-build-cache'
    return root / f'cargo-build-{index}.lock', root / f'cargo-build-cache-{index}'


_GATES: dict[tuple[str, int], threading.BoundedSemaphore] = {}
_GATES_LOCK = threading.Lock()


def _gate(root, slots: int) -> threading.BoundedSemaphore:
    """One process-wide gate per oracle root: past it, a directory this process does not hold is free."""
    key = (str(Path(root).resolve()), slots)
    with _GATES_LOCK:
        gate = _GATES.get(key)
        if gate is None:
            gate = _GATES[key] = threading.BoundedSemaphore(slots)
        return gate


@contextmanager
def _build_transaction(root):
    """Own one of the root's Cargo build directories until this candidate's binary is copied.

    Yields that directory, the build's ``CARGO_TARGET_DIR``. Cargo releases its
    own lock before returning compiler-artifact paths, so another build in the
    same directory could replace those paths before we capture them: each
    directory serves one build at a time. Its lock covers only cleanup,
    compilation and capture; tests run from private copies after it is
    released. It also releases on process death. The root has
    ``concurrency.cargo_builds`` directories (DESIGN 20.57; one before
    2026-10-23), so that many builds compile at once; a build takes the
    lowest-numbered free one, so the warm directories serve first and a new one
    builds its dependencies once, on its first use at each level.

    Waiting for one is infrastructure time, never the candidate's budget, so
    the wait has no deadline of its own: every holder releases its directory
    within its own compilation budget (each command it runs is killed when
    that budget ends), so a wait is bounded by the builds queued ahead of it.
    A deadline here refused every check queued behind the others' builds:
    on 2026-10-20 an opening of split emitted 34 candidates, and 25 of their
    reachability controls ran out of their 60 s in this queue while each
    build took about three seconds.
    """
    slots = build_slots()
    with _gate(root, slots):
        # Fewer than `slots` builds of this process hold a directory now; another
        # process sharing the root may hold some, so each is tried without waiting.
        for index in range(slots):
            lock_path, target = build_slot(root, index)
            lock = lock_path.open('a+b')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                continue
            try:
                yield target
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            return
        # Other processes hold every directory: queue on the first.
        lock_path, target = build_slot(root, 0)
        with lock_path.open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield target
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _spawn(argv, **options) -> subprocess.Popen:
    """Start ``argv``, retrying while its freshly copied executable is busy.

    A check runs its tests from a private copy of the test binary. While the copy
    is open for writing, any other thread's fork hands its child a duplicate of
    that descriptor until the child execs; executing the copy in that moment fails
    with ETXTBSY. Nothing else writes the copy, so the duplicate closes within
    milliseconds. In the first opening with builds at once (DESIGN 20.57,
    2026-10-23: 118 candidates and their 118 controls) it happened once and
    refused that label's reachability control as unavailable.
    """
    delay = 0.01
    for attempt in range(12):
        try:
            return subprocess.Popen(argv, **options)
        except OSError as error:
            if error.errno != errno.ETXTBSY or attempt == 11:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 1.0)


def bind_candidate(source, context, emission):
    """Parse item/scope identity; generate only a direct, rustc-checked caller."""
    from .readability import _ensure_tool, ReadabilityError
    try:
        tool = _ensure_tool(current_sources=True)
    except ReadabilityError as error:
        raise OSError(f'Cargo binding parser unavailable: {error}') from error
    request = dict(source=source, original=context['original'], candidate=emission.text,
                   symbol=emission.symbol, start=len(source[:context['start']].encode()),
                   end=len(source[:context['end']].encode()))
    if emission.rust_items:
        from ..emit.rust_items import validate_items
        report = validate_items([(emission.function, i['item'], i['scope'], i['start'], i['end'])
                                 for i in emission.rust_items['items']], emission.function,
                                emission.text, emission.symbol)
        request['items'] = report['items']
    parsed = subprocess.run([str(tool), '--cargo-bind'], input=json.dumps(request),
                            capture_output=True, text=True, timeout=60)
    if parsed.returncode:
        raise OSError('Cargo binding parser failed: ' + parsed.stderr[-1500:])
    answer = json.loads(parsed.stdout)
    if answer.get('schema') != BINDING_CONTRACT:
        raise OSError('Cargo binding parser answered with an incompatible schema')
    return answer


def splice_candidate(workspace, relative, original, context, binding):
    """Apply explicit item placements verbatim; rustc decides context validity."""
    workspace = Path(workspace)
    if 'source_edits' not in binding:
        lo, hi = context['start'], context['end']
        (workspace / relative).write_text(original[:lo] + binding['replacement'] + original[hi:])
        return
    edits = {Path(relative): list(binding['source_edits'])}
    if binding['crate_items'] or binding['crate_attributes']:
        # Preparation may name an unusual crate root explicitly. Otherwise
        # inspect the owning package manifest, not the candidate's guesses.
        root = context.get('crate_root')
        if root is None:
            import tomllib
            parent = (workspace / relative).parent
            while not (parent / 'Cargo.toml').is_file() and parent != workspace:
                parent = parent.parent
            manifest = tomllib.loads((parent / 'Cargo.toml').read_text())
            if manifest.get('package', {}).get('name') != context['package']:
                raise ValueError('source context does not identify its owning Cargo package')
            lib = parent / manifest.get('lib', {}).get('path', 'src/lib.rs')
            if not lib.is_file():
                raise ValueError('crate placement requires a prepared crate_root for a non-library target')
            root = lib.relative_to(workspace)
        crate = (workspace / root).resolve()
        if not crate.is_relative_to(workspace.resolve()):
            raise ValueError('crate root escapes the isolated source context')
        data = crate.read_bytes()
        changes = edits.setdefault(crate.relative_to(workspace.resolve()), [])
        if binding['crate_attributes']:
            at = data.index(b'\n') + 1 if data.startswith(b'#!') and not data.startswith(b'#![') else 0
            changes.append(dict(start=at, end=at, text=binding['crate_attributes'] + '\n'))
        if binding['crate_items']:
            changes.append(dict(start=len(data), end=len(data), text='\n' + binding['crate_items']))
    for path, changes in edits.items():
        data = (workspace / path).read_bytes()
        # Reverse order also preserves declaration order at coincident insertions.
        for _, change in sorted(enumerate(changes), key=lambda pair: (pair[1]['start'], pair[0]), reverse=True):
            lo, hi = change['start'], change['end']
            if not 0 <= lo <= hi <= len(data):
                raise ValueError('source edit is outside its original file')
            data = data[:lo] + change['text'].encode('utf-8') + data[hi:]
        (workspace / path).write_bytes(data)


@dataclass(frozen=True)
class CargoReference:
    name: str
    signature: str
    context: dict
    opt_level: int

    def __post_init__(self):
        expected = {'root', 'package', 'file', 'start', 'end', 'original', 'target_tests'}
        optional = {'source_sha256', 'features', 'owner', 'generic', 'instantiation', 'test_conditions', 'binding', 'body_offset'}
        if not isinstance(self.context, dict) or not expected <= set(self.context) <= expected | optional:
            raise ValueError('Cargo context must name its immutable source span, crate and target tests')
        if (not isinstance(self.context['target_tests'], list)
                or not all(isinstance(t, str) for t in self.context['target_tests'])
                or (not self.context['target_tests'] and not self.context.get('binding'))):
            raise ValueError('Cargo target has no native test names')

    @property
    def cases(self):
        from .native_cases import case_names
        conditions = self.context.get('test_conditions', {})
        return tuple(t for t in self.context['target_tests'] if t not in conditions or
                     conditions[t]['debug_assertions'] == (self.opt_level == 0)) + case_names(self)

    def flags(self):
        return ('-C', f'opt-level={self.opt_level}', '-C', f'overflow-checks={"on" if self.opt_level == 0 else "off"}')


CONTROL_MARKER = 'rlcrafter_target_reachability_control'


def entry_panic_text(original: str, offset: int) -> str:
    """The original definition with a marked panic as the first statement of its body."""
    if not 0 <= offset < len(original) or original[offset] != '{':
        raise ValueError('source binding does not name the function body opening')
    return original[:offset+1] + f' ::core::panic!("{CONTROL_MARKER}"); ' + original[offset+1:]


def target_test_control(reference, *, root, timeout_seconds: float, case_seconds: float, template=None) -> dict:
    """Establish the original passing suite and its target-sensitive cases.

    Both the unchanged original definition and an entry-panic copy run through
    the same oracle. Detection must include a prepared target test, not just an
    unrelated crate failure. Incomplete or broken baselines are not cached.
    """
    context = reference.context
    fingerprint = dict(version='paired-entry-panic-v3', test_contract=TEST_CONTRACT,
                       binding_contract=BINDING_CONTRACT,
                       context=context, opt_level=reference.opt_level)
    runtime = Path('/run/rlcrafter-training.json')
    if runtime.is_file():
        fingerprint['image'] = json.loads(runtime.read_text()).get('image')
    key = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
    coverage_file = Path(root) / 'target-test-coverage' / (key + '.json')
    if coverage_file.exists():
        return json.loads(coverage_file.read_text())
    if template is None:
        from ..emit import LevelEmission
        template = LevelEmission(level='rust', language='rust', function=None)
    original = replace(template, symbol=reference.name, rust_items={}, text=context['original'])
    baseline = check_cargo(original, reference, root=root, timeout_seconds=timeout_seconds,
                           case_seconds=case_seconds, _verify_target_tests=False)
    baseline_evidence = dict(verdict=baseline.verdict, compiled=baseline.compiled,
                             summary=dict(baseline.summary), directory=baseline.directory,
                             reason=baseline.reason)
    if baseline.test_status != 'pass':
        return dict(status='unavailable', tests=[], mapped_tests=[], baseline=baseline_evidence,
                    reason='the unchanged original did not pass its native suite')
    original_tests = [case.name for case in baseline.tests]
    control = replace(template, symbol=reference.name, rust_items={},
                      text=entry_panic_text(context['original'], context['body_offset']))
    measured = check_cargo(control, reference, root=root, timeout_seconds=timeout_seconds,
                           case_seconds=case_seconds, _verify_target_tests=False,
                           _original_tests=original_tests)
    coverage = _control_evidence(measured, CONTROL_MARKER, original_tests, reference.cases)
    coverage.update(baseline=baseline_evidence, original_tests=original_tests,
                    test_contract=TEST_CONTRACT)
    if coverage['status'] != 'unavailable':
        coverage_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = coverage_file.with_suffix('.' + uuid.uuid4().hex + '.tmp')
        temporary.write_text(json.dumps(coverage, indent=2) + '\n')
        temporary.replace(coverage_file)
    return coverage


def _control_evidence(measured, marker, original_tests, required_tests):
    complete = (measured.compiled and bool(measured.tests)
                and {c.name for c in measured.tests} == set(original_tests)
                and all(c.status in ('passed', 'failed', 'crashed') for c in measured.tests))
    reached = [c.name for c in measured.tests if c.status in ('failed', 'crashed')
               and marker in (c.message + c.stdout + c.stderr)]
    mapped = sorted(set(reached).intersection(required_tests))
    return dict(status='unavailable' if not complete else 'detected' if mapped else 'not_detected',
                tests=reached, mapped_tests=mapped, directory=measured.directory,
                control_verdict=measured.verdict, control_compiled=measured.compiled,
                summary=dict(measured.summary), reason=measured.reason)


def candidate_test_control(emission, reference, binding, original_tests, *, root,
                           timeout_seconds, case_seconds):
    """Test a private entry-panic copy through this candidate's exact binding.

    This is a negative test control only. The measured/published candidate and
    its learned rules stay untouched; the parser supplies a UTF-8 body offset.
    """
    data = emission.text.encode('utf-8')
    offset = binding['candidate_body_offset']
    if type(offset) is not int or not 0 <= offset < len(data) or data[offset:offset+1] != b'{':
        raise ValueError('the Cargo binding has no parsed candidate body opening')
    at = offset + 1
    marker = 'rlcrafter_candidate_test_control_' + uuid.uuid4().hex
    insertion = f' ::core::panic!("{marker}"); '.encode('utf-8')
    items = emission.rust_items
    if items:
        items = {**items, 'items': [{**i,
            'start': i['start'] + (len(insertion) if i['start'] >= at else 0),
            'end': i['end'] + (len(insertion) if i['end'] >= at else 0)} for i in items['items']]}
    control = replace(emission, text=(data[:at] + insertion + data[at:]).decode('utf-8'), rust_items=items)
    measured = check_cargo(control, reference, root=root, timeout_seconds=timeout_seconds,
                           case_seconds=case_seconds, _verify_target_tests=False,
                           _original_tests=original_tests)
    return _control_evidence(measured, marker, original_tests, reference.cases)


def _case_summary(cases, names):
    outcomes = {case.name: case.status for case in cases}
    selected = {name: outcomes.get(name, 'not_run') for name in names}
    return dict(cases=len(selected), **{s: sum(v == s for v in selected.values()) for s in STATUSES},
                results=selected)


def _native_case_status(done, name):
    """Require libtest's named result and full one-case completion accounting."""
    results = re.findall(r'^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; '
                         r'(\d+) ignored; (\d+) measured; (\d+) filtered out; '
                         r'finished in [0-9.]+s$', done.stdout, re.MULTILINE)
    named = re.findall(r'^test ' + re.escape(name) + r'(?: - should panic)? \.\.\. (ok|FAILED)$',
                       done.stdout, re.MULTILINE)
    if len(results) != 1 or len(named) != 1 or len(re.findall(r'^running 1 test$', done.stdout, re.MULTILINE)) != 1:
        return 'crashed'
    status, passed, failed, ignored, measured, _filtered = results[0]
    if (status == 'ok' and named == ['ok'] and done.returncode == 0
            and (int(passed), int(failed), int(ignored), int(measured)) == (1, 0, 0, 0)):
        return 'passed'
    if (status == 'FAILED' and named == ['FAILED'] and done.returncode == 101
            and (int(passed), int(failed), int(ignored), int(measured)) == (0, 1, 0, 0)):
        return 'failed'
    return 'crashed'


def check_cargo(emission, reference, *, root: Path, timeout_seconds: float, case_seconds: float,
                _verify_target_tests: bool = True, compile_only: bool = False, _original_tests=None):
    # Held from before its creation to the end of the check: a judge's retention prune,
    # run by any lane's evaluation, never removes it (oracle/inflight.py, DESIGN 20.56).
    directory = Path(root) / ('cargo-' + uuid.uuid4().hex[:12])
    with holding(directory):
        return _check_cargo(emission, reference, directory, root=root, timeout_seconds=timeout_seconds,
                            case_seconds=case_seconds, _verify_target_tests=_verify_target_tests,
                            compile_only=compile_only, _original_tests=_original_tests)


def _check_cargo(emission, reference, directory, *, root, timeout_seconds, case_seconds,
                 _verify_target_tests, compile_only, _original_tests):
    started = time.monotonic()
    budget_started = started
    current_phase, phase_started, timings = 'binding', started, {}

    def phase(name):
        nonlocal current_phase, phase_started
        now = time.monotonic()
        timings[current_phase] = timings.get(current_phase, 0) + int((now-phase_started)*1000)
        current_phase, phase_started = name, now

    commands, errors, warnings = [], [], []
    directory.mkdir(parents=True)
    context = reference.context
    compiled = False
    coverage = None
    from .native_cases import append_to_workspace, case_names
    evidence = {'contract': TEST_CONTRACT, 'supplemental_tests': list(case_names(reference))}
    notes = ('Source-level replacement with an unchanged candidate and a direct symbol-binding caller where needed; '
             'no binary ABI equivalence claim. Original and supplemental crate unit tests run separately; '
             'their total is not a target-specific test count.',)

    def result(verdict, *, cause='', reason='', cases=(), advisory=False):
        evidence['mapped_tests'] = _case_summary(cases, reference.cases)
        if coverage is not None:
            evidence['sensitive_tests'] = _case_summary(cases, coverage.get('tests', ()))
        return RustOracleResult(level=emission.level, language=emission.language, symbol=emission.symbol,
            verdict=verdict, compiled=compiled, errors=tuple(errors), warnings=tuple(warnings),
            tests=tuple(cases), summary={'cases': len(cases), **{s:sum(c.status == s for c in cases)
                         for s in ('passed','failed','crashed','timed_out','not_run')}},
            commands=tuple(commands), cause=cause, reason=reason, notes=notes, advisory=advisory,
            test_evidence=dict(evidence),
            directory=str(directory), elapsed_ms=int((time.monotonic()-started)*1000),
            phase=current_phase, timings_ms={**timings, current_phase:
                timings.get(current_phase, 0) + int((time.monotonic()-phase_started)*1000)})

    if not emission.emitted:
        return result('refused', cause='not_emitted', reason='the Cargo target has no emitted item')
    if not compile_only and context.get('binding', {}).get('target_test_mapping') == 'unavailable':
        return result('refused', cause='harness', advisory=True, reason='the verified binary definition has no prepared target-test mapping; '
                      'tests belonging to the previous incorrect source association cannot judge it')
    if not compile_only and not reference.cases:
        return result('refused', cause='harness', reason='no prepared target tests are enabled in this build configuration')
    if emission.language != 'rust' or emission.level == 'machine':
        return result('refused', cause='signature_mismatch',
                      reason='the contextual Cargo oracle currently accepts Rust source items at mir/thir/hir/ast; '
                             'machine/LLVM crate replacement needs a separately validated ABI bridge')
    # Validate the private source binding before using it to generate a caller.
    try:
        source = Path(context['root']).resolve()
        file = (source / context['file']).resolve()
        if not file.is_relative_to(source):
            raise ValueError('Cargo source path escapes its declared root')
        text = file.read_text()
        lo, hi = context['start'], context['end']
        if not 0 <= lo < hi <= len(text) or text[lo:hi] != context['original']:
            raise ValueError('the Cargo target span differs from its prepared source')
        (directory / 'candidate.rs').write_text(emission.text)
        binding = bind_candidate(text, context, emission)
        (directory / 'binding.json').write_text(json.dumps({**binding,
            'original_name': reference.name, 'emitted_symbol': emission.symbol,
            'source_span': [lo, hi]}, indent=2) + '\n')
        if not binding['ok']:
            return result('refused', cause=binding['cause'], reason=binding['reason'],
                          advisory=binding['cause'] in ('harness', 'context'))
        notes += (f'Cargo symbol binding: {reference.name} -> {emission.symbol}; {binding["mode"]}; '
                  'candidate bytes unchanged; no casts or inferred signature repairs. '
                  'The trusted caller retains the original source attributes and signature.',)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return result('refused', cause='environment', reason=f'Cargo binding unavailable: {error}', advisory=True)
    if not compile_only and _verify_target_tests:
        phase('reachability_control')
        # Native crate tests may all pass without reaching the selected method.
        # A separate original-source control must observe an entry panic before
        # those tests can justify a candidate-specific correctness claim.
        try:
            coverage = target_test_control(reference, root=root, timeout_seconds=timeout_seconds,
                                           case_seconds=case_seconds, template=emission)
            evidence['original_control'] = coverage
            if coverage['status'] != 'detected':
                return result('refused', cause='harness', advisory=True,
                              reason='target-test coverage ' + coverage['status'] + ': the native tests did not '
                                     'establish a passing original and a failing mapped entry-panic replacement; '
                                     'no candidate test-pass claim')
        except (OSError, ValueError, KeyError) as error:
            return result('refused', cause='harness', advisory=True, reason=f'target-test coverage unavailable: {error}')
    try:
        phase('workspace')
        workspace = directory / 'source'
        copy_tree(source, workspace)
        destination = workspace / file.relative_to(source)
        splice_candidate(workspace, file.relative_to(source), text, context, binding)
        append_to_workspace(workspace, reference)
        env = dict(os.environ, CARGO_NET_OFFLINE='true',
                   CARGO_PROFILE_TEST_OPT_LEVEL=str(reference.opt_level),
                   CARGO_PROFILE_TEST_DEBUG_ASSERTIONS=str(reference.opt_level == 0).lower(),
                   CARGO_PROFILE_TEST_OVERFLOW_CHECKS=str(reference.opt_level == 0).lower())
        # The build directory is the one the build transaction hands out (DESIGN 20.57).
        env.pop('CARGO_TARGET_DIR', None)

        def recorded():
            return tuple((k, env[k]) for k in ('CARGO_NET_OFFLINE', 'CARGO_TARGET_DIR',
                         'CARGO_PROFILE_TEST_OPT_LEVEL', 'CARGO_PROFILE_TEST_DEBUG_ASSERTIONS',
                         'CARGO_PROFILE_TEST_OVERFLOW_CHECKS', 'LANG') if k in env)
        environment = recorded()

        def run(argv, *, case=False):
            remaining = timeout_seconds - (time.monotonic()-budget_started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout_seconds)
            before = time.monotonic()
            try:
                process = _spawn(argv, cwd=workspace, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
                stdout, stderr = process.communicate(timeout=min(remaining, case_seconds) if case else remaining)
                done = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                commands.append(RustCommand(tuple(argv), str(workspace), None,
                                             int((time.monotonic()-before)*1000), environment, True))
                raise
            commands.append(RustCommand(tuple(argv), str(workspace), done.returncode,
                                         int((time.monotonic()-before)*1000), environment))
            return done

        command = ['cargo', 'test', '-p', context['package'], '--lib', '--offline', '--locked',
                   '--target', 'x86_64-unknown-linux-gnu', '--no-run', '--message-format=json']
        if context.get('features'):
            command += ['--features', ','.join(context['features'])]
        executable = directory / 'bin' / 'crate-tests'
        phase('build_queue')
        with _build_transaction(root) as target:
            env['CARGO_TARGET_DIR'] = str(target)
            environment = recorded()
            # Queueing and the original-source sensitivity control are
            # infrastructure work, not time spent compiling this candidate.
            budget_started = time.monotonic()
            phase('compilation')
            # Candidate workspaces can be created before another candidate's
            # build finishes. Cargo's timestamp freshness may then accept that
            # other body as already built. Invalidate this package explicitly;
            # retain its unchanged dependency artifacts in the existing cache.
            cleaned = run(['cargo', 'clean', '-p', context['package'], '--offline', '--locked',
                           '--target', 'x86_64-unknown-linux-gnu'])
            (directory / 'cargo-clean.stdout').write_text(cleaned.stdout)
            (directory / 'cargo-clean.stderr').write_text(cleaned.stderr)
            if cleaned.returncode:
                return result('refused', cause='environment', advisory=True,
                              reason='Cargo candidate cleanup failed: ' + cleaned.stderr[-1500:])
            built = run(command)
            executables = []
            for line in built.stdout.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('reason') == 'compiler-message':
                    diagnostic = row['message']
                    if diagnostic.get('level') in ('error', 'warning'):
                        item = RustDiagnostic(diagnostic['level'], (diagnostic.get('code') or {}).get('code', ''),
                                              diagnostic['message'], 0, 0, diagnostic.get('rendered') or '',
                                              part='candidate', tool='rustc')
                        (errors if item.level == 'error' else warnings).append(item)
                if row.get('reason') == 'compiler-artifact' and row.get('executable') and row.get('profile', {}).get('test'):
                    executables.append(row['executable'])
            (directory / 'cargo.stdout').write_text(built.stdout)
            (directory / 'cargo.stderr').write_text(built.stderr)
            if built.returncode:
                return result('compile_error', reason=errors[0].message if errors else built.stderr[-1500:])
            if len(executables) != 1:
                return result('refused', cause='harness', reason=f'Cargo produced {len(executables)} test executables; expected one')
            copy_file(Path(executables[0]), executable)
            compiled = True
        if compile_only:
            return result('compiled', reason='Compiler-checked contextual binding; no tests executed')
        # Optimized uucore uses the installed executable's locale layout.
        # Give each check a private executable and links to its own copied
        # catalogs. Canonical paths retain upstream's source-layout lookup
        # for common uucore messages. No shared-cache links can race a check.
        locales = executable.parent / 'locales'
        locales.mkdir()
        components = workspace / 'src/uu'
        for component in sorted(components.iterdir()) if components.is_dir() else ():
            if (component / 'locales').is_dir():
                (locales / component.name).symlink_to(component / 'locales', target_is_directory=True)
        if (workspace / 'src/uucore/locales').is_dir():
            (locales / 'uucore').symlink_to(workspace / 'src/uucore/locales', target_is_directory=True)
        budget_started = time.monotonic()
        phase('test_listing')
        listing = run([str(executable), '--list', '--format', 'terse', '--color=never'])
        discovered = [line[:-6] for line in listing.stdout.splitlines() if line.endswith(': test')]
        cases = (coverage['original_tests'] if coverage is not None else
                 _original_tests if _original_tests is not None else discovered)
        missing = sorted((set(cases) | set(reference.cases)) - set(discovered))
        if listing.returncode or not cases or missing or len(set(discovered)) != len(discovered):
            return result('refused', cause='harness', reason=f'original native test inventory unavailable; '
                          f'missing: {missing}; {listing.stderr[-500:]}')
        evidence['additional_candidate_tests'] = sorted(set(discovered) - set(cases))
        outcomes = []
        phase('test_execution')
        for case in cases:
            try:
                done = run([str(executable), '--exact', case, '--format=pretty', '--color=never',
                            '--test-threads=1'], case=True)
                status = _native_case_status(done, case)
                outcomes.append(RustCase(case, status, message='' if status == 'passed' else (done.stderr + done.stdout)[-4000:],
                                         stdout=done.stdout[-4000:], stderr=done.stderr[-4000:],
                                         exit_status=done.returncode,
                                         signal=signal.Signals(-done.returncode).name if done.returncode < 0 else '',
                                         elapsed_ms=commands[-1].elapsed_ms))
            except subprocess.TimeoutExpired:
                outcomes.append(RustCase(case, 'timed_out', message='native Cargo case exceeded its remaining budget'))
                if time.monotonic()-budget_started >= timeout_seconds:
                    outcomes.extend(RustCase(name, 'not_run', message='the Cargo oracle budget ended')
                                    for name in cases[len(outcomes):])
                    break
        passed = bool(outcomes) and all(case.status == 'passed' for case in outcomes)
        if passed and _verify_target_tests:
            phase('candidate_control')
            try:
                control = candidate_test_control(emission, reference, binding, cases, root=root,
                           timeout_seconds=timeout_seconds, case_seconds=case_seconds)
            except (OSError, ValueError, KeyError) as error:
                return result('refused', cause='harness', advisory=True, cases=outcomes,
                              reason=f'candidate test control unavailable: {error}')
            evidence['candidate_control'] = control
            missing_detection = sorted(set(coverage['mapped_tests']) - set(control['mapped_tests']))
            if control['status'] != 'detected' or missing_detection:
                return result('refused', cause='harness', advisory=True, cases=outcomes,
                              reason='native tests did not verify detection of the candidate entry-panic copy; '
                                     f'control: {control["status"]}; missing detection: {missing_detection}')
        verdict = ('passed' if passed else 'failed' if any(c.status in ('failed', 'crashed') for c in outcomes)
                   else 'unfinished')
        target = _case_summary(outcomes, reference.cases)
        return result(verdict, cases=outcomes,
                      reason=f'{target["passed"]} of {target["cases"]} mapped target tests passed; '
                             f'{sum(c.status == "passed" for c in outcomes)} of {len(outcomes)} baseline crate tests passed')
    except subprocess.TimeoutExpired:
        return result('unfinished', reason=f'Cargo {current_phase} exceeded its phase budget; correctness is unmeasured')
    except (OSError, ValueError) as error:
        return result('refused', cause='environment', reason=f'Cargo context unavailable: {error}', advisory=True)
