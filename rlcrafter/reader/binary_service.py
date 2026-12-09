"""Read-only stripped-ELF queries, usable inside an isolated relation pass.

This module and extension_runner.py are the only application files needed by
the sandbox service. It reports bytes/decoder metadata, never recovery claims.
"""
from __future__ import annotations

import json
from pathlib import Path

try:
    from .extension_runner import Image
except ImportError:  # The isolated runner mounts these two files beside itself.
    from extension_runner import Image

PROTOCOL = 'rlcrafter.binary-context.v1'
OPERATIONS = ('read', 'decode', 'sections', 'section', 'symbols', 'relocations', 'metadata')


class BinaryService:
    def __init__(self, path, *, entry, binary_id='', ranges=()):
        data = Path(path).read_bytes()
        if len(data) < 64 or data[:6] != b'\x7fELF\x02\x01':
            raise ValueError('binary context requires a little-endian ELF64 image')
        self.image = Image(data, str(path), entry, 'x86-64', {})
        if self.image.elf_machine != 62 or self.image.elf_type not in (2, 3) or any(
                s.kind == 2 or (s.name.startswith(('.debug', '.zdebug')) and not s.allocated)
                for s in self.image.sections):
            raise ValueError('binary context requires a stripped linked x86-64 ELF')
        self.binary_id = binary_id
        self.ranges = tuple(tuple(r) for r in ranges)
        self.queries = []

    @staticmethod
    def _number(value, name):
        if type(value) is not int or value < 0:
            raise ValueError(f'{name} must be a nonnegative integer')
        return value

    def query(self, request=None, **kwargs):
        request = dict(request or {}, **kwargs)
        if set(request) - {'operation', 'address', 'size', 'name'}:
            raise ValueError('binary query accepts operation, address, size and name')
        operation = request.get('operation')
        if operation not in OPERATIONS:
            raise ValueError('binary operation must be one of ' + ', '.join(OPERATIONS))
        address = self._number(request.get('address', 0), 'address')
        size = self._number(request.get('size', 0), 'size')
        name = request.get('name', '')
        if not isinstance(name, str):
            raise ValueError('section name must be a string')
        image = self.image
        if operation in ('read', 'decode'):
            section = image.section_at(address)
            if size <= 0 or section is None or not section.initialized or address + size > section.address + section.size:
                raise ValueError('binary range must fit completely in one initialized allocated section')
            if operation == 'read':
                value = {'address': address, 'size': size, 'bytes': image.read(address, size).hex()}
            else:
                if not section.executable:
                    raise ValueError('decode requires executable bytes')
                instructions = [self._instruction(i, section) for i in image.decode(address, size)]
                if sum(i['size'] for i in instructions) != size:
                    raise ValueError('Capstone did not account for every requested byte')
                value = {'instructions': instructions}
        elif operation == 'sections':
            value = {'sections': [self._section(s) for s in image.sections]}
        elif operation == 'section':
            section = image.section(name)
            if section is None:
                raise ValueError(f'no section {name!r} in this binary')
            value = {**self._section(section), 'bytes': section.data.hex()}
        elif operation == 'symbols':
            value = {'symbols': image.symbols()}
        elif operation == 'relocations':
            value = {'relocations': image.relocations()}
        else:
            value = {'machine': image.machine, 'elf_type': image.elf_type,
                     'entry_point': image.entry_point, 'target_entry': image.entry,
                     'target_ranges': self.ranges, 'size': image.size}
        response = {'protocol': PROTOCOL, 'binary_id': self.binary_id, 'operation': operation, **value}
        # Keep an independent wire value: learned code cannot mutate the receipt.
        self.queries.append(json.loads(json.dumps({'request': request, 'response': response})))
        return response

    def read(self, address, size):
        return bytes.fromhex(self.query(operation='read', address=address, size=size)['bytes'])

    def decode(self, address, size):
        return self.query(operation='decode', address=address, size=size)['instructions']

    @staticmethod
    def _section(section):
        return {key: getattr(section, key) for key in ('index', 'name', 'kind', 'flags', 'address',
                'offset', 'size', 'link', 'info', 'alignment', 'entry_size')}

    @staticmethod
    def _instruction(ins, section):
        import capstone as cs
        row = {'id': section.offset + ins.address - section.address + 1,
               'address': ins.address, 'size': ins.size, 'bytes': bytes(ins.bytes).hex(),
               'instruction_id': ins.id, 'mnemonic': ins.mnemonic, 'op_str': ins.op_str}
        if not ins.id:
            return dict(row, undecoded=True)
        row.update(name=ins.insn_name(), groups=[{'id': g, 'name': ins.group_name(g)} for g in ins.groups],
                   regs_read=list(ins.regs_read), regs_write=list(ins.regs_write),
                   prefix=list(ins.prefix), opcode=list(ins.opcode))
        try:
            reads, writes = ins.regs_access()
            row['register_access'] = {'read': list(reads), 'write': list(writes)}
        except cs.CsError as error:
            row['detail_error'] = str(error)
        row['x86'] = {field: int(getattr(ins, field)) for field in
            ('rex', 'addr_size', 'modrm', 'sib', 'disp', 'sib_scale', 'sib_base', 'sib_index',
             'xop_cc', 'sse_cc', 'avx_cc', 'avx_sae', 'avx_rm', 'modrm_offset',
             'disp_offset', 'disp_size', 'imm_offset', 'imm_size')}
        row['flags'] = {field: hex(getattr(ins, field)) for field in ('eflags', 'fpu_flags')}
        row['operands'] = []
        registers = set(ins.regs_read) | set(ins.regs_write)
        registers.update(row['x86'][key] for key in ('sib_base', 'sib_index'))
        for op in ins.operands:
            operand = {key: getattr(op, key) for key in ('type', 'size', 'access', 'avx_bcast', 'avx_zero_opmask')}
            if op.type == cs.CS_OP_REG:
                operand['register'] = op.reg
                registers.add(op.reg)
            elif op.type == cs.CS_OP_IMM:
                operand['immediate'] = int(op.imm)
            elif op.type == cs.CS_OP_MEM:
                operand['memory'] = {key: int(getattr(op.mem, key)) for key in ('segment', 'base', 'index', 'scale', 'disp')}
                registers.update(operand['memory'][key] for key in ('segment', 'base', 'index'))
            row['operands'].append(operand)
        registers.update(reg for values in row.get('register_access', {}).values() for reg in values)
        row['register_names'] = {str(reg): ins.reg_name(reg) or '' for reg in sorted(registers)}
        return row
