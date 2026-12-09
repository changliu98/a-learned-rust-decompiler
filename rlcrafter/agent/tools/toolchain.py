"""run_toolchain: a command of the agent's in the no-network toolchain container (DESIGN 16, 17).

The worker owns one workspace (``<pool>/toolchain/<track>``), mounted as
``/work`` in every container it starts, so a source written in one call is
compiled in the next and its outputs read in the one after.  The input in
hand is in it as files: ``input.elf``, the stripped binary the facts were
read from, and, in learning, ``input.unstripped.elf``, the same build before
``strip`` with its symbol table (DESIGN 17; Chang, 2026-10-07: "provide the
stripped and unstripped binary, agent should have ability to investigate on
everything on its own"). In verified training, these paths reference the
existing read-only bundle and do not consume the writable workspace quota.
Each target label has its own path, even when many labels refer to one ELF.
Changed local copies are preserved; ``binary=True`` explicitly refreshes input
paths. Outside training, the sibling sandbox receives copies as before. The
unstripped binary is for reference only: the primary target is the stripped
binary, the rules and the reader clauses read it alone, and the rule base is
tested against stripped binaries, in learning and beyond -- every result
says so.  ``files=`` writes texts into the workspace first; ``reset=True``
empties it (the input's two files are placed again).  A command's own
failure is its outcome (exit code, stderr, a timeout), never a refusal;
refusals are for what the tool cannot do: a path climbing out of the
workspace, a file past the cap, a workspace past its size, no sandbox here.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from ..errors import LLMError
from ...limits import get as get_limit
from ...sandbox.container import SandboxError, run_command, sandbox_level, toolchain_receipt, workspace_bytes

_LISTING_MAX = 200
_STRIPPED = "input.elf"
_TWIN = "input.unstripped.elf"
_INPUTS = "inputs"  # a batch: inputs/<label>/input.elf and inputs/<label>/input.unstripped.elf per binary
_MARKER = ".input.json"  # which input the two files were placed for

REFERENCE_ONLY = (f"{_TWIN} is for reference only: the primary target is the stripped {_STRIPPED}, the rules and the "
                  "reader clauses read it alone, and the rule base is tested against stripped binaries, in learning "
                  "and in every test beyond it, where no unstripped binary exists.")


class ToolchainTools:
    """run_toolchain: rustc, cargo --offline, rustfmt, clippy, the LLVM tools, binutils and Python, sandboxed."""

    def _toolchain_workspace(self) -> Path:
        track = str(getattr(self, "track", "") or "worker")
        return Path(self.repository.directory).parent / "toolchain" / track

    def _twin_path(self) -> tuple[Path | None, str]:
        """The unstripped build the input in hand's record keeps, or (None, why not)."""
        from ..inputs import _module_functions
        from ...oracle.records import CorpusRecordError

        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        if not callable(variant) or getattr(oracle, "records", None) is None:
            return None, "this run has no corpus records, so the input names no unstripped twin"
        own = list(_module_functions(self.llvm))
        focus = str(getattr(self, "focus", "") or "")
        name = focus if focus in own else (own[0] if len(own) == 1 else "")
        if not name:
            return None, f"the input has {len(own)} functions and none is in focus; read_source(function=) first"
        try:
            record, level = variant(name, self.llvm.source_name)
        except CorpusRecordError as error:
            return None, str(error)
        original = str(record.build(level).original or "")
        if not original:
            return None, f"the record of {name} keeps no unstripped build (written before DESIGN 17)"
        if not Path(original).is_file():
            return None, f"the record's unstripped build is missing from the corpus ({Path(original).name})"
        return Path(original), ""

    def _batch_members(self) -> tuple[list[dict], str]:
        """A batch's binaries (a training draw: each loaded alone from its fact file) with the stripped
        build and the unstripped twin their records name, or ([], why not)."""
        from ...oracle.records import CorpusRecordError

        binaries = tuple(getattr(self.llvm, "binaries", ()) or ())
        if not binaries:
            return [], "this input names no binary file (a fact file loaded alone)"
        oracle = getattr(self.decompiler, "oracle", None)
        variant = getattr(oracle, "variant", None)
        if not callable(variant) or getattr(oracle, "records", None) is None:
            return [], "this run has no corpus records, so the batch's binaries cannot be named"
        members: list[dict] = []
        for binary in binaries:
            label = str(getattr(binary, "label", "") or "")
            try:
                record, level = variant(label, self.llvm.source_name)
            except CorpusRecordError as error:
                members.append({"label": label, "stripped": None, "unstripped": None, "why_not": str(error)})
                continue
            build = record.build(level)
            stripped = str(build.elf or "")
            twin = str(getattr(build, "original", "") or "")
            member = {"label": label, "stripped": stripped if stripped and Path(stripped).is_file() else None,
                      "unstripped": twin if twin and Path(twin).is_file() else None}
            if member["stripped"] is None:
                member["why_not"] = f"the record's stripped build is missing from the corpus ({Path(stripped).name or '?'})"
            elif member["unstripped"] is None:
                member["why_not"] = ("the record keeps no unstripped build (written before DESIGN 17)" if not twin
                                     else f"the record's unstripped build is missing from the corpus ({Path(twin).name})")
            members.append(member)
        return members, ""

    def _place_batch(self, workspace: Path, members: list[dict], *, again: bool,
                     inventory: dict | None = None) -> dict[str, object]:
        """Every binary of a batch under inputs/<label>/: its stripped build and, in learning, its twin;
        placed once per batch (the marker names which), again on request."""
        key = [[m["label"], m["stripped"], m["unstripped"]] for m in members]
        marker = workspace / _MARKER
        current = None
        if marker.is_file():
            try:
                current = json.loads(marker.read_text(encoding="utf-8"))
            except ValueError:
                current = None
        root = workspace / _INPUTS
        references = {}
        if inventory is not None:
            from ...sandbox.inputs import place_references
            for m in members:
                label = m['label']
                if label in ('', '.', '..') or Path(label).name != label or '\\' in label:
                    raise LLMError(f'invalid toolchain input label: {label!r}')
                for name, source in ((_STRIPPED, m['stripped']), (_TWIN, m['unstripped'])):
                    if source:
                        references[f'{_INPUTS}/{label}/{name}'] = source
            info = place_references(workspace, references, inventory, again=again)
            labels = [m['label'] for m in members if m['stripped']]
            twins = [m['label'] for m in members if m['unstripped']]
            missing = [m.get('why_not') for m in members if m.get('why_not')]
            return {**info, 'stripped': f'{_INPUTS}/<label>/{_STRIPPED}' if labels else None,
                    'unstripped': f'{_INPUTS}/<label>/{_TWIN}' if twins else None,
                    'batch': labels, 'twins': len(twins),
                    'physical_binaries': len({m['stripped'] for m in members if m['stripped']}),
                    **({'why_not': '; '.join(missing[:4])} if missing else {})}
        present = all((root / m["label"] / _STRIPPED).is_file()
                      and (m["unstripped"] is None or (root / m["label"] / _TWIN).is_file())
                      for m in members if m["stripped"])
        placed: list[str] = []
        if again or current != key or not present:
            if root.exists():
                shutil.rmtree(root)  # the inputs of an earlier batch never outlive it
            for m in members:
                if not m["stripped"]:
                    continue
                target = root / m["label"]
                target.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(m["stripped"], target / _STRIPPED)
                (target / _STRIPPED).chmod(0o755)
                placed.append(f"{_INPUTS}/{m['label']}/{_STRIPPED}")
                if m["unstripped"]:
                    shutil.copyfile(m["unstripped"], target / _TWIN)
                    (target / _TWIN).chmod(0o755)
                    placed.append(f"{_INPUTS}/{m['label']}/{_TWIN}")
            marker.write_text(json.dumps(key), encoding="utf-8")
        labels = [m["label"] for m in members if m["stripped"]]
        twins = [m["label"] for m in members if m["unstripped"]]
        missing = {m["label"]: m["why_not"] for m in members if m.get("why_not")}
        return {"stripped": f"{_INPUTS}/<label>/{_STRIPPED}" if labels else None,
                "unstripped": f"{_INPUTS}/<label>/{_TWIN}" if twins else None,
                "batch": labels, "twins": len(twins), "placed": placed,
                **({"why_not": "; ".join(f"{label}: {why}" for label, why in list(missing.items())[:4])} if missing else {})}

    def _place_input(self, workspace: Path, *, again: bool,
                     inventory: dict | None = None) -> dict[str, object]:
        """The input in hand's stripped binary and, in learning, its unstripped twin, in the workspace:
        placed once per input (a marker names which), again on request.  A batch (a training draw)
        places every binary under inputs/<label>/ instead."""
        source = str(getattr(self.llvm, "binary_path", "") or "")
        if not source or not Path(source).is_file():
            members, why_not = self._batch_members()
            if not members:
                return {"stripped": None, "unstripped": None, "placed": [], "why_not": why_not}
            return self._place_batch(workspace, members, again=again, inventory=inventory)
        twin, why_not = self._twin_path()
        if inventory is not None:
            from ...sandbox.inputs import place_references
            references = {_STRIPPED: source}
            if twin is not None:
                references[_TWIN] = str(twin)
            info = place_references(workspace, references, inventory, again=again)
            return {**info, 'stripped': _STRIPPED, 'unstripped': _TWIN if twin is not None else None,
                    'physical_binaries': 1, **({'why_not': why_not} if twin is None else {})}
        stat = Path(source).stat()
        key = {"stripped": str(Path(source).resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
               "unstripped": str(twin.resolve()) if twin is not None else None}
        marker = workspace / _MARKER
        current = None
        if marker.is_file():
            try:
                current = json.loads(marker.read_text(encoding="utf-8"))
            except ValueError:
                current = None
        placed: list[str] = []
        present = (workspace / _STRIPPED).is_file() and (twin is None or (workspace / _TWIN).is_file())
        if again or current != key or not present:
            shutil.copyfile(source, workspace / _STRIPPED)
            (workspace / _STRIPPED).chmod(0o755)
            placed.append(_STRIPPED)
            if twin is not None:
                shutil.copyfile(twin, workspace / _TWIN)
                (workspace / _TWIN).chmod(0o755)
                placed.append(_TWIN)
            elif (workspace / _TWIN).exists():
                (workspace / _TWIN).unlink()  # a twin of an earlier input never outlives it
            marker.write_text(json.dumps(key), encoding="utf-8")
        return {"stripped": _STRIPPED, "unstripped": _TWIN if twin is not None else None, "placed": placed,
                **({"why_not": why_not} if twin is None else {})}

    def run_toolchain(self, command: str = "", files: object = None, binary: object = False, reset: object = False,
                      timeout: object = None, archive_paths: object = None) -> dict[str, object]:
        """Run ``sh -c command`` in the sandbox with your workspace as /work; the outcome, whole."""

        level, detail = sandbox_level()
        if not level:
            raise LLMError(f"run_toolchain cannot run here: {detail}")
        inventory = None
        if level == 'image':
            from ...training_isolation import IsolationError, TRAINING, require_training_runtime
            try:
                require_training_runtime()
                inventory = json.loads((TRAINING / 'BUNDLE.json').read_text())['files']
            except (IsolationError, OSError, ValueError, KeyError) as error:
                raise LLMError(f'run_toolchain training inputs unavailable: {error}') from None
        if archive_paths is not None:
            if command or files or binary or reset or timeout is not None:
                raise LLMError('archive_paths= is a standalone maintenance call; omit command, files, binary, reset and timeout')
            from ...sandbox.archive import ArchiveError, archive_workspace
            try:
                archived = archive_workspace(self._toolchain_workspace(), archive_paths)
            except ArchiveError as error:
                raise LLMError(str(error)) from None
            cap = int(get_limit('toolchain.workspace_mib')) << 20
            return dict(ok=True, sandbox=level, archive=archived,
                        workspace=dict(bytes=archived['after_bytes'], cap_bytes=cap,
                                       over_quota=archived['after_bytes'] > cap),
                        note='No command ran. Selected originals were losslessly archived and verified before removal. '
                             'The tar.gz and SHA-256 manifest remain in your workspace and count toward its quota. '
                             'Read with tar -tzf or tar -xOzf; extract selected entries only when space permits. '
                             'Unselected files and training input references were preserved.')
        if not isinstance(command, str) or not command.strip():
            if not reset and not files and binary is not True:
                raise LLMError("run_toolchain needs command=<a shell command line>, e.g. 'rustc -C opt-level=2 "
                               "--emit=asm main.rs && cat main.s'; files= writes sources first")
        workspace = self._toolchain_workspace()
        if reset is True:
            shutil.rmtree(workspace, ignore_errors=True)
        workspace.mkdir(parents=True, exist_ok=True)
        file_cap = int(get_limit("toolchain.file_bytes"))
        written: list[str] = []
        if files:
            if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
                raise LLMError("files= maps relative paths to text contents, e.g. {'main.rs': 'fn main() {}'}")
            for relative, text in files.items():
                target = Path(relative)
                if target.is_absolute() or ".." in target.parts or not relative.strip():
                    raise LLMError(f"files= path {relative!r} must be relative to the workspace and may not climb out of it")
                if target.name == _MARKER or relative in (_STRIPPED, _TWIN):
                    raise LLMError(f"files= may not overwrite {relative!r}: the input's own files are placed by the tool")
                encoded = text.encode("utf-8", errors="surrogatepass")
                if len(encoded) > file_cap:
                    raise LLMError(f"files= {relative!r} is {len(encoded):,} bytes; a file holds at most {file_cap:,} "
                                   "(toolchain.file_bytes)")
                from ...sandbox.inputs import workspace_target
                from ...training_bundle import BundleError
                try:
                    destination = workspace_target(workspace, relative)
                    if destination.is_symlink():
                        raise BundleError(f'files= may not write through a symlink: {relative!r}')
                    destination.write_bytes(encoded)
                except (BundleError, OSError) as error:
                    raise LLMError(str(error)) from None
                written.append(relative)
        from ...training_bundle import BundleError
        try:
            placed = self._place_input(workspace, again=binary is True, inventory=inventory)
        except (BundleError, OSError) as error:
            raise LLMError(f'toolchain input placement refused: {error}') from None
        written.extend(placed["placed"])
        cap_mib = int(get_limit("toolchain.workspace_mib"))
        size = workspace_bytes(workspace)
        if size > cap_mib << 20:
            raise LLMError(f"your writable workspace holds {size / (1 << 20):.0f} MiB, past its {cap_mib} MiB cap "
                           "(toolchain.workspace_mib); read-only training input references are not charged. "
                           "No command ran. Use run_toolchain(archive_paths=['explicit/path', ...]) as a standalone "
                           "call to losslessly compress selected files/directories into a verified tar.gz and "
                           "manifest in .workspace-archives, without resetting other files. This operation works "
                           "above quota; its compressed output still counts. reset=True empties the entire workspace")
        seconds = float(get_limit("toolchain.command_seconds")) if timeout is None else timeout
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
            raise LLMError("timeout= is a number of seconds, more than 0")
        seconds = min(float(seconds), float(get_limit("toolchain.command_seconds")))
        result = None
        if isinstance(command, str) and command.strip():
            try:
                result = run_command(command, workspace, seconds=seconds, memory_mib=int(get_limit("toolchain.memory_mib")),
                                     pids=int(get_limit("toolchain.pids")), cpus=float(get_limit("toolchain.cpus")),
                                     output_bytes=int(get_limit("toolchain.output_bytes")))
            except SandboxError as error:
                raise LLMError(str(error)) from None
        listing = []
        for path in sorted(workspace.rglob("*")):
            if path.is_file() and not path.is_symlink() and path.name != _MARKER:
                listing.append({"path": str(path.relative_to(workspace)), "bytes": path.stat().st_size})
                if len(listing) >= _LISTING_MAX:
                    break
        receipt = toolchain_receipt()
        payload: dict[str, object] = {
            "ok": True, "sandbox": level, **({"image": detail} if level == "docker" else {}),
            "toolchain": receipt.replace("\n", " ") if receipt else "unknown",
            "input": {"stripped": placed["stripped"], "unstripped": placed["unstripped"],
                      **({"batch": placed["batch"]} if placed.get("batch") else {})},
            "workspace": {"files": listing, "bytes": workspace_bytes(workspace), "written": written,
                          "reset": bool(reset is True),
                          **({key: placed[key] for key in ('storage', 'unique_input_files', 'input_bytes', 'modified')}
                             if inventory is not None and 'storage' in placed else {})},
        }
        if result is not None:
            payload.update({"command": result.command, "exit_code": result.exit_code, "stdout": result.stdout,
                            "stderr": result.stderr, "seconds": result.seconds, "timed_out": result.timed_out,
                            "truncated": result.truncated})
        if level == "image":
            notes = ["This command inherits the verified training container: selected training inputs, required "
                     "dependencies and the read-only framework are visible. Validation, the host checkout, the "
                     "Docker socket and external networking are unavailable. Jobs in this run share that "
                     "training context. RUSTC_BOOTSTRAP=1 is set; cargo is offline."]
        else:
            notes = ["No network, repository or datasets are mounted: the job sees the toolchain and your "
                     "workspace (/work). The image's benchmark checkout is hidden. "
                     "RUSTC_BOOTSTRAP=1 is set, so -Z flags work; cargo is offline."]
        if placed.get("batch"):
            labels = placed["batch"]
            notes.append(f"A batch of {len(labels)} target/optimization inputs, each its own fact program: {_INPUTS}/<label>/{_STRIPPED} is each "
                         f"one's stripped binary" + (f" and {_INPUTS}/<label>/{_TWIN} the same build before strip, symbol "
                         f"table and all, in learning only ({placed['twins']} of {len(labels)} have one)" if placed["unstripped"]
                         else "; no unstripped twins this time") + "; the labels are the batch's function names ("
                         + ", ".join(labels[:3]) + (", ..." if len(labels) > 3 else "") + f"). {REFERENCE_ONLY}"
                         + (f" Not placed: {placed['why_not']}." if placed.get("why_not") else ""))
        elif placed["unstripped"]:
            notes.append(f"{_STRIPPED} is the input's stripped binary and {_TWIN} the same build before strip, symbol "
                         f"table and all, in learning only. {REFERENCE_ONLY}")
        elif placed["stripped"]:
            notes.append(f"{_STRIPPED} is the input's stripped binary; no unstripped twin this time: {placed.get('why_not')}.")
        else:
            notes.append(f"No input file was placed: {placed.get('why_not')}.")
        if inventory is not None and 'storage' in placed:
            notes.append(f"Input paths reference {placed['physical_binaries']} physical ELF binary/binaries in the "
                         "read-only training bundle; their bytes are not duplicated or charged to the writable "
                         "workspace quota. Copy a referenced file to a new workspace path before modifying it. "
                         "Existing modified input copies are preserved and charged normally; binary=True explicitly "
                         "refreshes input paths. All other learner-created files are preserved.")
        if result is not None and result.timed_out:
            notes.append(f"The command was killed at {seconds:g} s (timeout=, at most toolchain.command_seconds).")
        if result is not None and result.truncated:
            notes.append(f"stdout or stderr was cut at {int(get_limit('toolchain.output_bytes')):,} bytes; write to a "
                         "file and read it in pieces (head, sed -n).")
        if receipt and "rust=" in receipt:
            from ...toolchain import rust_toolchain
            pinned = rust_toolchain()
            image_rust = receipt.split("rust=", 1)[1].split()[0]
            if pinned != image_rust:
                notes.append(f"The container's rustc is {image_rust}; the corpus's is {pinned} "
                             "(compile_rust uses it). Addresses and symbol mangling differ between them.")
        payload["note"] = " ".join(notes)
        return payload
