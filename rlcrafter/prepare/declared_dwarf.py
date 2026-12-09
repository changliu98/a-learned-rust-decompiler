"""Read the declared types of selected functions from an unstripped ELF's debug information.

Stand-alone preparation helper, run with the image's pyelftools interpreter
(``OXIDIZER_EVAL_PYTHON``) by ``rlcrafter.prepare.declared``. Standard input is
``{"elf": path, "functions": [{"label", "die", "entry", "crate"}]}``;
standard output is one document per label: the parameters and result of the
function as type nodes, and ``declared_*`` rows for the types they reach
(contracts/declared.yaml). Function bodies, variables, call sites and the
methods listed under a type are never read.

A type node is its DIE offset in ``.debug_info``. A nominal type is defined
(fields, variants) when the signature names it, when the function's own crate
defines it, or when it is the type of a field of such a crate type; every other
nominal type is a named node with its size, alignment and generic arguments
only. ``-1`` is a size or alignment the debug information does not state.
"""
import json
import sys

NOMINAL = ('DW_TAG_structure_type', 'DW_TAG_enumeration_type', 'DW_TAG_union_type')
SCOPES = NOMINAL + ('DW_TAG_namespace',)
ACCESS = {1: 'public', 2: 'protected', 3: 'private'}
POINTER_BYTES = 8   # x86-64, the only machine the reader admits


def attribute(die, name, seen=None):
    """An attribute of a DIE or of the declaration it completes."""
    seen = set() if seen is None else seen
    if die.offset in seen:
        return None
    seen.add(die.offset)
    if name in die.attributes:
        return die, die.attributes[name].value
    for key in ('DW_AT_abstract_origin', 'DW_AT_specification'):
        if key in die.attributes:
            found = attribute(die.get_DIE_from_attribute(key), name, seen)
            if found is not None:
                return found
    return None


def decode(value):
    return value.decode(errors='replace') if isinstance(value, bytes) else str(value)


def referenced(die, name='DW_AT_type'):
    found = attribute(die, name)
    return found[0].get_DIE_from_attribute(name) if found is not None else None


class Reader:
    def __init__(self, dwarf):
        self.dwarf = dwarf
        self.walked = set()

    def parents(self, die):
        """Enclosing scopes, innermost first. One walk of a unit binds every parent in it."""
        if die.cu.cu_offset not in self.walked:
            self.walked.add(die.cu.cu_offset)
            for _ in die.cu.iter_DIEs():
                pass
        scopes, parent = [], die.get_parent()
        while parent is not None and parent.tag in SCOPES:
            scopes.append(parent)
            parent = parent.get_parent()
        return scopes

    def short(self, die):
        return decode(die.attributes['DW_AT_name'].value) if 'DW_AT_name' in die.attributes else ''

    def name(self, die):
        if die.tag == 'DW_TAG_array_type':
            element = referenced(die)
            return '[%s; %s]' % (self.name(element) if element is not None else '?', self.length(die))
        text = self.short(die)
        if die.tag not in NOMINAL or text.startswith(('&', '(', '*', '[')):
            return text
        scopes = [self.short(scope) for scope in reversed(self.parents(die))]
        return '::'.join([*scopes, text])

    def length(self, die):
        for child in die.iter_children():
            if child.tag == 'DW_TAG_subrange_type':
                if 'DW_AT_count' in child.attributes:
                    return int(child.attributes['DW_AT_count'].value)
                if 'DW_AT_upper_bound' in child.attributes:
                    return int(child.attributes['DW_AT_upper_bound'].value) + 1
        return -1

    def kind(self, die):
        text = self.short(die)
        if die.tag == 'DW_TAG_base_type':
            return 'primitive'
        if die.tag == 'DW_TAG_pointer_type':
            for prefix in ('&mut ', '&', '*const ', '*mut '):
                if text.startswith(prefix):
                    return prefix.strip()
            target = referenced(die)
            return 'fn' if target is not None and target.tag == 'DW_TAG_subroutine_type' else 'pointer'
        if die.tag == 'DW_TAG_array_type':
            return '[;]'
        if die.tag == 'DW_TAG_subroutine_type':
            return 'fn'
        if die.tag == 'DW_TAG_union_type':
            return 'union'
        if die.tag == 'DW_TAG_enumeration_type':
            return 'enum'
        if die.tag == 'DW_TAG_structure_type':
            if any(child.tag == 'DW_TAG_variant_part' for child in die.iter_children()):
                return 'enum'
            for prefix, kind in (('&mut [', '&mut []'), ('&[', '&[]'), ('&mut str', '&mut str'), ('&str', '&str'),
                                 ('&mut dyn ', '&mut dyn'), ('&dyn ', '&dyn'), ('(', '()')):
                if text.startswith(prefix):
                    return kind
            return 'struct'
        return 'other'

    def size(self, die):
        if 'DW_AT_byte_size' in die.attributes:
            return int(die.attributes['DW_AT_byte_size'].value)
        if die.tag == 'DW_TAG_pointer_type':
            return POINTER_BYTES
        if die.tag == 'DW_TAG_array_type':
            element, count = referenced(die), self.length(die)
            each = self.size(element) if element is not None else -1
            return each * count if each >= 0 and count >= 0 else -1
        return -1

    def align(self, die):
        if 'DW_AT_alignment' in die.attributes:
            return int(die.attributes['DW_AT_alignment'].value)
        return POINTER_BYTES if die.tag == 'DW_TAG_pointer_type' else -1


