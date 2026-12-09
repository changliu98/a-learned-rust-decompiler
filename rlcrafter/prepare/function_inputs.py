"""Freeze one complete function fact artifact per prepared training label.

This changes the pipeline input only. Existing oracle records, original
ELFs, source bindings, target-test verdicts and the cohort stay intact.
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path


def _write(path: Path, document: dict) -> None:
    from ..artifacts import without_checksums
    path.write_text(json.dumps(without_checksums(document), indent=2, sort_keys=True) + '\n')


def prepare(directory: Path) -> dict:
    from ..reader.capstone_input import snapshot
    from ..reader.loader import load_asm
    from ..reader.training import module_path

    directory = Path(directory).resolve()
    train_path = directory / 'train.json'
    train = json.loads(train_path.read_text())
    screen_path = directory / 'TARGET_TESTS.json'
    screen = json.loads(screen_path.read_text()) if screen_path.exists() else None
    if screen is not None and not {f"{r['name']}_{r['level']}" for r in train['objects']} <= set(screen['labels']):
        raise ValueError('every presented function must have a target-test verdict')
    destination = directory / 'function-facts'
    destination.mkdir(exist_ok=True)
    inputs = []
    for index, row in enumerate(train['objects']):
        binary = module_path(train_path, row)
        module = load_asm(binary, function_entry=row['entry'])
        label = f"{row['name']}_{row['level']}"
        artifact = destination / f'{index:04d}.json.gz'
        document = snapshot(module, sources=[dict(path=str(binary))], reference=None)
        artifact.write_bytes(gzip.compress(json.dumps(document, separators=(',', ':')).encode(),
                                          compresslevel=1, mtime=0))
        row.update(facts=str(artifact.relative_to(directory)))
        item = dict(label=label, elf=str(binary), entry=row['entry'], facts=row['facts'],
                    instructions=sum(f.relation == 'capstone_instruction' for f in module.facts),
                    rows=len(module.facts), code_ranges=module.code_ranges)
        inputs.append(item)
        print(json.dumps(item), flush=True)
    train.update(input_unit='function', input_read='function')
    _write(train_path, train)
    receipt = dict(schema='rlcrafter.function-inputs.v1', input_unit='function', input_read='function',
                   inputs=inputs, functions=len({r['name'] for r in train['objects']}),
                   binaries=len({r['module'] for r in train['objects']}),
                   oracle_records_unchanged=True)
    _write(directory / 'FUNCTION_INPUTS.json', receipt)
    # Only input facts and metadata changed. The screen judged the
    # original function bodies and the same oracle records, so retain its
    # verdicts and record why their binding advances, without rerunning Cargo.
    if screen is not None:
        screen['input_repreparation'] = {k: receipt[k] for k in
                                        ('schema', 'input_unit', 'oracle_records_unchanged')}
        _write(screen_path, screen)
    for filename in ('PREPARED.json', 'ADAPTER.json', 'SOURCE_BINDINGS.json'):
        path = directory / filename
        if path.exists():
            document = json.loads(path.read_text())
            document.update(input_unit='function', input_read='function', function_inputs=len(inputs))
            _write(path, document)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('prepared', type=Path)
    args = parser.parse_args()
    from ..training_isolation import require_training_runtime
    require_training_runtime()
    receipt = prepare(args.prepared)
    print(json.dumps({k: v for k, v in receipt.items() if k != 'inputs'}, indent=2))


if __name__ == '__main__':
    main()
