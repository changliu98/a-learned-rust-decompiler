"""One resource policy for Python and shell launchers (see limits.yaml).

This file also runs directly, without importing rlcrafter's evaluation machinery::

    python rlcrafter/limits.py --profile workspace --show
    eval "$(python rlcrafter/limits.py --profile pool --shell)"

Configuration is read once per file/profile in a process. Environment overrides
remain supported; CLI callers may override the resulting defaults explicitly.
"""
from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
from typing import Any

import yaml

DEFAULT_FILE = Path(__file__).with_name("limits.yaml")

# Intrinsic tool/protocol defaults. limits.yaml contains the operator policy;
# a custom policy may override any of these names. Keep one typed definition.
_DEFAULTS = {
    # training
    'training.memory_mib': 307200,
    'training.pids': 1024,
    'training.cpus': 16,
    'training.tmpfs_mib': 1024,

    # learning
    'learning.monitor_poll_seconds': 2,
    'learning.batch_functions': 8,
    'learning.batch_seconds': 0,
    'learning.batch_rotate_on_pass': True,
    'learning.rotation_test_pass_rate': 1.0,
    'learning.rotation_instruction_coverage_rate': 0.90,
    'learning.rotation_readability_factor': 2.0,
    'learning.rotation_source_loc_factor': 3.0,
    'learning.rotation_readability_lines': 10.0,
    'learning.rotation_readability_complexity': 2.0,
    'learning.rotation_readability_calls': 3.0,
    'learning.batch_checks': 0,
    'learning.batch_tool_calls': 0,
    'learning.model_turns': 0,
    'learning.rotate_turns': 0,
    'learning.rotate_edits': 0,
    'learning.short_failures': 3,
    'learning.short_failure_seconds': 30,
    'learning.sdk_auto_restart': True,
    'learning.retry_initial_seconds': 15,
    'learning.retry_max_seconds': 300,
    'learning.spend_usd': 0.0,
    'learning.monitor_seconds': 600,
    'learning.auto_correctness': False,
    'learning.workspace': False,
    # A shared team's function programs and oracle readings in one evaluator process (DESIGN 20.107).
    'learning.evaluation_process': False,
    'learning.retained_checks': 20,
    'learning.retained_input_hours': 24,
    'learning.r2i_threshold': 0.85,
    'learning.readability_threshold': 0.0,
    'learning.cast_penalty': False,
    'learning.staging_guard': False,
    # DESIGN 20.43 (Chang, 2026-10-21): each learner run is a fresh conversation,
    # begun at each run's start (the run boundary); nothing of a run's conversation carries.
    'learning.stateless_runs': False,
    # DESIGN 20.126 (Chang, 2026-11-02): the Oxidizer mark a check must reach to move on: every
    # Oxidizer-eval metric within this share of Oxidizer's own value on the function, type F1
    # within this many percentage points (agent/oxidizer_mark.py).
    'learning.oxidizer_mark_ratio': 0.10,
    'learning.oxidizer_mark_f1_points': 5.0,

    # llm
    'llm.context_tokens': 0,
    'llm.compact_at_tokens': 0,
    'llm.compact_fraction': 0.8,
    'llm.socket_seconds': 600,
    'llm.drain_seconds': 900,
    'llm.retry_initial_seconds': 2.0,
    'llm.retry_max_seconds': 60.0,
    'llm.retry_after_max_seconds': 300,
    'llm.silence_floor_seconds': 900,
    'llm.silence_slack_seconds': 300,
    'llm.silent_retries': 2,
    'llm.heartbeat_seconds': 30.0,
    'llm.metadata_seconds': 10,
    'llm.metadata_bytes': 33554432,
    # Characters of one tool result or notice the model's front end shows whole;
    # 0 when the conversation's own capacity is the only bound (MessageDesk.limit).
    'llm.message_chars': 0,
    'llm.tool_calls_per_turn': 16,
    'llm.prose_only_turns': 6,
    'llm.compact_output_tokens': 8192,
    'llm.rules_summary_tokens': 4096,
    'llm.rules_summary_fraction': 0.4,
    'llm.response_reserve_tokens': 2048,
    'llm.response_floor_tokens': 4096,
    'llm.restore_slim_tokens': 150000,
    'llm.restore_result_chars': 150000,

    # reader
    'reader.extension_seconds': 30.0,
    'reader.extension_memory_mib': 2048,
    # DESIGN 20.68/20.70: every execution has one function body, without
    # callees. There is no alternate training or pipeline read mode.
    'reader.training_read': 'function',

    # dedicated optimization pass, each isolated replay
    'optimization.seconds': 30.0,
    'optimization.memory_mib': 65536,
    # Chang, 2026-10-16 (DESIGN 20.24): a failing pass is skipped, its HIR input
    # passed through unchanged and the failure reported; it never refuses a program.
    'optimization.fail_open': True,

    # toolchain
    'toolchain.command_seconds': 120.0,
    'toolchain.memory_mib': 4096,
    'toolchain.pids': 256,
    'toolchain.cpus': 2.0,
    'toolchain.output_bytes': 65536,
    'toolchain.workspace_mib': 1024,
    'toolchain.file_bytes': 262144,

    # pipeline
    'pipeline.seconds': 600.0,
    'pipeline.staging_seconds': 300.0,
    'pipeline.memory': '16G',
    # DESIGN 20.37: the container's soft limit, a fraction of its cgroup memory.max;
    # the evaluation holding the most stops there, by name (0 disables).
    'pipeline.container_memory_fraction': 0.9,
    'pipeline.max_facts': 0,  # no cardinality ceiling unless explicitly requested
    # DESIGN 20.213: compute a stage ahead of its turn once its declared producers have landed.
    'pipeline.stages_ahead': False,
    'pipeline.max_derivations': 8,
    'pipeline.readability_seconds': 10.0,
    'pipeline.rust_compile_seconds': 600,
    'pipeline.rust_version_seconds': 60,
    'pipeline.frontend_seconds': 600.0,
    'pipeline.rule_parse_cache_files': 128,
    # Versions of the rule base whose assembled pipeline is kept (DESIGN 20.59):
    # the reading tools no longer assemble the base again on every call.
    'pipeline.assembled_pipelines': 16,
    'pipeline.knowledge_resident_functions': 4,
    'pipeline.rule_snapshots': 16,
    'pipeline.completed_programs': 256,
    # DESIGN 20.222: what an interface text reads as, what a stage builds as and the stage set of
    # a tree are kept per process, each store up to this many MiB of text (rlcrafter/kept.py).
    'pipeline.reading_cache_mib': 2048,
    # DESIGN 20.222 (Chang, 2026-11-19): the rows a Python stage returned are kept per process and
    # reused for the same code on the same input, up to this many MiB; 0 runs every stage again.
    'pipeline.stage_memo_mib': 0,

    # concurrency
    'concurrency.pool_workers': 4,
    # The one bound on the binaries evaluated at once on this node, by every
    # evaluation together (DESIGN 20.33): one running alone may use them all.
    'concurrency.function_slots': 16,
    'concurrency.oracle_jobs': 8,
    # Candidate builds compiling at once in one oracle root, each in its own Cargo
    # target directory (DESIGN 20.57); one directory, one build at a time, before.
    'concurrency.cargo_builds': 1,
    'concurrency.docker_jobs': 16,
    'concurrency.flowlog_workers': 8,
    'concurrency.python_workers': 4,
    # Threads reading the rule log when a process first replays it (DESIGN 20.213).
    'concurrency.replay_workers': 32,
    # Stage programs the native engine checks at once before a publication (DESIGN 20.222).
    'concurrency.check_workers': 1,
    'concurrency.report_workers': 2,

    # oracle
    'oracle.binding_manifest': '',
    'oracle.search_seconds': 30,
    'oracle.unit_seconds': 0,
    'oracle.unit_search_multiplier': 12,
    'oracle.solver_seconds': 10,
    'oracle.command_seconds': 180,
    'oracle.process_grace_seconds': 180,
    'oracle.cleanup_seconds': 15,
    'oracle.tool_probe_seconds': 30,
    'oracle.partition_passes': 12,
    'oracle.container_memory_gib': 64,
    'oracle.tmpfs_mib': 256,
    'oracle.pointer_bytes': 128,
    'oracle.scalar_bound': 8,
    'oracle.scales': [4, 8, 16, 32],
    'oracle.allocation_bytes': 1048576,
    'oracle.external_bytes': 4096,

    # tests
    'tests.minimum_seconds': 60,
    'tests.case_seconds': 10,
    'tests.memory_kib': 4194304,
    'tests.driver_grace_seconds': 120,
    'tests.cpu_grace_seconds': 30,
    'tests.output_bytes': 1048576,
    'tests.attempts': 4096,

    # binary_tests
    'binary_tests.check_seconds': 5400,
    'binary_tests.suite_seconds': 1200,
    'binary_tests.compile_seconds': 120,
    'binary_tests.jobs': 4,
    'binary_tests.cpus': 16,
    'binary_tests.memory_gib': 16,
    'binary_tests.pids': 512,
    'binary_tests.tmpfs_mib': 512,
    'binary_tests.cleanup_seconds': 30,
    'binary_tests.outer_grace_seconds': 180,

    # diagnostics
    'diagnostics.seconds': 20.0,
    'diagnostics.all_variants': False,
    'diagnostics.candidate_build_seconds': 60,
    'diagnostics.candidate_run_seconds': 60,
    'diagnostics.candidate_events': 4096,
    'diagnostics.value_bytes': 4096,
    'diagnostics.trace_bytes': 8388608,
    'diagnostics.harness_objects': 1024,
    'diagnostics.crash_frames': 32,
    'diagnostics.stack_window_bytes': 8388608,
    'diagnostics.symbolize_seconds': 30,
    'diagnostics.native_seconds': 10,
    'diagnostics.native_outer_seconds': 12,
    'diagnostics.native_cpu_seconds': 5,
    'diagnostics.native_memory_mib': 512,
    'diagnostics.native_instructions': 20000,
    'diagnostics.native_invocations': 256,
    'diagnostics.synthetic_inputs': 8,
    'diagnostics.synthetic_instructions': 4096,
    'diagnostics.synthetic_stack_bytes': 65536,
    'diagnostics.replay_seconds': 120,
    'diagnostics.replay_command_seconds': 60,
    'diagnostics.replay_search_seconds': 30,
    'diagnostics.provenance_facts': 4096,

    # feedback
    'feedback.query_rows': 2000,
    'feedback.query_default_rows': 100,
    'feedback.trace_depth': 6,
    'feedback.trace_derivations': 4,
    'feedback.inline_chars': 60000,
    'feedback.read_chars': 400000,
    'feedback.page_chars': 12000,
    'feedback.store_chars': 20000,
    'feedback.process_summaries': False,
    'feedback.summary_tokens': 16384,
    'feedback.summary_continuations': 6,
    'feedback.summary_reserve_tokens': 4096,
    'feedback.summary_window_fraction': 0.5,
    'feedback.report_seconds': 3600,
    'feedback.report_dispatch_seconds': 120,
    'feedback.report_read_bytes': 12000,
    'feedback.claim_note_chars': 240,
    'feedback.design_note_chars': 4000,
    'feedback.trial_error_chars': 400,
    'feedback.hold_seconds': 900,
    'feedback.hold_reports': 8,
}
_SCHEMA = {key: type(value) for key, value in _DEFAULTS.items()}
# The only execution input unit (DESIGN 20.70).
TRAINING_READS = ("function",)

