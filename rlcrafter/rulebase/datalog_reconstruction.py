"""Run a reconstruction step's Datalog over its declared post-emission snapshot."""
from __future__ import annotations

from ..engine import EngineError, load_program_sources
from ..engine.engine import _check_calls
from ..engine.incremental import _backend_program
from ..steps import SubstepError


def step_program(spec, *, name="reconstruction", relation_arities=None):
    from .rust_optimization import schemas

    source = spec["source"]
    if not isinstance(source, str) or not source.strip():
        raise SubstepError(f"{name}: reconstruction source must be nonempty Datalog")
    try:
        program = load_program_sources({f"{name}.dl": source})
        if program.functions or program.readers:
            raise SubstepError(f"{name}: Datalog reconstruction accepts clauses, not function= or reader= blocks")
        _check_calls(program)
    except EngineError as error:
        raise SubstepError(f"{name}: {error}") from error

    inputs, outputs = spec["inputs"], spec["outputs"]
    heads = {fact.relation for fact in program.facts} | {rule.head.relation for rule in program.rules}
    writes = heads.intersection(inputs)
    if writes:
        raise SubstepError(f"{name}: Datalog derives immutable input(s): {', '.join(sorted(writes))}")
    missing = program.arities.keys() - heads - inputs.keys() - outputs.keys()
    if missing:
        raise SubstepError(f"{name}: undeclared Datalog input(s): {', '.join(sorted(missing))}")
    columns = schemas()
    for table, schema in (inputs | outputs).items():
        expected = len(columns[schema]) if schema in columns else (relation_arities or {}).get(table)
        actual = program.arities.get(table)
        if actual is not None and expected is not None and actual != expected:
            raise SubstepError(f"{name}: Datalog uses {table} with {actual} columns, expected {expected}")
    # Standalone snapshots have no knowledge base to supply a stage's ground facts.
    return _backend_program(program, seed_all=True)


def execute(job, spec, *, cancelled=None):
    from ..engine.flowlog_interp_backend import FlowLogInterpBackend
    from ..pipeline import budget
    from ..toolchain import in_image

    if not in_image():
        raise SubstepError("Datalog reconstruction runs in the toolchain image")
    if job.get("profile"):
        raise SubstepError("profile=true records Python calls and requires a Python reconstruction step")
    if cancelled is not None and cancelled():
        raise SubstepError("Datalog reconstruction cancelled")
    budget.check()
    seconds = min(budget.remaining(), job["limits"]["seconds"])
    if seconds <= 0:
        raise SubstepError("Datalog reconstruction exceeded its deadline")
    rows = {name: [] for name in spec["outputs"]}
    try:
        with budget.scope(fresh=True, seconds=seconds, setting="optimization.seconds"):
            engine = FlowLogInterpBackend(step_program(spec), cancelled=cancelled,
                                         memory_limit_bytes=job["limits"]["memory_mib"] << 20)
            engine.stage_hint("reconstruct")
            engine.push((name, row) for name in engine.translation.inputs
                        for row in job["snapshot"].get(name, ()))
            for name, row in budget.checked(engine.saturate()):
                if name in rows:
                    rows[name].append(row)
    except EngineError as error:
        budget.check()  # Preserve an enclosing function deadline or memory stop.
        raise SubstepError(f"Datalog reconstruction: {error}") from error
    budget.check()
    return rows, "toolchain/flowlog-interp"
