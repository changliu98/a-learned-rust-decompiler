"""The reader: a stripped x86-64 ELF as Capstone facts, and the helpers over a loaded module.

``capstone_input`` publishes the flat ``capstone_*`` evidence and the uninterpreted data rows of a
stripped ELF; ``loader`` reads an ELF or a prepared fact cache through the one frontend; ``facts``
is the assembly module and its columns; ``machine`` the machine description selected from the ELF
header; ``training`` the frozen training set a round draws from; ``extension`` the agent's own
reader clauses; ``elf`` the ELF image the reader and the judges read.
"""

from __future__ import annotations

from .facts import AssemblyModule


def rescope_module(module: AssemblyModule, functions: tuple[str, ...]) -> AssemblyModule:
    """The loaded module narrowed to ``functions``, with the identities the whole module assigned."""

    return module.scope(functions)


def module_functions(module: AssemblyModule) -> tuple[str, ...]:
    """The functions one loaded module defines (a stand-in without facts defines none)."""

    if getattr(module, "raw_disassembly", False):
        return tuple(module.function_identities)
    facts = getattr(module, "facts", ())
    targets = {f.values[0] for f in facts if f.relation == "asm_scope" and f.values[1] == "target"}
    return tuple(sorted(str(f.values[1]) for f in facts
                        if f.relation == "asm_function" and f.values[0] in targets))


def module_identities(module: AssemblyModule) -> dict[str, tuple[int, int]]:
    """Each function's stable identity, as the whole module assigned it."""

    return getattr(module, "function_identities", {})


__all__ = ["AssemblyModule", "module_functions", "module_identities", "rescope_module"]