class Graph:
    """The rows of one function's declared types."""

    def __init__(self, reader, crate):
        self.reader, self.crate = reader, crate
        self.rows, self.seen, self.defined = [], set(), set()

    def row(self, relation, *values):
        self.rows.append([relation, list(values)])

    def crate_type(self, die):
        return die.tag in NOMINAL and self.reader.name(die).split('::', 1)[0] == self.crate

    def visit(self, die, named):
        """Add a type node; ``named`` is true for a type the signature itself names."""
        reader = self.reader
        pending = [(die, named)]
        while pending:
            die, named = pending.pop()
            kind = reader.kind(die)
            first = die.offset not in self.seen
            if first:
                self.seen.add(die.offset)
                self.row('declared_type', die.offset, kind, reader.name(die), reader.size(die), reader.align(die))
            structural = kind in ('&', '&mut', '*const', '*mut', 'pointer', '[;]', '&[]', '&mut []', '()')
            define = structural or kind in ('struct', 'enum', 'union') and (named or self.crate_type(die))
            arguments = []
            if kind in ('&', '&mut', '*const', '*mut', 'pointer', '[;]'):
                target = referenced(die)
                if target is not None and target.tag != 'DW_TAG_subroutine_type':
                    arguments.append(target)
                if first and kind == '[;]':
                    self.row('declared_type_length', die.offset, reader.length(die))
            elif kind in ('&[]', '&mut []'):
                pointer = next((referenced(child) for child in die.iter_children()
                                if child.tag == 'DW_TAG_member' and reader.short(child) == 'data_ptr'), None)
                element = referenced(pointer) if pointer is not None else None
                if element is not None:
                    arguments.append(element)
            elif kind in ('struct', 'enum', 'union'):
                arguments.extend(self.generic_arguments(die))
            if first:
                for index, argument in enumerate(arguments):
                    self.row('declared_type_arg', die.offset, index, argument.offset)
            pending.extend((argument, named) for argument in arguments)
            if not define or die.offset in self.defined or kind in ('&', '&mut', '*const', '*mut', 'pointer', '[;]',
                                                                    '&[]', '&mut []'):
                continue
            self.defined.add(die.offset)
            # The field types of a crate type are defined too; those of any other type are nodes.
            inner = self.crate_type(die) or kind == '()' and named
            if kind == 'enum':
                pending.extend(self.variants(die, inner))
            else:
                pending.extend(self.fields(die, die, 0, inner))

    def generic_arguments(self, die):
        """The generic type arguments a nominal type's DIE lists; an enum lists them on its variants."""
        listed = [child for child in die.iter_children() if child.tag == 'DW_TAG_template_type_param']
        if not listed and any(child.tag == 'DW_TAG_variant_part' for child in die.iter_children()):
            first = next((child for child in die.iter_children() if child.tag == 'DW_TAG_structure_type'), None)
            listed = [child for child in first.iter_children()
                      if child.tag == 'DW_TAG_template_type_param'] if first is not None else []
        return [found for found in (referenced(child) for child in listed) if found is not None]

    def fields(self, owner, die, base, named):
        """Field rows of ``owner`` read from ``die``; the field types still to visit."""
        found, index = [], 0
        for child in die.iter_children():
            if child.tag != 'DW_TAG_member':
                continue
            field = referenced(child)
            if field is None:
                continue
            offset = int(child.attributes['DW_AT_data_member_location'].value) \
                if 'DW_AT_data_member_location' in child.attributes else -1
            access = ACCESS.get(child.attributes['DW_AT_accessibility'].value, '') \
                if 'DW_AT_accessibility' in child.attributes else ''
            self.row('declared_field', owner.offset, index, self.reader.short(child), field.offset,
                     base + offset if offset >= 0 else -1, self.reader.size(field), access)
            found.append((field, named))
            index += 1
        return found

    def variants(self, die, inner):
        reader, found = self.reader, []
        if die.tag == 'DW_TAG_enumeration_type':
            self.row('declared_tag', die.offset, 0, reader.size(die))
            for index, child in enumerate(c for c in die.iter_children() if c.tag == 'DW_TAG_enumerator'):
                self.row('declared_variant', die.offset, index, reader.short(child), 0)
                self.row('declared_discriminant', die.offset, index, int(child.attributes['DW_AT_const_value'].value))
            return found
        part = next(child for child in die.iter_children() if child.tag == 'DW_TAG_variant_part')
        if 'DW_AT_discr' in part.attributes:
            tag = part.get_DIE_from_attribute('DW_AT_discr')
            width = referenced(tag)
            self.row('declared_tag', die.offset,
                     int(tag.attributes['DW_AT_data_member_location'].value)
                     if 'DW_AT_data_member_location' in tag.attributes else -1,
                     reader.size(width) if width is not None else -1)
        index = 0
        for variant in part.iter_children():
            if variant.tag != 'DW_TAG_variant':
                continue
            member = next((child for child in variant.iter_children() if child.tag == 'DW_TAG_member'), None)
            if member is None:
                continue
            payload = referenced(member)
            base = int(member.attributes['DW_AT_data_member_location'].value) \
                if 'DW_AT_data_member_location' in member.attributes else 0
            self.row('declared_variant', die.offset, index, reader.short(member),
                     payload.offset if payload is not None else 0)
            if 'DW_AT_discr_value' in variant.attributes:
                self.row('declared_discriminant', die.offset, index, int(variant.attributes['DW_AT_discr_value'].value))
            if payload is not None and payload.offset not in self.seen:
                self.seen.add(payload.offset)
                self.defined.add(payload.offset)
                self.row('declared_type', payload.offset, 'variant', reader.name(payload), reader.size(payload),
                         reader.align(payload))
                found.extend(self.fields(payload, payload, base, inner))
            index += 1
        return found


