"""Durable, revision-pinned inventory measurements, independent of the active episode."""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from .errors import LLMError

SCHEMA = 'rlcrafter.function-regression.v2'


def _write(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _read(path):
    return json.loads(path.read_text())


def _completed(directory, manifest):
    completed = {}
    for index, episode in enumerate(manifest['episodes']):
        path = directory / f'{index:06d}.json'
        if not path.exists():
            continue
        result = _read(path)
        if (result.get('function') != episode['function'] or result.get('sequence') != manifest['sequence']
                or result.get('revision') != manifest['revision']):
            raise LLMError(f'regression result identity mismatch: {path.name}')
        completed[index] = result
    return completed


def _summary(directory, manifest, completed):
    return dict(schema=SCHEMA, run_id=directory.name, sequence=manifest['sequence'], revision=manifest['revision'],
                optimization=sorted({e.get('level', 'o3') for e in manifest['episodes']}), sequential=True,
                functions=[e['function'] for e in manifest['episodes']],
                scope=manifest['scope'], inventory_total=manifest['inventory_total'],
                completed=len(completed), total=len(manifest['episodes']),
                remaining=len(manifest['episodes']) - len(completed),
                status='complete' if len(completed) == len(manifest['episodes']) else 'incomplete',
                active_episode_changed=False, artifact_directory=str(directory),
                last_error=manifest.get('last_error'),
                resume=dict(tool='check_regression', run_id=directory.name))


def check(tools, *, functions=None, run_id=None, max_functions=None, status_only=False):
    if max_functions is not None and (type(max_functions) is not int or max_functions < 1):
        raise LLMError('max_functions must be a positive integer')
    if type(status_only) is not bool:
        raise LLMError('status_only must be boolean')
    if run_id is not None and (not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id)):
        raise LLMError('run_id must be the identifier returned by check_regression')
    if functions is not None and (run_id is not None or status_only):
        raise LLMError('functions selects a new regression; a saved run retains its original scope')
    root = Path(tools.repository.directory).parent / 'regression-checks' / tools.repository.track
    if status_only and run_id is None:
        runs = []
        for directory in sorted(root.iterdir()) if root.is_dir() else ():
            if re.fullmatch('[0-9a-f]{32}', directory.name) and (directory / 'run.json').is_file():
                manifest = _read(directory / 'run.json')
                runs.append(_summary(directory, manifest, _completed(directory, manifest)))
        return dict(schema=SCHEMA, runs=runs, measurement_performed=False)
    if status_only:
        directory = root / run_id
        if not (directory / 'run.json').is_file():
            raise LLMError('no saved regression with that run_id on this track')
        manifest = _read(directory / 'run.json')
        completed = _completed(directory, manifest)
        return dict(_summary(directory, manifest, completed), results=list(completed.values()),
                    measurement_performed=False)

    from ..reader.training import TrainingSet, inventory as frozen_inventory
    from ..workspace.service import PinnedRepository
    from ..limits import fingerprint
    from .oxidizer_mark import reference_for
    from .tools import LLMTools
    if tools.check_corpus is None:
        raise LLMError('regression check requires the frozen training inventory')
    training = TrainingSet.load(tools.check_corpus)
    # Every label of the frozen inventory, one per measurement, in presentation order (DESIGN 20.140).
    inventory = frozen_inventory(tools.check_corpus)
    backend = tools.decompiler.engine.backend
    references = {e['function']: reference_for(tools.check_corpus, e['function']) for e in inventory}
    configuration = dict(training=training.sha256, readability_threshold=tools.readability_threshold,
                         references=hashlib.sha256(json.dumps(references, sort_keys=True).encode()).hexdigest(),
                         oracle=tools.decompiler.oracle.fingerprint() if tools.decompiler.oracle else None,
                         limits=fingerprint(), backend=f'{backend.__module__}.{backend.__qualname__}',
                         evaluation_mode=tools.decompiler.engine.evaluation_mode,
                         max_facts=tools.decompiler.engine.max_facts,
                         max_derivations=tools.decompiler.engine.max_derivations)
    if run_id is None:
        if functions is not None:
            if (not isinstance(functions, list) or not functions or any(not isinstance(f, str) for f in functions)
                    or len(set(functions)) != len(functions)):
                raise LLMError('functions must be a nonempty array of distinct exact inventory labels')
            unknown = set(functions) - {e['function'] for e in inventory}
            if unknown:
                raise LLMError('functions outside the frozen inventory: ' + ', '.join(sorted(unknown)))
        episodes = [e for e in inventory if functions is None or e['function'] in functions]
        sequence, program = tools.repository.effective_snapshot()
        manifest = dict(schema=SCHEMA, sequence=sequence, revision=program.revision, episodes=episodes,
                        scope='full_inventory' if len(episodes) == len(inventory) else 'subset',
                        inventory_total=len(inventory), configuration=configuration,
                        created=datetime.now(timezone.utc).isoformat(), last_error=None)
        directory = root / uuid.uuid4().hex
        directory.mkdir(parents=True)
        _write(directory / 'run.json', manifest)
    else:
        directory = root / run_id
        if not (directory / 'run.json').is_file():
            raise LLMError('no saved regression with that run_id on this track')

    with (directory / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LLMError('this regression is already running; status_only reads completed results') from None
        manifest = _read(directory / 'run.json')
        if manifest['configuration'] != configuration:
            raise LLMError('regression inputs, goal reference or measurement configuration changed; start a new run')
        repository = PinnedRepository(tools.repository, manifest['sequence'])
        program = repository.effective_program()
        if repository.sequence() != manifest['sequence'] or program.revision != manifest['revision']:
            raise LLMError('the original regression revision is unavailable; start a new run')
        completed = _completed(directory, manifest)
        results = []
        attempted = 0
        manifest['last_error'] = None
        _write(directory / 'run.json', manifest)
        for index, episode in enumerate(manifest['episodes']):
            if index in completed:
                continue
            if max_functions is not None and len(results) >= max_functions:
                break
            try:
                module = training.select(episode['targets'])
                decompiler = tools._function_decompiler(program)
                decompiler.oracle = tools.decompiler.oracle
                child = LLMTools(decompiler, repository, repository.overlay(), module, result=None, error=None,
                                 r2i_threshold=tools.readability_threshold)
                child.check_corpus = tools.check_corpus
                child.begin_examples(episode['targets'], max_checks=0, max_seconds=0, max_tool_calls=0)
                child.present_example(repository.sequence())
                attempted += 1
                result = dict(function=episode['function'], sequence=manifest['sequence'],
                              revision=manifest['revision'], result=child.check())
                _write(directory / f'{index:06d}.json', result)
            except Exception as error:
                import traceback
                manifest['last_error'] = dict(function=episode['function'], type=type(error).__name__,
                                               message=str(error), traceback=traceback.format_exc())
                _write(directory / 'run.json', manifest)
                break
            completed[index] = result
            results.append(result)
        return dict(_summary(directory, manifest, completed), results=results,
                    measured_this_call=len(results), attempted_this_call=attempted,
                    measurement_attempted=bool(attempted))