# Settings that no longer exist, refused by name wherever they are still
# written (a limits file or the environment) instead of being ignored.
_RETIRED = {
    "pipeline.elf_seconds": ("RLCRAFTER_ELF_TIMEOUT",
        "combined ELF execution is retired; use pipeline.seconds for each function (DESIGN 20.70)"),
    "concurrency.function_workers": (
        "RLCRAFTER_FUNCTION_WORKERS",
        "it capped the binaries of one evaluation below concurrency.function_slots, which is now the one "
        "bound on the binaries evaluated at once, by every evaluation together (DESIGN 20.33); set "
        "function_slots instead",
    ),
}

_ENV = {
    "optimization.seconds": ("RLCRAFTER_OPTIMIZATION_SECONDS",),
    "optimization.fail_open": ("RLCRAFTER_OPTIMIZATION_FAIL_OPEN",),
    "learning.batch_functions": ("RLCRAFTER_BATCH_FUNCTIONS",),
    "learning.batch_seconds": ("RLCRAFTER_EXAMPLE_MAX_SECONDS",),
    "learning.batch_checks": ("RLCRAFTER_EXAMPLE_MAX_CHECKS",),
    "learning.batch_tool_calls": ("RLCRAFTER_EXAMPLE_MAX_TOOL_CALLS",),
    "learning.model_turns": ("RLCRAFTER_LLM_TURNS",),
    "learning.rotate_turns": ("RLCRAFTER_ROTATE_EVERY_TURNS",),
    "learning.rotate_edits": ("RLCRAFTER_ROTATE_EVERY_EDITS",),
    "learning.short_failures": ("RLCRAFTER_MAX_SHORT_FAILURES",),
    "learning.short_failure_seconds": ("LEARN_SHORT_FAILURE_SECONDS",),
    "learning.retry_initial_seconds": ("LEARN_RETRY_INITIAL_SECONDS",),
    "learning.retry_max_seconds": ("LEARN_RETRY_MAX_SECONDS",),
    "learning.monitor_seconds": ("LEARN_MONITOR_INTERVAL",),
    "learning.spend_usd": ("LEARN_MAX_USD",),
    "learning.auto_correctness": ("RLCRAFTER_AUTO_CORRECTNESS",),
    "learning.r2i_threshold": ("RLCRAFTER_R2I_THRESHOLD",),
    "learning.readability_threshold": ("RLCRAFTER_READABILITY_THRESHOLD",),
    "learning.cast_penalty": ("RLCRAFTER_READABILITY_CAST_PENALTY",),
    # DESIGN 10.1 and open issue 14: the anti-enumeration guard, one switch from off (rulebase/overlay.py).
    "learning.staging_guard": ("RLCRAFTER_STAGING_GUARD",),
    "learning.stateless_runs": ("RLCRAFTER_STATELESS_RUNS",),
    "reader.training_read": ("RLCRAFTER_TRAINING_READ",),
    "llm.context_tokens": ("RLCRAFTER_LLM_CONTEXT",),
    "llm.compact_at_tokens": ("RLCRAFTER_LLM_COMPACT_AT",),
    "llm.socket_seconds": ("RLCRAFTER_LLM_TIMEOUT",),
    "llm.drain_seconds": ("RLCRAFTER_LLM_DRAIN_WAIT",),
    "llm.restore_slim_tokens": ("RLCRAFTER_LLM_RESTORE_SLIM",),
    "pipeline.seconds": ("RLCRAFTER_PIPELINE_TIMEOUT",),
    "pipeline.memory": ("RLCRAFTER_MEMORY_MAX",),
    "pipeline.container_memory_fraction": ("RLCRAFTER_CONTAINER_MEMORY_FRACTION",),
    "pipeline.max_facts": ("RLCRAFTER_MAX_FACTS",),
    "concurrency.pool_workers": ("RLCRAFTER_POOL_WORKERS",),
    "concurrency.function_slots": ("RLCRAFTER_FUNCTION_SLOTS",),
    "concurrency.oracle_jobs": ("RLCRAFTER_ORACLE_JOBS",),
    "concurrency.cargo_builds": ("RLCRAFTER_CARGO_BUILDS",),
    "concurrency.docker_jobs": ("RLCRAFTER_DOCKER_JOBS",),
    "concurrency.flowlog_workers": ("RLCRAFTER_FLOWLOG_WORKERS",),
    "concurrency.python_workers": ("RLCRAFTER_PYTHON_WORKERS",),
    "oracle.search_seconds": ("RLCRAFTER_ORACLE_TIMEOUT",),
    "oracle.binding_manifest": ("RLCRAFTER_ORACLE_BINDINGS",),
    "oracle.unit_seconds": ("RLCRAFTER_ORACLE_UNIT_TIMEOUT",),
    "oracle.pointer_bytes": ("RLCRAFTER_ORACLE_POINTER_BYTES",),
    "oracle.scalar_bound": ("RLCRAFTER_ORACLE_SCALAR_BOUND",),
    "oracle.scales": ("RLCRAFTER_ORACLE_SCALES",),
    "tests.minimum_seconds": ("RLCRAFTER_ORACLE_TEST_TIMEOUT",),
    "tests.case_seconds": ("RLCRAFTER_ORACLE_TEST_CASE_TIMEOUT",),
    "diagnostics.seconds": ("RLCRAFTER_DIAGNOSTIC_SECONDS",),
    "diagnostics.all_variants": ("RLCRAFTER_DIAGNOSTIC_ALL_VARIANTS",),
    "feedback.inline_chars": ("RLCRAFTER_OBSERVATION_INLINE_CHARS",),
    "feedback.read_chars": ("RLCRAFTER_OBSERVATION_READ_CHARS",),
    "feedback.process_summaries": ("RLCRAFTER_OBSERVATION_PROCESS",),
}