def function(dwarf, reader, item):
    die = dwarf.get_DIE_from_refaddr(int(item['die']))
    if die.tag != 'DW_TAG_subprogram':
        raise ValueError('the bound DIE is not a function definition')
    low = attribute(die, 'DW_AT_low_pc')
    if low is None or int(low[1]) != int(item['entry']):
        raise ValueError('the bound DIE does not start at the label entry')
    graph, parameters = Graph(reader, str(item['crate'])), []
    listed = [child for child in die.iter_children() if child.tag == 'DW_TAG_formal_parameter']
    if not listed:   # a definition that lists none keeps them on its declaration
        declaration = die.get_DIE_from_attribute('DW_AT_specification') \
            if 'DW_AT_specification' in die.attributes else None
        listed = [child for child in declaration.iter_children()
                  if child.tag == 'DW_TAG_formal_parameter'] if declaration is not None else []
    for child in listed:
        kind = referenced(child)
        if kind is None:
            raise ValueError('a parameter states no type')
        name = attribute(child, 'DW_AT_name')
        parameters.append(dict(name=decode(name[1]) if name is not None else '', type=kind.offset))
        graph.visit(kind, True)
    result = referenced(die)
    if result is not None:
        graph.visit(result, True)
    linkage = attribute(die, 'DW_AT_linkage_name')
    return dict(parameters=parameters, result=result.offset if result is not None else None, rows=graph.rows,
                linkage=decode(linkage[1]) if linkage is not None else None)


def read(request):
    from elftools.elf.elffile import ELFFile
    answer = {}
    with open(request['elf'], 'rb') as stream:
        dwarf = ELFFile(stream).get_dwarf_info()
        reader = Reader(dwarf)
        for item in request['functions']:
            try:
                answer[item['label']] = function(dwarf, reader, item)
            except Exception as error:   # named per label; the caller refuses the whole preparation
                answer[item['label']] = dict(error='%s: %s' % (type(error).__name__, error))
    return answer


if __name__ == '__main__':
    print(json.dumps(read(json.load(sys.stdin))))
