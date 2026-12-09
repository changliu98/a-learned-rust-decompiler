"""The training/validation filesystem boundary, checked from inside the container.

The operator owns the image, immutable bundle and launcher. Agent code and
compiler/candidate subprocesses inherit one training-only container: no host
network, Docker socket, checkout, validation tree, or previous run state.
This boundary does not claim mutual isolation between jobs of the same run.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .training_bundle import BundleError, digest, read_json, verify, write_json

SCHEMA = "rlcrafter.training-runtime.v1"
MARKER = Path("/run/rlcrafter-training.json")
TRAINING = Path("/training")
APP = Path("/rlcrafter")
STATE = Path("/state")


class IsolationError(RuntimeError):
    pass


def _mounts() -> dict[str, dict]:
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        cells, detail = before.split(), after.split()
        target = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), cells[4])
        mounts[target] = {"options": set(cells[5].split(",")), "fs": detail[0]}
    return mounts


@functools.lru_cache(maxsize=1)
def require_training_runtime() -> dict:
    """Fail closed on an ordinary development container or a forged env flag."""
    try:
        marker = read_json(MARKER)
        if marker.get("schema") != SCHEMA:
            raise IsolationError("no recognized training-runtime receipt")
        mounts = _mounts()
        exact = {"/", str(TRAINING), str(APP), str(STATE), str(MARKER), "/tmp", "/opt/coreutils", "/root",
                 "/etc/hosts", "/etc/hostname", "/etc/resolv.conf"}
        cache = marker.get("flowlog_cache")
        if cache is not None:
            raise IsolationError("FlowLog caching is disabled; launch without --flowlog-cache")
        kernel = {"proc", "sysfs", "tmpfs", "devpts", "mqueue", "cgroup", "cgroup2"}
        for target, mount in mounts.items():
            if target in exact:
                continue
            if mount["fs"] in kernel and any(target == p or target.startswith(p + "/") for p in ("/proc", "/sys", "/dev")):
                continue
            raise IsolationError(f"unexpected mount in training: {target}")
        for target in ("/", str(TRAINING), str(APP), str(MARKER), "/opt/coreutils", "/root"):
            if "ro" not in mounts.get(target, {}).get("options", set()):
                raise IsolationError(f"training requires a read-only mount at {target}")
        for target in ("/opt/coreutils", "/root"):
            if mounts[target]["fs"] != "tmpfs":
                raise IsolationError(f"the image's {target} must be hidden by an empty tmpfs")
            try:
                if any(Path(target).iterdir()):
                    raise IsolationError(f"image source/history remains visible at {target}")
            except PermissionError:
                pass  # the launcher's mode=000 mask is intentionally unreadable
        if "rw" not in mounts.get(str(STATE), {}).get("options", set()):
            raise IsolationError("training state is not its own writable mount")
        if mounts.get("/tmp", {}).get("fs") != "tmpfs":
            raise IsolationError("training needs a private /tmp")
        if os.getuid() == 0:
            raise IsolationError("training must run as a non-root uid")
        status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
        if any(int(status.get(k, "1").strip(), 16) for k in ("CapEff", "CapPrm", "CapBnd")):
            raise IsolationError("training must drop every Linux capability")
        if status.get("NoNewPrivs", "0").strip() != "1":
            raise IsolationError("training requires no-new-privileges")
        if {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
            raise IsolationError("training requires a private network namespace with loopback only")
        if any(Path(p).exists() for p in ("/var/run/docker.sock", "/run/docker.sock", "/run/podman/podman.sock")):
            raise IsolationError("a container-management socket is visible to training")
        bundle = verify(TRAINING, for_execution=True)
        from .toolchain import rustup_run
        compiler = subprocess.run(rustup_run("rustc", "--version"), capture_output=True, text=True, timeout=60)
        if compiler.returncode or compiler.stdout.strip() != bundle.get("rustc"):
            raise IsolationError("the bundle and runtime image name different Rust compilers")
        if not str(Path(__file__).resolve()).startswith(str(APP) + "/"):
            raise IsolationError("training is not executing its frozen framework snapshot")
        return {**marker, "selection": bundle["selection"], "counts": bundle["counts"]}
    except (OSError, ValueError, KeyError, BundleError, subprocess.TimeoutExpired) as error:
        raise IsolationError(
            f"training isolation unavailable: {error}. Use toolchain/train.sh with a prepared training bundle; "
            "toolchain/run.sh is for preparation and fixture checks, not learning"
        ) from None


def require_learning_boundary() -> dict:
    """The engine-facing refusal, before a learner reads inputs or calls a model."""
    from .engine import EngineError
    try:
        return require_training_runtime()
    except IsolationError as error:
        raise EngineError(str(error)) from None


def reader_command(runner: Path, scratch: Path) -> list[str]:
    """The reader's additional boundary: common runtime, runner and stripped input only."""
    require_training_runtime()
    executable = APP / "toolchain/fs-isolate"
    if not executable.is_file():
        raise IsolationError("the frozen framework has no reader filesystem isolator; prepare a new bundle")
    command = [str(executable)]
    for path in ("/usr", "/lib", "/lib64", "/bin", "/opt/python", "/etc/ld.so.cache", "/etc/localtime",
                 "/dev/null", "/dev/urandom", str(runner)):
        if Path(path).exists():
            command += ["--ro", path]
    command += ["--rw", str(scratch), "--", sys.executable, "-I", str(runner)]
    return command


