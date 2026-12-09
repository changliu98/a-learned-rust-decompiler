"""The container sandbox: the agent's commands and its reader clauses, in a container with no network.

Chang, 2026-10-07: "allow it to execute rust compiler related cmd it want
in a docker container, but with no internet access", and then "we should
make everything consistent, all through docker" (DESIGN 16, 17).  The
container is the boundary, and there is one way to make it: a fresh
container of the toolchain image (``toolchain/``: rustc, cargo with its
offline registry, rustfmt, clippy, the LLVM tools, binutils, Python) with
``--network none``, no capability, no new privileges, a memory, process and
CPU limit, a deadline, and exactly the mounts the caller names: the worker's
workspace at ``/work`` for a command of the agent's, the stripped binary and
the runner for a reader clause.  Nothing of the repository, the datasets or
the host is in it.

Where the framework itself runs inside the image (``toolchain/run.sh
--docker``), the docker socket and client are passed in, and a sandbox is a
*sibling* container of the same image: the daemon mounts host paths, so a
mount source has to be a path the image shares with the host at its own
name (``RLCRAFTER_SHARED_ROOTS``, the repository); anything else is refused
by name. Without the socket, subprocess execution at the ``image`` level
requires the verified training container (DESIGN 20.7). It inherits the
training-only filesystem and network boundary, deadline and output cap;
there is no process fallback in an unrestricted development container.

Output is read back through files, never piped into memory whole: a
command that prints a gigabyte is cut at the cap and says so.
"""
from __future__ import annotations

import functools
import os
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from ..toolchain import MARKER, image_receipt, in_image

IMAGE_VARIABLE = "RLCRAFTER_IMAGE"
LEVEL_VARIABLE = "RLCRAFTER_TOOLCHAIN_SANDBOX"  # "docker" | "image" to force a level
SHARED_VARIABLE = "RLCRAFTER_SHARED_ROOTS"  # paths the image mounts at their own host name, ':'-separated


class SandboxError(Exception):
    """The sandbox could not run at all; the message names why."""


@dataclass(frozen=True)
class SandboxResult:
    command: str
    exit_code: int | None
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool
    truncated: bool
    level: str  # "docker" | "image"
    image: str


def image_name() -> str:
    """The toolchain image's tag: the variable, else the one the image's own receipt names, else ''."""
    named = os.environ.get(IMAGE_VARIABLE, "").strip()
    if named:
        return named
    receipt = image_receipt()
    if receipt.get("rust") and receipt.get("llvm"):
        return f"rlcrafter-toolchain:{receipt['rust']}-llvm{receipt['llvm']}"
    return ""


def shared_roots() -> tuple[Path, ...]:
    """The paths the image shares with the host under the same name (none means: not inside the image,
    every path is the host's own)."""
    named = os.environ.get(SHARED_VARIABLE, "").strip()
    return tuple(Path(part).resolve() for part in named.split(":") if part.strip())


