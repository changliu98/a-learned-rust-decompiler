"""Standalone syntax/metadata service shared with isolated learned passes.

Only the pinned parser reads Rust. Links, placements and replacement text are
supplied by the caller; this service never infers instruction origins or code.
"""
import hashlib
import json
import subprocess
import time


def _identifier(value):
    return type(value) is int or (type(value) is str and bool(value))


class RustSyntax:
    def __init__(self, tool, seconds):
        self.tool = str(tool)
        self.deadline = time.monotonic() + seconds
        self.queries = []

    def __call__(self, request):
        record = {'request': json.loads(json.dumps(request, allow_nan=False))}
        self.queries.append(record)
        try:
            response = self._query(record['request'])
        except Exception as error:
            record['error'] = f'{type(error).__name__}: {error}'
            raise
        record['response'] = response
        return response

    def _parse(self, source, kind):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('Rust syntax service exceeded its enclosing execution budget')
        try:
            result = subprocess.run([self.tool, '--' + kind + '-spans'], input=source,
                                    text=True, encoding='utf-8', capture_output=True, timeout=seconds)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f'Rust syntax parser timed out; stdout={error.stdout!r}; stderr={error.stderr!r}') from error
        if result.returncode:
            raise ValueError(f'Rust syntax parser exited {result.returncode}: {result.stdout}\n{result.stderr}')
        document = json.loads(result.stdout)
        expected = f'rlcrafter.rust-{kind}s.v1'
        if document.get('schema') != expected:
            raise ValueError(f'Rust syntax parser expected {expected}: {document!r}')
        return document

    def _query(self, request):
        if isinstance(request, dict) and request.get('operation') in ('expression', 'tokens'):
            if set(request) != {'operation', 'source'} or not isinstance(request['source'], str):
                raise ValueError('expression/tokens requires only operation and source text')
            source = request['source']
            kind = 'expression' if request['operation'] == 'expression' else 'token'
            result = self._parse(source, kind)
            result.update(source_id='sha256:' + hashlib.sha256(source.encode('utf-8')).hexdigest(),
                          source_bytes=len(source.encode('utf-8')))
            return result
        if isinstance(request, dict) and request.get('operation') in ('ast', 'rewrite'):
            return self._ast(request)
        allowed = {'operation', 'source', 'function', 'statement_ids', 'plan_links',
                   'item_scopes', 'lineage', 'source_spans'}
        if not isinstance(request, dict) or set(request) - allowed:
            raise ValueError('rust_syntax expects operation, source and optional metadata bindings')
        operation = request.get('operation', 'parse')
        source = request.get('source')
        if operation not in ('parse', 'rows') or not isinstance(source, str):
            raise ValueError('rust_syntax requires source text and operation parse or rows')
        if operation == 'parse' and set(request) - {'operation', 'source'}:
            raise ValueError('metadata bindings require operation rows')
        statements = self._parse(source, 'statement')
        result = dict(schema='rlcrafter.rust-syntax.v1', source_bytes=len(source.encode('utf-8')),
                      source_id='sha256:' + hashlib.sha256(source.encode('utf-8')).hexdigest(),
                      parse_error=statements.get('parse_error'), statements=[], items=[])
        if result['parse_error']:
            return result
        items = self._parse(source, 'item')
        if items.get('parse_error'):
            result['parse_error'] = items['parse_error']
            return result
        # Handles identify locations in this exact source, not ancestry across edits.
        for table, prefix, parsed in (('statements', 'stmt', statements), ('items', 'item', items)):
            unique = {(row['start'], row['end']): row for row in parsed[table]}
            result[table] = [dict(row, handle=f'{prefix}:{start}:{end}')
                             for (start, end), row in sorted(unique.items())]
        if operation == 'rows':
            result['rows'] = self._rows(request, result)
        return result

    def _ast(self, request):
        operation = request['operation']
        allowed = {'operation', 'source'} if operation == 'ast' else {'operation', 'source', 'source_id', 'edits'}
        if set(request) - allowed or not isinstance(request.get('source'), str):
            raise ValueError('ast/rewrite requires source and only its declared fields')
        source = request['source']
        raw = source.encode('utf-8')
        identity = 'sha256:' + hashlib.sha256(raw).hexdigest()
        result = self._parse(source, 'ast')
        result.update(source_id=identity, source_bytes=len(raw))
        if operation == 'ast' or result.get('parse_error'):
            return result
        if request.get('source_id') != identity:
            raise ValueError('rewrite source_id does not identify this source')
        nodes = {row['handle']: row for row in result['nodes']}
        edits = request.get('edits')
        if not isinstance(edits, list):
            raise ValueError('rewrite edits must be an array of node/replacement records')
        changes = []
        for edit in edits:
            if (not isinstance(edit, dict) or set(edit) != {'node', 'replacement'}
                    or not isinstance(edit['node'], str) or edit['node'] not in nodes
                    or not isinstance(edit['replacement'], str)):
                raise ValueError(f'invalid AST rewrite: {edit!r}')
            node = nodes[edit['node']]
            changes.append((node['start'], node['end'], edit['replacement'].encode('utf-8'), edit['node']))
        changes.sort()
        if any(a[1] > b[0] or a[:2] == b[:2] for a, b in zip(changes, changes[1:])):
            raise ValueError('AST rewrites overlap; submit separate revisions')
        rewritten, cursor, delta, locations = [], 0, 0, []
        for start, end, replacement, node in changes:
            rewritten.extend((raw[cursor:start], replacement))
            locations.append(dict(node=node, before=[start, end], after=[start + delta, start + delta + len(replacement)]))
            delta += len(replacement) - (end - start)
            cursor = end
        rewritten.append(raw[cursor:])
        source = b''.join(rewritten).decode('utf-8')
        after = self._ast(dict(operation='ast', source=source))
        if after.get('parse_error'):
            raise ValueError(f'AST rewrite is invalid Rust syntax: {after["parse_error"]}')
        return dict(after, source=source, changes=locations,
                    lineage='caller must rebind origins; syntax edits infer no semantic lineage')

    @staticmethod
    def _rows(request, parsed):
        function = request.get('function')
        if not _identifier(function):
            raise ValueError('rows requires a function identifier')
        statements = {row['handle']: row for row in parsed['statements']}
        items = {row['handle']: row for row in parsed['items']}

        def records(name, required, optional=()):
            rows = request.get(name, [])
            if not isinstance(rows, list):
                raise ValueError(f'{name} must be an array')
            for row in rows:
                if (not isinstance(row, dict) or not set(required) <= set(row)
                        or set(row) - set(required) - set(optional)):
                    raise ValueError(f'{name} requires {required}, optionally {optional}: {row!r}')
                yield row

        def handle(table, value):
            if not isinstance(value, str) or value not in table:
                raise ValueError(f'unknown syntax handle {value!r}')
            return value

        identifiers = {key: key for key in statements}
        bound = set()
        for row in records('statement_ids', ('handle', 'id')):
            key = handle(statements, row['handle'])
            if key in bound or not _identifier(row['id']):
                raise ValueError(f'duplicate handle or invalid statement ID: {row!r}')
            identifiers[key] = row['id']
            bound.add(key)
        if len(set(identifiers.values())) != len(identifiers):
            raise ValueError('statement IDs must be distinct')
        rows = {'rust_emit_span': [[function, identifiers[key], row['start'], row['end']]
                                  for key, row in statements.items()]}
        if 'plan_links' in request:
            links = []
            for row in records('plan_links', ('plan_node', 'statement')):
                if not _identifier(row['plan_node']):
                    raise ValueError(f'invalid plan node: {row!r}')
                key = handle(statements, row['statement'])
                links.append([function, row['plan_node'], identifiers[key]])
            rows['function_plan_emit'] = links
        if 'item_scopes' in request:
            placements, bound, ids = [], set(), set()
            for row in records('item_scopes', ('item', 'scope'), ('id',)):
                key = handle(items, row['item'])
                item = items[key]
                identifier = row.get('id', key)
                if (key in bound or not _identifier(identifier) or identifier in ids
                        or row['scope'] not in ('target', 'impl', 'module', 'crate', 'crate_attribute')):
                    raise ValueError(f'invalid or duplicate item placement: {row!r}')
                if ((row['scope'] == 'crate_attribute') != (item['kind'] == 'crate_attribute')
                        or (row['scope'] == 'target' and item['kind'] != 'function')):
                    raise ValueError(f'item scope does not match parsed syntax: {row!r}')
                bound.add(key)
                ids.add(identifier)
                placements.append([function, identifier, row['scope'], item['start'], item['end']])
            if bound != set(items):
                raise ValueError(f'item_scopes missing handles: {sorted(set(items) - bound)!r}')
            if sum(row[2] == 'target' for row in placements) != 1:
                raise ValueError('item_scopes requires exactly one target function')
            rows['rust_emit_item'] = placements
        if 'source_spans' in request and 'lineage' not in request:
            raise ValueError('source_spans requires explicit lineage')
        if 'lineage' in request:
            spans = request.get('source_spans')
            if not isinstance(spans, list):
                raise ValueError('lineage requires the input rust_emit_span rows as source_spans')
            ancestors = set()
            for row in spans:
                if (not isinstance(row, list) or len(row) != 4 or type(row[0]) is not type(function)
                        or row[0] != function or not _identifier(row[1]) or row[1] in ancestors
                        or type(row[2]) is not int or type(row[3]) is not int or not 0 <= row[2] < row[3]):
                    raise ValueError(f'invalid source span: {row!r}')
                ancestors.add(row[1])
            links = []
            for row in records('lineage', ('statement', 'source_node')):
                key = handle(statements, row['statement'])
                if not _identifier(row['source_node']) or row['source_node'] not in ancestors:
                    raise ValueError(f'unknown source statement ID: {row!r}')
                links.append([function, identifiers[key], row['source_node']])
            rows['rust_emit_origin'] = links
        return rows
