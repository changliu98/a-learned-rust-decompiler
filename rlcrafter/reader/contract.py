"""The execution boundary: one function's evidence per Datalog program."""

from .facts import AssemblyError


def require_function(module) -> None:
    """Reject diagnostic ELF reads and combined inputs before any execution.

    ``load_asm`` can inspect an ELF without running rules. Only its explicit
    function read, or a single-function structured fixture, can enter the
    pipeline. A prepared cohort is dispatched outside this boundary.
    """
    if getattr(module, "binaries", None) or getattr(module, "builds", None):
        raise AssemblyError("a pipeline execution requires one function, not a combined input")
    if getattr(module, "raw_disassembly", False):
        if getattr(module, "function_entry", None) is None:
            raise AssemblyError("the pipeline requires one function input; select --entry on an ELF "
                                "or prepare function facts (whole_elf and label_entries are retired)")
        return
    # Old structured assembly fixtures remain useful for unit checks, but
    # neither another function's body nor a callee's body may enter the run.
    facts = getattr(module, "facts", ())
    bodies = {fact.values[0] for fact in facts if fact.relation == "asm_scope"}
    owners = {fact.values[0] for fact in facts if fact.relation == "asm_instruction"}
    if len(bodies) != 1 or not owners <= bodies:
        raise AssemblyError("the pipeline requires facts for exactly one function")


def require_inputs(module) -> None:
    """Check a sole function or a presentation of separate function inputs."""
    from .training import Batch

    if isinstance(module, Batch):
        if module.facts or len(module.inputs) != len(module.binaries):
            raise AssemblyError("a cohort must contain one independent input per function label")
        for item in module.inputs:
            require_function(item)
    else:
        require_function(module)