def bootstrap(command: list[str]) -> int:
    receipt = require_training_runtime()
    from .rulebase.policy import activate
    activate(STATE)
    binding = {"schema": SCHEMA, "image": receipt["image"], "selection": receipt['selection']}
    path = STATE / "BINDING.json"
    if path.exists():
        previous = read_json(path)
        if path.is_symlink() or any(previous.get(k, binding[k]) != binding[k] for k in binding):
            raise IsolationError("state belongs to another bundle or image; use a fresh state directory")
        if previous != binding:
            write_json(path, binding)
    elif any(STATE.iterdir()):
        raise IsolationError("unbound training state is not empty; old logs, rules and caches cannot enter this run")
    else:
        write_json(path, binding)
    if receipt.get("container"):
        write_json(STATE / "CONTAINER.json", {"name": receipt["container"], **binding})
    for name in ("home", "tmp", "cargo", "cache", "runs", "examples"):
        (STATE / name).mkdir(exist_ok=True)
    for name in ("registry", "git"):
        destination = STATE / "cargo" / name
        if not destination.exists():
            destination.symlink_to(Path("/opt/cargo") / name)
    # Compiler experiments keep source/context immutable and write only their
    # products into this run's own state. There is no inherited host env file.
    os.environ.update({
        "HOME": str(STATE / "home"), "TMPDIR": str(STATE / "tmp"),
        "CARGO_HOME": str(STATE / "cargo"), "CARGO_TARGET_DIR": str(STATE / "cache/cargo"),
        "CARGO_NET_OFFLINE": "true", "PYTHONDONTWRITEBYTECODE": "1",
        "RLCRAFTER_COREUTILS_SRC": str(TRAINING / "coreutils/source"),
        "RLCRAFTER_RUSTMETRICS_TARGET": str(STATE / "cache/rustmetrics"),
        "RLCRAFTER_ORACLE_RUST_ROOT": str(STATE / "oracle"),
        "RLCRAFTER_EXAMPLES_DIR": str(STATE / "examples"),
        "LEARN_STATE": str(STATE / "runs"), "LEARN_PYTHON": sys.executable,
        "RLCRAFTER_TRAINING_BUNDLE": str(TRAINING),
        "RLCRAFTER_LIMITS_FILE": str(APP / "rlcrafter/limits.yaml"),
        "RLCRAFTER_LIBRARY_INDEX": str(TRAINING / "reference/std.json"),
    })
    os.environ.pop("DOCKER_HOST", None)
    os.environ.pop("RLCRAFTER_SHARED_ROOTS", None)
    os.environ.update(RLCRAFTER_FLOWLOG_CACHE="0", RLCRAFTER_FLOWLOG_DAEMON="0")
    os.environ.pop("RLCRAFTER_FLOWLOG_CACHE_DIR", None)
    os.environ.pop("FLOWLOG_CALL_CACHE", None)
    if not command:
        print(json.dumps({"isolation": "training-container", **receipt}, sort_keys=True))
        return 0
    os.execvp(command[0], command)
    return 127


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "bootstrap"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        if args.action == "check":
            print(json.dumps(require_training_runtime(), sort_keys=True))
            return 0
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        return bootstrap(command)
    except (IsolationError, BundleError, OSError) as error:
        print(f"training isolation refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
