"""Inspect the same selected function and stripped context the pipeline receives."""
from ...reader.binary_service import BinaryService, PROTOCOL
from ..errors import LLMError


class BinaryTools:
    def _binary_input(self, function=None):
        """The one label's function input: the only one in hand, or the named label of a batch (DESIGN 20.140)."""
        inputs = getattr(self.llvm, 'binaries', None)
        if inputs is not None:
            labels = [getattr(item, 'label', None) for item in inputs]
            if function is not None and function != '':
                if function not in labels:
                    raise LLMError(f'{function!r} is not a label of the input in hand; its labels are '
                                   + ', '.join(str(name) for name in labels))
                chosen = inputs[labels.index(function)]
            elif len(inputs) != 1:
                raise LLMError(f'{len(inputs)} labels are in hand; name one with function=<label> '
                               '(workspace_context.active_input lists each with its ELF, entry and end)')
            else:
                chosen = inputs[0]
            module = getattr(chosen, 'input', chosen)
        else:
            module = self.llvm
        if not module.demand_binary or module.function_entry is None or module.function_end is None:
            raise LLMError('the active input lacks its frozen function bounds')
        return module

    def load_input(self, function_addr, function_endaddr, function=None):
        module = self._binary_input(function)
        if (type(function_addr) is not int or type(function_endaddr) is not int
                or (function_addr, function_endaddr) != (module.function_entry, module.function_end)):
            raise LLMError('load_input must name the complete active target: '
                           f'({module.function_entry}, {module.function_end}); context reads use read_binary')
        from ...reader.extension import ReaderError, reader_facts
        self.refresh()
        program = self.overlay.program
        diagnostics = []
        try:
            loaded = reader_facts(program.readers, module, diagnostics=diagnostics)
        except ReaderError as error:
            import json
            raise LLMError(f'input loader failed: {error}\n' + json.dumps(diagnostics, ensure_ascii=False)) from error
        return dict(schema='rlcrafter.function-input.v1', input_id=module.source_digest,
                    revision=program.revision,
                    binary_id=getattr(module, 'elf_sha256', '') or module.source_digest,
                    function_addr=module.function_entry, function_endaddr=module.function_end,
                    code_ranges=module.code_ranges, boundary='frozen stripped function ranges',
                    instruction_ids=[f.values[1] for f in module.facts if f.relation == 'capstone_instruction'],
                    facts=([[f.relation, *f.values] for f in module.facts]
                           + [[relation, *values] for relation, values, _ in loaded]),
                    reader_relations={name: list(columns) for reader in program.readers
                                      for name, columns in reader.relations},
                    readers=[reader.identifier for reader in program.readers],
                    reader_diagnostics=diagnostics,
                    context_protocol=PROTOCOL)

    def read_binary(self, operation, address=0, size=0, name='', function=None):
        module = self._binary_input(function)
        service = BinaryService(module.binary_path, entry=module.function_entry,
                                binary_id=getattr(module, 'elf_sha256', '') or module.source_digest,
                                ranges=module.code_ranges)
        try:
            return service.query(operation=operation, address=address, size=size, name=name)
        except (ValueError, OSError) as error:
            raise LLMError(f'binary query refused: {error}') from None

    def check_regression(self, functions=None, run_id=None, max_functions=None, status_only=False):
        """Measure a frozen scope, checkpointing each function at one pinned revision."""
        inputs = getattr(self.llvm, 'binaries', None)
        self._binary_input(getattr(inputs[0], 'label', None) if inputs else None)
        from ..regression import check
        return check(self, functions=functions, run_id=run_id, max_functions=max_functions, status_only=status_only)