@functools.lru_cache(maxsize=1)
def sandbox_level() -> tuple[str, str]:
    """``("docker", image)`` when a container of the image can be started here (a docker client that reaches
    a daemon holding the image: the host, or the image with the socket passed in), ``("image", marker)``
    inside the image without one, else ``("", reason)``."""
    forced = os.environ.get(LEVEL_VARIABLE, "").strip()
    if forced == "image":
        return ("image", MARKER.read_text().strip()) if MARKER.is_file() else \
            ("", f"{LEVEL_VARIABLE}=image outside the toolchain image")
    image = image_name()
    if shutil.which("docker"):
        if not image:
            if forced == "docker":
                return "", f"docker is on PATH but no image is named ({IMAGE_VARIABLE}; toolchain/run.sh sets it)"
        else:
            try:
                probe = subprocess.run(["docker", "image", "inspect", image, "--format", "{{.Id}}"],
                                       capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                probe = None
            if probe is not None and probe.returncode == 0:
                return "docker", image
            if forced == "docker":
                return "", f"docker is on PATH but the image {image} is not built (toolchain/build.sh)"
    if MARKER.is_file():
        return "image", MARKER.read_text().strip()
    return "", (f"no docker with the image {image or '(unnamed: ' + IMAGE_VARIABLE + ')'} on this host and not "
                "inside the toolchain image; toolchain/build.sh builds the image, toolchain/run.sh runs in it")


def host_path(path: str | Path) -> Path:
    """A mount source for a sibling container: inside the image it must lie under a shared root, since the
    daemon mounts the host's paths; refused by name otherwise."""
    resolved = Path(path).resolve()
    if not in_image():
        return resolved
    roots = shared_roots()
    if any(resolved == root or root in resolved.parents for root in roots):
        return resolved
    raise SandboxError(
        f"{resolved} is not under a path the image shares with the host "
        f"({SHARED_VARIABLE}={':'.join(map(str, roots)) or 'unset'}): a sibling container mounts host paths "
        "only, so a sandbox input has to live under the repository (toolchain/run.sh --docker shares it)"
    )


@functools.lru_cache(maxsize=1)
def toolchain_receipt() -> str:
    """The image's /opt/TOOLCHAIN lines (rust, llvm, python, coreutils versions), once."""
    if MARKER.is_file():
        return MARKER.read_text().strip()
    level, detail = sandbox_level()
    if level != "docker":
        return ""
    try:
        done = subprocess.run(["docker", "run", "--rm", "--network", "none", detail, "cat", str(MARKER)],
                              capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def container_argv(command: Iterable[str], *, name: str, mounts: Iterable[tuple[Path, str, bool]], workdir: str,
                   env: Mapping[str, str], memory_mib: int, pids: int, cpus: float, interactive: bool = False,
                   image: str = "") -> list[str]:
    """``docker run`` of one command in a fresh, isolated container of the image: no network, no
    capability, no new privileges, the limits, a private /tmp, the named mounts and nothing else."""
    argv = ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", f"{int(memory_mib)}m", "--pids-limit", str(int(pids)), "--cpus", f"{float(cpus):g}",
            "--tmpfs", "/tmp:rw,size=1g,exec",
            "--tmpfs", "/opt/coreutils:ro,noexec,nosuid,nodev,mode=000",
            "--tmpfs", "/root:ro,noexec,nosuid,nodev,mode=000"]
    if interactive:
        argv.append("-i")
    for source, target, readonly in mounts:
        if target == "/opt/coreutils" or target.startswith("/opt/coreutils/") or target in ("/", "/root"):
            raise SandboxError(f"a job mount may not expose the hidden image source: {target}")
        argv += ["-v", f"{source}:{target}" + (":ro" if readonly else "")]
    argv += ["-w", workdir]
    for key, value in env.items():
        argv += ["-e", f"{key}={value}"]
    setup = ('mkdir -p "$CARGO_HOME" "$HOME"; '
             'ln -s /opt/cargo/registry "$CARGO_HOME/registry"; '
             'ln -s /opt/cargo/git "$CARGO_HOME/git"; exec "$@"')
    argv += [image or sandbox_level()[1], "sh", "-c", setup, "rlcrafter-job", *command]
    return argv


def _with_llvm_path(command: str) -> str:
    """The command under a PATH that also holds the toolchain's LLVM tools (RLCRAFTER_LLVM_BIN in the image)."""
    return 'PATH="$PATH${RLCRAFTER_LLVM_BIN:+:$RLCRAFTER_LLVM_BIN}"; export PATH; ' + command


def _read_capped(path: Path, cap: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
    except OSError:
        return "", False
    with path.open("rb") as stream:
        data = stream.read(cap)
    return data.decode("utf-8", errors="replace"), size > cap


def _kill(process: subprocess.Popen, name: str, level: str) -> None:
    if level == "docker":
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=60)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        process.kill()
    process.wait()


_BASE_ENVIRONMENT = {"HOME": "/tmp/home", "TMPDIR": "/tmp", "CARGO_HOME": "/tmp/cargo", "RUSTC_BOOTSTRAP": "1", "CARGO_NET_OFFLINE": "true",
                     "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"}

# What the direct level (training, no docker socket) passes from the outer
# container: the image's own toolchain environment, as a sibling container of
# the image sees it in its ENV. Without RLCRAFTER_FLOWLOG_INTERP_BIN a
# learner's local check could not reach the engine evaluation runs on, and
# validated on the Python reference evaluator instead (DESIGN 20.28). The
# Oxidizer-eval variables go together: the modules a shell command may import
# (oxidizer_eval, source_index, source_bindings, fragment_probe, the driver)
# read the venv's python and the ground-truth toolchain beside the root. RLCRAFTER_RUSTMETRICS_TARGET is
# where training builds the current rustmetrics (training_isolation: state cache/rustmetrics); without it a
# shell command importing emit.rust_spans looked for that build under the read-only /rlcrafter and failed
# to rebuild it there (2026-11-03 08:35Z, DESIGN 20.143).
DIRECT_ENVIRONMENT = ("PATH", "CARGO_HOME", "RUSTUP_HOME", "RLCRAFTER_RUST_TOOLCHAIN", "RLCRAFTER_LLVM_BIN",
                      "RLCRAFTER_COREUTILS_SRC", "RLCRAFTER_FLOWLOG_INTERP_BIN", "RLCRAFTER_RUSTMETRICS_BIN",
                      "RLCRAFTER_RUSTMETRICS_TARGET",
                      "OXIDIZER_EVAL_ROOT", "OXIDIZER_EVAL_PYTHON", "OXIDIZER_GROUND_TRUTH_TOOLCHAIN",
                      "UV_PYTHON_INSTALL_DIR")


def run_command(command: str, workspace: Path, *, seconds: float, memory_mib: int, pids: int, cpus: float,
                output_bytes: int) -> SandboxResult:
    """Run ``sh -c command`` with ``workspace`` as /work, under the limits; the outcome, never an exception
    for the command's own failure."""
    level, detail = sandbox_level()
    if not level:
        raise SandboxError(detail)
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    capture = workspace.parent / f".{workspace.name}-capture"
    capture.mkdir(parents=True, exist_ok=True)
    stdout_path, stderr_path = capture / "stdout", capture / "stderr"
    name = f"rlcrafter-toolchain-{uuid.uuid4().hex[:12]}"
    if level == "docker":
        argv = container_argv(["sh", "-c", _with_llvm_path(command)], name=name,
                              mounts=[(host_path(workspace), "/work", False)], workdir="/work", env=_BASE_ENVIRONMENT,
                              memory_mib=memory_mib, pids=pids, cpus=cpus, image=detail)
        env = None
        cwd = None
    else:
        from ..training_isolation import IsolationError, require_training_runtime
        try:
            require_training_runtime()
        except IsolationError as error:
            raise SandboxError(str(error)) from None
        home = Path("/tmp/home")
        home.mkdir(parents=True, exist_ok=True)
        argv = ["sh", "-c", _with_llvm_path(command)]
        env = {**_BASE_ENVIRONMENT, **{k: v for k, v in os.environ.items() if k in DIRECT_ENVIRONMENT}}
        cwd = str(workspace)
    started = time.monotonic()
    timed_out = False
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        try:
            process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       start_new_session=True)
        except OSError as error:
            raise SandboxError(f"the sandbox could not start: {error}") from None
        try:
            code = process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(process, name, level)
            code = None
    elapsed = time.monotonic() - started
    stdout, cut_out = _read_capped(stdout_path, output_bytes)
    stderr, cut_err = _read_capped(stderr_path, output_bytes)
    shutil.rmtree(capture, ignore_errors=True)
    return SandboxResult(command=command, exit_code=code, stdout=stdout, stderr=stderr, seconds=round(elapsed, 2),
                         timed_out=timed_out, truncated=cut_out or cut_err, level=level,
                         image=detail if level == "docker" else "")


