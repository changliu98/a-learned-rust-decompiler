"""Verify or explicitly correct derived training source bindings, never binaries.

Preserve every frozen input label, entry, ELF hash and schedule. A compiler
linkage alias is kept when the definition's export attribute and ELF symbol
agree. Otherwise DWARF must identify one source definition. No fuzzy method
name matching is used. Original records remain in an operator audit archive.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

from ..compiler_probe import corpus_recipe
from ..training_bundle import digest, read_json, write_json
from ..training_isolation import require_training_runtime
from .records import function_items


def bind(prepared: Path, bundle: Path):
    receipt = require_training_runtime()
    records = prepared / 'records'
    backup = prepared / 'records-before-binding-audit'
    if backup.exists():
        raise ValueError('source bindings were already audited in this record directory')
    manifest = read_json(bundle / 'coreutils/MANIFEST.json')
    core = bundle / 'coreutils'
    source_root = core / 'source'
    recipe = corpus_recipe()
    files = {}
    for file in source_root.rglob('*.rs'):
        text = file.read_text()
        files[file.relative_to(source_root).as_posix()] = (text, None)

    def source(file):
        text, items = files[file]
        if items is None:
            items = list(function_items(recipe, text))
            files[file] = (text, items)
        return text, items

    def normalized(file):
        hits = [p for p in files if file == p or file.endswith('/' + p)]
        if len(hits) != 1:
            raise ValueError(f'DWARF source path is absent or ambiguous in the admitted context: {file}')
        return hits[0]

    metadata = {(f['file'].removeprefix('source/'), f['line']): f for f in manifest['functions']}
    indexes = {}
    binary_for_elf = {}
    for binary in manifest['binaries']:
        for level, build in binary['levels'].items():
            addresses = {e['address'] for f in manifest['functions']
                         for e in f['binaries'].get(binary['name'], {}).get(level, [])}
            command = [os.environ['OXIDIZER_EVAL_PYTHON'], str(Path(__file__).with_name('dwarf_bindings.py')),
                       str(core / build['unstripped'])]
            result = subprocess.run(command, input=json.dumps(sorted(addresses)),
                                    capture_output=True, text=True, timeout=180)
            if result.returncode:
                raise ValueError('DWARF binding reader failed: ' + result.stderr[-1500:])
            elf = str(core / build['stripped'])
            indexes[elf] = json.loads(result.stdout)
            binary_for_elf[elf] = binary

    repaired, audit = {}, []
    for path in sorted(records.glob('*.json')):
        record = read_json(path)
        if not record.get('cargo'):
            continue
        declared = record['cargo']
        original_text, original_items = source(declared['file'])
        original_item = next(p for p in original_items if p['start'] == declared['start'] and p['end'] == declared['end'])
        declared_line = original_text.count('\n', 0, original_item['keyword']) + 1
        contexts = {}
        for level, build in record['levels'].items():
            index = indexes[build['elf']]
            symbol = declared['instantiation']['symbols'][level]
            if index['symbols'].get(symbol) != build['entry']:
                raise ValueError(f'{path.stem}/{level}: prepared symbol does not name the frozen entry')
            sites = index['sites'].get(str(build['entry']), [])
            exact = [s for s in sites if s['linkage'] == symbol]
            candidates = exact or sites
            positions = {(normalized(s['file']), s['line']) for s in candidates}
            declared_position = (declared['file'], declared_line)
            export = re.search(r'export_name\s*=\s*"([^"\\]*)"', declared['original'])
            if declared_position in positions:
                position, status = declared_position, 'verified'
            elif export and export[1] == symbol:
                position, status = declared_position, 'export_alias_verified'
            elif len(positions) == 1:
                position, status = next(iter(positions)), 'corrected'
            else:
                raise ValueError(f'{path.stem}/{level}: source binding has {len(positions)} possible definitions; refused')
            file, line = position
            text, items = source(file)
            items = [p for p in items if text.count('\n', 0, p['keyword']) + 1 == line and p['name'] == record['name']]
            if len(items) != 1:
                raise ValueError(f'{file}:{line}: DWARF does not identify one complete function item')
            item = items[0]
            body = text[item['keyword']:item['end']]
            brace = next(t.start for t in recipe.code(recipe.tokens(body)) if t.text == '{')
            owner = metadata.get(position)
            package_file = source_root / file
            while not (package_file / 'Cargo.toml').is_file():
                package_file = package_file.parent
                if package_file == source_root.parent:
                    raise ValueError('source definition has no admitted Cargo package')
            package = tomllib.loads((package_file / 'Cargo.toml').read_text())['package']['name']
            evidence = dict(status=status, declared_file=declared['file'], declared_line=declared_line,
                            file=file, line=line, entry=build['entry'], symbol=symbol,
                            exact_dwarf_symbol=bool(exact), dwarf_sites=candidates,
                            target_test_mapping='prepared' if owner else 'unavailable',
                            input_elf=build['elf'])
            conditions = declared.get('test_conditions', {}) if position == declared_position else {}
            contexts[level] = {**declared, 'file': file, 'package': package,
                'start': item['start'], 'end': item['end'],
                'original': text[item['start']:item['end']], 'signature': body[:brace].strip(),
                'body_offset': item['keyword'] + brace - item['start'],
                'target_tests': owner['tests'] if owner else [], 'test_conditions': conditions,
                'features': binary_for_elf[build['elf']]['uucore_features'] if package == 'uucore' else [],
                'owner': owner.get('owner') if owner else None,
                'generic': bool(owner.get('generic')) if owner else False, 'binding': evidence}
            audit.append(dict(label=path.stem + '_' + level, **evidence))
        repaired[path] = {**record, 'cargo': {**declared, 'level_bindings': contexts}}
    # Publish only after every entry resolves; the frozen training set is unchanged.
    before = (prepared / 'train.json').read_bytes()
    backup.mkdir()
    for path, record in repaired.items():
        (backup / path.name).write_bytes(path.read_bytes())
        from ..artifacts import without_checksums
        write_json(path, without_checksums(record))
    assert (prepared / 'train.json').read_bytes() == before
    result = dict(schema='rlcrafter.source-binding-audit.v1', labels_entries_and_elf_paths_unchanged=True,
                  counts=dict(Counter(r['status'] for r in audit)), entries=audit,
                  duplicate_associations=len(audit)-len({(r['input_elf'],r['entry'],r['symbol']) for r in audit}),
                  verified_source_definitions=len({(r['file'],r['line']) for r in audit}),
                  missing_target_test_mapping=sum(r['target_test_mapping']=='unavailable' for r in audit))
    write_json(prepared / 'SOURCE_BINDINGS.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('prepared', type=Path)
    parser.add_argument('--bundle', type=Path, default=Path('/training'))
    args = parser.parse_args()
    result = bind(args.prepared, args.bundle)
    print(json.dumps({k:v for k,v in result.items() if k != 'entries'}))


if __name__ == '__main__':
    main()