_ZERO_ALLOWED = set("""
learning.batch_seconds learning.batch_checks learning.batch_tool_calls
learning.model_turns learning.rotate_turns learning.rotate_edits learning.spend_usd
learning.rotation_readability_lines learning.rotation_readability_complexity learning.rotation_readability_calls
learning.r2i_threshold learning.readability_threshold llm.context_tokens llm.compact_at_tokens llm.socket_seconds
llm.drain_seconds llm.silent_retries llm.silence_slack_seconds
llm.tool_calls_per_turn llm.prose_only_turns
llm.restore_slim_tokens feedback.inline_chars feedback.read_chars
pipeline.seconds pipeline.max_facts pipeline.container_memory_fraction pipeline.stage_memo_mib
oracle.unit_seconds oracle.container_memory_gib diagnostics.seconds
feedback.trace_depth
""".split())


class LimitsError(ValueError):
    """An invalid resource policy; never silently replace it with defaults."""


class _UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader: _UniqueLoader, node: yaml.MappingNode) -> dict:
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise LimitsError(f"duplicate or non-string YAML key: {key!r}")
        result[key] = loader.construct_object(value_node)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _validate_value(key: str, value: Any) -> Any:
    kind = _SCHEMA[key]
    if kind is float and type(value) in (int, float):
        value = float(value)
    if type(value) is not kind:
        raise LimitsError(f"{key}: expected {kind.__name__}, got {value!r}")
    if kind in (int, float):
        if not math.isfinite(value) or value < 0 or (value == 0 and key not in _ZERO_ALLOWED):
            raise LimitsError(f"{key}: expected a finite {'nonnegative' if key in _ZERO_ALLOWED else 'positive'} number")
    if key in ("llm.compact_fraction", "llm.rules_summary_fraction", "learning.r2i_threshold",
               "learning.readability_threshold", "feedback.summary_window_fraction",
               "pipeline.container_memory_fraction", "learning.oxidizer_mark_ratio",
               "learning.rotation_test_pass_rate", "learning.rotation_instruction_coverage_rate") and value > 1:
        raise LimitsError(f"{key}: must not exceed 1")
    if key == "pipeline.memory" and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[KMGTkmgt]?", value):
        raise LimitsError(f"{key}: expected bytes or a size such as 32G (0 disables)")
    if key == "reader.training_read" and value not in TRAINING_READS:
        raise LimitsError(f"{key}: expected one of {', '.join(TRAINING_READS)}, got {value!r}")
    if key == "oracle.scales" and (any(type(n) is not int or n <= 0 for n in value) or value != sorted(set(value))):
        raise LimitsError(f"{key}: expected increasing positive integers, or []")
    if key == "diagnostics.crash_frames" and value > 100:
        raise LimitsError(f"{key}: the crash marker format supports at most 100 frames")
    return value