def run_in_container(command: Iterable[str], *, mounts: Iterable[tuple[Path, str, bool]], stdin: str, seconds: float,
                     memory_mib: int, pids: int, cpus: float, env: Mapping[str, str] | None = None,
                     workdir: str = "/tmp", prefix: str = "rlcrafter-sandbox", check_cancelled=None) -> tuple[int | None, str, str, bool]:
    """One program in a fresh container of the image with its input on stdin and its output captured:
    ``(exit code, stdout, stderr, timed out)``.  The docker level only; the caller checks the level."""
    level, detail = sandbox_level()
    if level != "docker":
        raise SandboxError(detail or f"the {level} level starts no container")
    name = f"{prefix}-{uuid.uuid4().hex[:12]}"
    argv = container_argv(list(command), name=name, mounts=[(host_path(source), target, ro) for source, target, ro in mounts],
                          workdir=workdir, env={**_BASE_ENVIRONMENT, **(env or {})}, memory_mib=memory_mib, pids=pids,
                          cpus=cpus, interactive=True, image=detail)
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
    except OSError as error:
        raise SandboxError(f"the sandbox could not start: {error}") from None
    try:
        if check_cancelled is None:
            stdout, stderr = process.communicate(stdin, timeout=seconds)
        else:
            expires = time.monotonic() + seconds
            pending = stdin
            while True:
                check_cancelled()
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, seconds)
                try:
                    stdout, stderr = process.communicate(pending, timeout=min(.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    pending = None
    except subprocess.TimeoutExpired:
        _kill(process, name, level)
        stdout, stderr = process.communicate()
        return None, stdout, stderr, True
    except BaseException:
        _kill(process, name, level)
        raise
    return process.returncode, stdout, stderr, False


def workspace_bytes(workspace: Path) -> int:
    total = 0
    for path in Path(workspace).rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total