def _flatten(document: Any, *, complete: bool, label: str) -> dict:
    if not isinstance(document, dict):
        raise LimitsError(f"{label}: expected a mapping")
    result = {}
    for section, fields in document.items():
        if not isinstance(fields, dict) or not any(key.startswith(section + ".") for key in _SCHEMA):
            raise LimitsError(f"{label}: unknown section {section!r} or non-mapping value")
        for field, value in fields.items():
            key = f"{section}.{field}"
            if key in _RETIRED:
                raise LimitsError(f"{label}: {key!r} is retired: {_RETIRED[key][1]}")
            if key not in _SCHEMA:
                raise LimitsError(f"{label}: unknown setting {key!r}")
            result[key] = _validate_value(key, value)
    if complete and (missing := _SCHEMA.keys() - result.keys()):
        raise LimitsError(f"{label}: missing settings: {', '.join(sorted(missing))}")
    return result


@lru_cache(maxsize=16)
def _base(filename: str, profiles: str) -> dict:
    try:
        document = yaml.load(Path(filename).read_text(), Loader=_UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise LimitsError(f"{filename}: {exc}") from exc
    if not isinstance(document, dict) or document.keys() != {"version", "defaults", "profiles"} or type(document["version"]) is not int or document["version"] != 1:
        raise LimitsError(f"{filename}: expected version: 1, defaults and profiles")
    result = dict(_DEFAULTS)
    result.update(_flatten(document["defaults"], complete=False, label="defaults"))
    if not isinstance(document["profiles"], dict):
        raise LimitsError("profiles: expected a mapping")
    overlays = {name: _flatten(fields, complete=False, label=f"profiles.{name}") for name, fields in document["profiles"].items()}
    for name in filter(None, map(str.strip, profiles.split(","))):
        if name not in overlays:
            raise LimitsError(f"unknown limits profile {name!r}; choices: {', '.join(overlays)}")
        result.update(overlays[name])
    return result


@lru_cache(maxsize=16)
def _absolute(filename: str) -> str:
    return str(Path(filename).expanduser().resolve())


def _location(filename: str | None = None, profiles: str | None = None) -> tuple[str, str]:
    for key, (name, reason) in _RETIRED.items():
        if (os.environ.get(name) or "").strip():
            raise LimitsError(f"{name} ({key}) is retired: {reason}")
    return (_absolute(filename or os.environ.get("RLCRAFTER_LIMITS_FILE") or str(DEFAULT_FILE)),
            profiles if profiles is not None else os.environ.get("RLCRAFTER_LIMITS_PROFILE", ""))


def _environment(key: str, value: Any) -> tuple[Any, str | None]:
    for name in _ENV.get(key, ()):
        raw = os.environ.get(name)
        if raw is None or (not raw.strip() and key != "oracle.scales"):
            continue
        try:
            kind = _SCHEMA[key]
            if kind is bool:
                if raw.strip().lower() not in ("0", "1", "false", "true"):
                    raise ValueError("expected 0/1 or false/true")
                parsed = raw.strip().lower() in ("1", "true")
            elif kind is list:
                parsed = [] if raw.strip() in ("", "0") else [int(n.strip()) for n in raw.split(",")]
            else:
                parsed = kind(raw)
            return _validate_value(key, parsed), name
        except ValueError as exc:
            raise LimitsError(f"{name} ({key}): {exc}") from exc
    return value, None


def get(key: str) -> Any:
    """Return one setting, including an explicit legacy environment override."""
    return _environment(key, _base(*_location())[key])[0]


def resolve(filename: str | None = None, profiles: str | None = None) -> dict:
    values = {key: _environment(key, value)[0] for key, value in _base(*_location(filename, profiles)).items()}
    if values["learning.rotate_turns"] and values["learning.rotate_edits"]:
        raise LimitsError("enable learning.rotate_turns or learning.rotate_edits, not both")
    for small, large in (("feedback.query_default_rows", "feedback.query_rows"),
                         ("feedback.trace_derivations", "pipeline.max_derivations"),
                         ("llm.retry_initial_seconds", "llm.retry_max_seconds"),
                         ("learning.retry_initial_seconds", "learning.retry_max_seconds"),
                         ("feedback.report_dispatch_seconds", "feedback.report_seconds")):
        if values[small] > values[large]:
            raise LimitsError(f"{small} must not exceed {large}")
    if values["feedback.report_read_bytes"] < 4:
        raise LimitsError("feedback.report_read_bytes must fit a complete UTF-8 character (at least 4)")
    return values


# What decides how much runs at once (Chang, 2026-10-18: "change the start
# script to output parallel config"): printed by every start, never set here.
PARALLEL_KEYS = (
    "concurrency.function_slots", "concurrency.python_workers",
    "concurrency.flowlog_workers", "concurrency.oracle_jobs", "concurrency.cargo_builds", "concurrency.docker_jobs",
    "training.cpus", "training.memory_mib", "training.pids",
)


def parallel_config(profiles: str | None = None) -> dict:
    """The effective parallel settings, with the profile they come from (this process's by default)."""

    name = (profiles if profiles is not None else _location()[1]).strip()
    values = resolve(profiles=profiles)
    return dict(profile=name or "defaults", **{key.split(".", 1)[1]: values[key] for key in PARALLEL_KEYS})


def describe_parallel(config: dict) -> str:
    """One line of :func:`parallel_config` for a start log."""

    def many(count, word):
        return f"{count} {word}" + ("" if count == 1 else ("es" if word.endswith("s") else "s"))

    functions = many(config['function_slots'], 'function')
    return (f"profile {config['profile']}: {functions} evaluated at once (function_slots), "
            f"shared across evaluation requests, {config['python_workers']} Python "
            f"and {config['flowlog_workers']} FlowLog threads per function, {config['oracle_jobs']} oracle jobs, "
            f"{many(config['cargo_builds'], 'Cargo build')} at once (cargo_builds) and "
            f"{config['docker_jobs']} Docker jobs; container {config['cpus']} CPUs, {config['memory_mib']} MiB, "
            f"{config['pids']} processes and threads")


def fingerprint(*sections: str) -> str:
    values = resolve()
    if sections:
        values = {key: value for key, value in values.items() if key.split(".")[0] in sections}
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", help="limits YAML (otherwise RLCRAFTER_LIMITS_FILE)")
    parser.add_argument("--profile", help="comma-separated profiles, applied left to right")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--show", action="store_true", help="show effective YAML and environment overrides (default)")
    mode.add_argument("--shell", action="store_true", help="emit quoted shell exports for launchers")
    args = parser.parse_args()
    try:
        filename, profiles = _location(args.file, args.profile)
        values = resolve(filename, profiles)
        if args.shell:
            exports = {"RLCRAFTER_LIMITS_FILE": filename, "RLCRAFTER_LIMITS_PROFILE": profiles}
            for key, names in _ENV.items():
                value = values[key]
                if type(value) is bool or (type(value) is float and value.is_integer()):
                    rendered = str(int(value))
                elif type(value) is list:
                    rendered = ",".join(map(str, value))
                else:
                    rendered = str(value)
                exports.update({name: rendered for name in names})
            for name, value in exports.items():
                print(f"export {name}={shlex.quote(value)}")
        else:
            nested: dict = {}
            for key, value in values.items():
                section, name = key.split(".")
                nested.setdefault(section, {})[name] = value
            overrides = {key: name for key, value in values.items() if (name := _environment(key, value)[1])}
            print(yaml.safe_dump({"file": filename, "profiles": profiles.split(",") if profiles else [],
                                  "environment_overrides": overrides, "effective": nested}, sort_keys=False), end="")
    except LimitsError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
