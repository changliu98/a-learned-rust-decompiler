"""Prepare a training-only filesystem from the neutral preparation manifests.

This is an operator/preparation tool, never a learner tool. It copies selected
programs and their local Cargo dependencies, not the inventory, Git history,
build caches, source patch, or validation results. Originals are read-only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile
import threading
import tomllib

import yaml

from .state_storage import STATE_SCRATCH, scratch_reason

SCHEMA = "rlcrafter.training-bundle.v1"
ROOT = Path(__file__).resolve().parents[1]
OMIT = {".git", "__pycache__", "target", ".pytest_cache", "node_modules"}


class BundleError(ValueError):
    pass


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative(value: object) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise BundleError(f"expected a relative file path, got {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in ("..", ".git") for p in path.parts):
        raise BundleError(f"path escapes the permitted input: {value!r}")
    return Path(*path.parts)


def inside(root: Path, value: object) -> Path:
    path = root / relative(value)
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        if cursor.is_symlink():
            raise BundleError(f"symlink is not a training input: {cursor}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise BundleError(f"input escapes its root: {path}")
    return path


def copy_file(source: Path, target: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise BundleError(f"expected a regular input file: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    before = source.stat()
    shutil.copyfile(source, target)  # never a link into the preparation tree
    after = source.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise BundleError(f"preparation input changed while being copied: {source}")
    target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)


def copy_tree(source: Path, target: Path, *, link_files: tuple[Path, ...] = ()) -> None:
    if source.is_symlink() or not source.is_dir():
        raise BundleError(f"expected an input directory: {source}")
    target.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.iterdir()):
        if path.name in OMIT:
            continue
        if path.is_symlink():
            # Upstream crate LICENSE links share the root license. Materialize
            # only explicitly admitted common files, never arbitrary targets.
            resolved = path.resolve()
            if resolved not in link_files:
                raise BundleError(f"symlink is not an admitted common file: {path}")
            copy_file(resolved, target / path.name)
            continue
        if path.is_dir():
            copy_tree(path, target / path.name, link_files=link_files)
        else:
            copy_file(path, target / path.name)


def write_json(path: Path, value: object) -> None:
    """Replace ``path`` with a new file: never rewrite an inode in place, which a
    hard-linked successor state shares with the original (DESIGN 20.27)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
    os.replace(temporary, path)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise BundleError(f"cannot read {path}: {error}") from None
    if not isinstance(value, dict):
        raise BundleError(f"{path}: expected a JSON object")
    return value


def _toml(value):
    """Small TOML writer for a virtual workspace, preserving parsed values."""
    if isinstance(value, dict):
        return "{ " + ", ".join(json.dumps(k) + " = " + _toml(v) for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    if type(value) in (str, int, float, bool):
        return json.dumps(value, ensure_ascii=False)
    raise BundleError(f"unsupported Cargo manifest value: {type(value).__name__}")


def cargo_context(source: Path, target: Path, packages: set[str]) -> list[str]:
    """Copy the selected local package closure into a virtual Cargo workspace.

    Crate source files are unchanged. Only the root workspace membership and
    inherited dependency table are narrowed; Cargo checks the resulting context
    offline without compiling or executing a build script.
    """
    document = tomllib.loads((source / "Cargo.toml").read_text())
    workspace = document["workspace"]
    inherited = workspace.get("dependencies", {})
    pending = [source / "src/uu" / name.removeprefix("uu_") / "Cargo.toml" for name in packages]
    chosen: dict[str, Path] = {}
    used: set[str] = set()
    while pending:
        path = pending.pop()
        path = inside(source, path.relative_to(source).as_posix())
        data = tomllib.loads(path.read_text())
        name = data["package"]["name"]
        if name in chosen:
            continue
        chosen[name] = path.parent
        tables = [data, *data.get("target", {}).values()]
        for table in tables:
            for kind in ("dependencies", "build-dependencies", "dev-dependencies"):
                for dep, value in table.get(kind, {}).items():
                    value = value if isinstance(value, dict) else {"version": value}
                    base = path.parent
                    if value.get("workspace"):
                        used.add(dep)
                        definition = inherited.get(dep)
                        if definition is None:
                            raise BundleError(f"{name}: missing inherited dependency {dep}")
                        value = definition if isinstance(definition, dict) else {"version": definition}
                        base = source
                    if "path" in value:
                        dependency = (base / value["path"]).resolve()
                        if not dependency.is_relative_to(source.resolve()):
                            raise BundleError(f"{name}: dependency escapes the source tree: {dep}")
                        metadata = tomllib.loads((dependency / "Cargo.toml").read_text())
                        actual = metadata["package"]["name"]
                        if actual.startswith("uu_") and actual not in packages:
                            raise BundleError(f"{name}: dependency {actual} is an unselected utility; declare its exposure first")
                        pending.append(dependency / "Cargo.toml")
    members = sorted(str(path.relative_to(source)) for path in chosen.values())
    for member in members:
        copy_tree(inside(source, member), target / member, link_files=((source / "LICENSE").resolve(),))
    if 'uucore' in chosen:
        # These two translation catalogs are fixtures of uucore's own locale
        # tests (setup_localization("test")), not the test utility's source,
        # binary, tests or validation results. Admit only the named data files.
        fixture_files = ['src/uu/test/locales/en-US.ftl', 'src/uu/test/locales/fr-FR.ftl']
        for filename in fixture_files:
            copy_file(inside(source, filename), target / filename)
        write_json(target / 'TEST_FIXTURES.json', {
            'consumer': 'uucore native locale unit tests',
            'files': fixture_files,
            'scope': 'translation data only; no unselected utility implementation or validation feedback',
        })
    for filename in ("README.package.md", "LICENSE", "Cargo.lock"):
        if (source / filename).is_file():
            copy_file(source / filename, target / filename)
    reduced = {"resolver": workspace.get("resolver", "2"), "members": members,
               "package": workspace.get("package", {}), "lints": workspace.get("lints", {}),
               "dependencies": {key: inherited[key] for key in sorted(used)}}
    root = {"workspace": reduced}
    if "profile" in document:
        root["profile"] = document["profile"]
    if document.get("patch") or document.get("replace"):
        raise BundleError("Cargo patch/replace tables need an explicit dependency-exposure review")
    (target / "Cargo.toml").write_text("\n".join(f"{k} = {_toml(v)}" for k, v in root.items()) + "\n")
    # Resolve the narrowed workspace as well as listing its members: --no-deps
    # does not update the lockfile, so it alone cannot certify a --locked build.
    done = subprocess.run(["cargo", "metadata", "--offline", "--format-version", "1"],
                          cwd=target, capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise BundleError("training Cargo context is not usable offline: " + done.stderr[-3000:])
    original = tomllib.loads((source / "Cargo.lock").read_text())
    resolved = tomllib.loads((target / "Cargo.lock").read_text())
    identities = {(p['name'], p['version'], p.get('source')) for p in original['package']}
    changed = [p['name'] for p in resolved['package']
               if p.get('source') and (p['name'], p['version'], p.get('source')) not in identities]
    if changed:
        raise BundleError(f"reduced workspace changed locked dependency versions: {sorted(changed)}")
    return sorted(chosen)


def app_sources() -> dict[str, Path]:
    """The framework files of this checkout that ``app/`` holds, by their bundle path.

    One listing for the snapshot, for the in-place update of a campaign's
    bundle (DESIGN 20.30: the files change, the directory does not) and for
    the check that a campaign runs this checkout
    (``compare_deployment``, ``--compare``).  The reader boundary binary is built
    beside them, not listed.
    """

    sources: dict[str, Path] = {}

    def tree(source: Path, prefix: str) -> None:
        if source.is_symlink() or not source.is_dir():
            raise BundleError(f"expected an input directory: {source}")
        for path in sorted(source.iterdir()):
            if path.name in OMIT:
                continue
            if path.is_symlink():
                raise BundleError(f"symlink is not an admitted common file: {path}")
            if path.is_dir():
                tree(path, f"{prefix}/{path.name}")
            else:
                sources[f"{prefix}/{path.name}"] = path

    tree(ROOT / "rlcrafter", "rlcrafter")
    tree(ROOT / "tools" / "rustmetrics", "tools/rustmetrics")
    tree(ROOT / "toolchain" / "oxidizer-eval", "toolchain/oxidizer-eval")
    # compile_rust imports the build recipe; this is framework code only.
    sources["datasets/prepare_rust_corpus.py"] = ROOT / "datasets/prepare_rust_corpus.py"
    sources["toolchain/fs_isolate.c"] = ROOT / "toolchain/fs_isolate.c"
    # The SDK transport's source only (one level), never its host copy, environment or campaign.
    for path in sorted((ROOT / 'codex-sdk').iterdir()):
        if not path.is_symlink() and path.is_file() and (path.suffix in (".py", ".sh", ".md", ".mjs")
                                                         or path.name == 'requirements.txt'):
            sources[path.relative_to(ROOT).as_posix()] = path
    return sources


def snapshot_app(destination: Path) -> None:
    for relative, path in app_sources().items():
        copy_file(path, destination / relative)
    compiled = subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror",
                               str(destination / "toolchain/fs_isolate.c"),
                               "-o", str(destination / "toolchain/fs-isolate")],
                              capture_output=True, text=True, timeout=60)
    if compiled.returncode:
        raise BundleError("cannot build the reader filesystem boundary: " + compiled.stderr[-2000:])


def selected_functions(spec: dict, functions: list[dict], levels: list[str]) -> list[dict]:
    """The representative functions a selection names for one utility (DESIGN 20.36).

    Each entry names a prepared function by its manifest ``path`` and source
    ``line`` (a path alone can name two trait implementations). The function
    must have native tests and exactly one entry in the utility's binary at
    every optimization level, and may be named once. ``function`` and
    ``coverage`` are for the reader of the selection file; nothing is inferred
    from names.
    """
    entries = spec.get("functions")
    if not isinstance(entries, list) or not entries:
        raise BundleError(f"{spec['name']}: functions must be a non-empty list of named functions")
    chosen, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or type(entry.get("line")) is not int:
            raise BundleError(f"{spec['name']}: each selected function needs its manifest path and source line")
        key = (entry["path"], entry["line"])
        if key in seen:
            raise BundleError(f"{spec['name']}: {entry['path']} line {entry['line']} is named twice")
        seen.add(key)
        rows = [row for row in functions if row["path"] == entry["path"] and row["line"] == entry["line"]]
        if len(rows) != 1:
            raise BundleError(f"{spec['name']}: {entry['path']} line {entry['line']} names {len(rows)} prepared functions")
        row = rows[0]
        if not row.get("tests"):
            raise BundleError(f"{spec['name']}: {entry['path']} line {entry['line']} has no native tests")
        appearances = row.get("binaries", {}).get(spec["name"], {})
        if any(len(appearances.get(level, [])) != 1 for level in levels):
            raise BundleError(f"{spec['name']}: {entry['path']} line {entry['line']} does not have exactly one entry "
                              "at every optimization level of the binary")
        chosen.append(dict(path=row["path"], line=row["line"], crate=row["crate"], owner=row.get("owner"),
                           function=str(entry.get("function", row["name"])), coverage=list(entry.get("coverage", []))))
    return chosen


def prepare(datasets: Path, destination: Path, selection_file: Path) -> dict:
    datasets, destination = datasets.resolve(), destination.absolute()
    if destination.resolve().is_relative_to(datasets):
        raise BundleError("the training bundle must be outside the preparation tree")
    if destination.exists():
        raise BundleError(f"bundle destination already exists; nothing replaced: {destination}")
    selection = yaml.safe_load(selection_file.read_text())
    if not isinstance(selection, dict) or selection.get("schema") != "rlcrafter.experiment-selection.v1":
        raise BundleError("expected rlcrafter.experiment-selection.v1")
    if selection.get("variant_policy") != "same_partition" or selection.get("validation_feedback_during_training") is not False:
        raise BundleError("training requires one partition per source program and no validation feedback")
    levels = selection["optimization_levels"]
    if set(levels) != {"o0", "o1", "o2", "o3"} or len(levels) != 4:
        raise BundleError("selection must keep exactly O0-O3 together")
    if selection.get("presentation", "program") not in ("program", "cohort"):
        raise BundleError("selection presentation must be program (one per round) or cohort (all in one round)")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".training-bundle-", dir=destination.parent))
    try:
        from .toolchain import rustup_run
        compiler = subprocess.run(rustup_run("rustc", "--version"), capture_output=True, text=True, timeout=60)
        if compiler.returncode:
            raise BundleError("the image's Rust compiler is unavailable")
        version = compiler.stdout.strip()
        chosen_names = {}
        metadata = {}
        function_selection = {}
        for dataset, key, identity in (("humaneval", "problems", "id"), ("coreutils", "binaries", "name")):
            root = datasets / dataset
            manifest = read_json(root / "MANIFEST.json")
            if manifest.get("toolchain", {}).get("rustc") != version:
                raise BundleError(f"{dataset}: preparation rustc differs from this image's {version}")
            choices = selection["training"][dataset]
            names = [row[identity] for row in choices]
            expected = selection["expected_training_programs"][dataset]
            if len(names) != expected or len(set(names)) != expected:
                raise BundleError(f"{dataset}: expected {expected} distinct selected programs")
            inventory = {row[identity]: row for row in manifest[key]}
            if len(inventory) != len(manifest[key]) or not set(names) <= inventory.keys():
                raise BundleError(f"{dataset}: duplicate inventory identities or missing selection")
            selected = [inventory[name] for name in names]
            for spec, row in zip(choices, selected):
                match = "function" if dataset == "humaneval" else "crate"
                if row[match] != spec[match]:
                    raise BundleError(f"{dataset}/{row[identity]}: {match} differs from the selection")
                for level in levels:
                    build = row["levels"].get(level, {})
                    for kind in ("stripped", "unstripped"):
                        path = inside(root, build.get(kind))
                        copy_file(path, temporary / dataset / path.relative_to(root))
                    if build.get("oxidizer"):   # the readability ground truth of this build (DESIGN 18), when prepared
                        truth = inside(root, build["oxidizer"])
                        copy_tree(truth, temporary / dataset / truth.relative_to(root))
                if dataset == "humaneval":
                    for kind in ("program", "test_program"):
                        path = inside(root, row[kind])
                        copy_file(path, temporary / dataset / path.relative_to(root))
            clean = {"dataset": dataset, "split": "train", "toolchain": manifest["toolchain"],
                     "levels": levels, key: selected}
            if dataset == "coreutils":
                functions = []
                for row in manifest.get("functions", []):
                    appearances = {k: v for k, v in row.get("binaries", {}).items() if k in names}
                    if appearances:
                        functions.append({**row, "binaries": appearances})
                clean["functions"] = functions
                clean["source"] = "source"
                for key in ("handcrafted", "repreparations"):   # the provenance of our cases (DESIGN 20.36)
                    if key in manifest:
                        clean[key] = manifest[key]
                # A selection may name a utility's representative functions (DESIGN 20.36);
                # the adapter then presents exactly those and nothing else of the binary.
                named = {spec["name"]: selected_functions(spec, functions, levels)
                         for spec in choices if "functions" in spec}
                if named:
                    clean["selected_functions"] = named
                    function_selection[dataset] = {name: [dict(path=r["path"], line=r["line"]) for r in rows]
                                                   for name, rows in named.items()}
                # A selection may train on no utility (experiments/humaneval-16.yaml); then
                # no Cargo source context is copied at all, not even an empty workspace.
                clean["context_packages"] = (cargo_context(root / "source", temporary / dataset / "source",
                                                           {row["crate"] for row in selected}) if selected else [])
            from .artifacts import without_checksums
            write_json(temporary / dataset / "MANIFEST.json", without_checksums(clean))
            chosen_names[dataset] = names
            metadata[dataset] = {"programs": len(names), "stripped_variants": len(names) * len(levels)}
        copy_file(selection_file, temporary / "selection.yaml")
        snapshot_app(temporary / "app")
        from .library.std_index import build_index
        build_index(output=temporary / "reference/std.json")
        files = inventory_files(temporary)
        receipt = {"schema": SCHEMA, "input_unit": "function", "selection": chosen_names, "counts": metadata, "rustc": version,
                   "files": files, "scope": "selected inputs and declared dependencies; no validation data"}
        if function_selection:
            receipt["selected_functions"] = function_selection
        write_json(temporary / "BUNDLE.json", receipt)
        temporary.rename(destination)
        return receipt
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def inventory_files(root: Path, *, expected: dict | None = None) -> dict[str, None]:
    files = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat()
        if path.is_symlink() or not (stat.S_ISREG(mode.st_mode) or stat.S_ISDIR(mode.st_mode)):
            raise BundleError(f"bundle contains a link or special file: {path}")
        if path.is_file():
            if mode.st_nlink != 1:
                raise BundleError(f"bundle contains a shared hard link: {path}")
            name = path.relative_to(root).as_posix()
            if name != "BUNDLE.json":
                if expected is not None and name not in expected:
                    raise BundleError(f"unexpected file in the training bundle: {name}")
                files[name] = None
    return files


def verify(root: Path, *, for_execution: bool = False) -> dict:
    receipt = read_json(root / "BUNDLE.json")
    if receipt.get("schema") != SCHEMA or not isinstance(receipt.get("files"), dict):
        raise BundleError("expected a training bundle with a frozen file inventory")
    if for_execution and receipt.get("input_unit") != "function":
        raise BundleError("only function-input bundles can boot; reprepare the legacy combined bundle")
    if set(inventory_files(root, expected=receipt["files"])) != set(receipt["files"]):
        raise BundleError("training bundle file membership differs from its inventory")
    return receipt


def validate_training_restriction(old_bundle: Path, new_bundle: Path, old: dict, new: dict) -> None:
    """An explicit operator restriction can remove programs, never change retained inputs."""
    if old['rustc'] != new['rustc'] or set(old['selection']) != set(new['selection']):
        raise BundleError('training restriction must retain the compiler and dataset identities')
    if old['selection'] == new['selection'] or not any(new['selection'].values()):
        raise BundleError('training restriction must remove at least one program and retain at least one')
    metadata = {'selection.yaml'}
    for dataset, key, identity in (("humaneval", "problems", "id"), ("coreutils", "binaries", "name")):
        names = new['selection'][dataset]
        if len(names) != len(set(names)) or not set(names) <= set(old['selection'][dataset]):
            raise BundleError('training restriction cannot add programs')
        relative = dataset + '/MANIFEST.json'
        metadata.add(relative)
        before, after = read_json(old_bundle / relative), read_json(new_bundle / relative)
        selected = [r for r in before[key] if r[identity] in names]
        if (after[key] != selected or after.get('toolchain') != before.get('toolchain')
                or after.get('levels') != before.get('levels')):
            raise BundleError('training restriction changed a retained program or optimization build')
        if dataset == 'coreutils':
            expected = [{**r, 'binaries': {k:v for k,v in r['binaries'].items() if k in names}}
                        for r in before.get('functions', []) if set(r['binaries']) & set(names)]
            if after.get('functions') != expected:
                raise BundleError('training restriction changed a retained target association')
    for name, value in new['files'].items():
        if not name.startswith('app/') and name not in metadata and (
                name not in old['files'] or (old_bundle / name).read_bytes() != (new_bundle / name).read_bytes()):
            raise BundleError('training restriction changed or added input bytes: ' + name)
    for dataset, names in new['selection'].items():
        if names == old['selection'][dataset]:
            before = {k:v for k,v in old['files'].items() if k.startswith(dataset + '/')}
            after = {k:v for k,v in new['files'].items() if k.startswith(dataset + '/')}
            if set(before) != set(after):
                raise BundleError('unchanged dataset must retain every file: ' + dataset)


def validate_cohort_change(new: dict, prepared: Path) -> dict:
    """An operator-authorized cohort change (DESIGN 20.23): a screened set bound to the new bundle.

    The prepared set must have been adapted for this bundle's selection and
    compiler, screened for target-test sensitivity, and name only training
    inputs whose bytes the new bundle freezes. Nothing here admits validation data.
    """
    prepared = Path(prepared)
    for name in ('train.json', 'PREPARED.json', 'ADAPTER.json', 'TARGET_TESTS.json'):
        if not (prepared / name).is_file() or (prepared / name).is_symlink():
            raise BundleError(f'cohort change needs a prepared set with a regular {name}')
    if read_json(prepared / 'PREPARED.json').get('rustc') != new['rustc']:
        raise BundleError('the prepared cohort was adapted for another compiler')
    train = read_json(prepared / 'train.json')
    applied = read_json(prepared / 'TARGET_TESTS.json').get('applied') or {}
    if not applied or applied.get('presented') != len(train['objects']):
        raise BundleError('a learning cohort must be screened first: python -m rlcrafter.prepare.target_tests PREPARED --apply')
    if train.get('tests', {}).get('directory') != '/state/prepared/records':
        raise BundleError('the prepared cohort must be adapted at /state/prepared, where the campaign mounts it')
    adapter = read_json(prepared / 'ADAPTER.json')
    if adapter.get('program_selection') != new['selection']:
        raise BundleError('the prepared cohort selection differs from the new bundle selection')
    for row in train['objects']:
        module = PurePosixPath(row['module'])
        if module.parts[:2] != ('/', 'training'):
            raise BundleError(f'prepared target {row["name"]}_{row["level"]} is outside the training bundle')
        if module.relative_to('/training').as_posix() not in new['files']:
            raise BundleError(f'prepared target {row["name"]}_{row["level"]} is not a frozen input of the new bundle')
    if adapter.get('schedule_unit') not in ('program', 'cohort') or not adapter.get('binary_schedule'):
        raise BundleError('the prepared cohort has no complete presentation schedule')
    return dict(labels=len(train['objects']),
                functions=len({r['name'] for r in train['objects']}),
                binaries=len({r['module'] for r in train['objects']}),
                schedule_unit=adapter['schedule_unit'], binary_schedule=adapter['binary_schedule'],
                screen={k: v for k, v in applied.items() if k != 'excluded_labels'})


def apply_cohort_change(successor: Path, prepared: Path, cohort: dict, reason: str, bundle_hash: str = '') -> dict:
    """Replace the successor's prepared cohort and re-point its presentation controls.

    Rules, tracks, notes, conversations and checkpoints are untouched. The old
    cohort stays in the campaign archive snapshot taken before this migration.
    """
    previous = successor / 'prepared'
    before = dict(labels=len(read_json(previous / 'train.json')['objects'])) if (previous / 'train.json').is_file() else {}
    if previous.is_symlink():
        raise BundleError('the prepared cohort of a campaign state cannot be a link')
    if previous.exists():
        shutil.rmtree(previous)
    copy_tree(Path(prepared), previous)
    for path in Path(prepared).rglob('*'):
        if path.is_file() and path.read_bytes() != (previous / path.relative_to(prepared)).read_bytes():
            raise BundleError(f'cohort copy verification failed: {path.relative_to(prepared)}')
    receipt = read_json(previous / 'PREPARED.json')
    from .artifacts import without_checksums
    write_json(previous / 'PREPARED.json', without_checksums(receipt))
    rounds = [int(read_json(p)['round']) for p in successor.glob('*/ROUND.json')]
    start_round = max(rounds, default=0) + 1
    controls = []
    for run in sorted(successor.glob('*/RUN.json')):
        control = read_json(run)
        if 'binary_schedule' in control:
            control.update(binary_schedule=cohort['binary_schedule'], schedule_unit=cohort['schedule_unit'],
                           schedule_start_round=start_round, schedule_change_reason=reason, repeat_schedule=True)
            write_json(run, control)
            controls.append(run.relative_to(successor).as_posix())
    pools = []
    for receipt in sorted(successor.glob('*/PREPARED.json')):
        document = read_json(receipt)
        if 'train' in document or 'train_sha256' in document:
            write_json(receipt, without_checksums({**document,
                                 'functions': cohort['functions'], 'binaries': cohort['binaries']}))
            pools.append(receipt.relative_to(successor).as_posix())
    change = dict(schema='rlcrafter.cohort-change.v1', reason=reason, previous=before,
                  labels=cohort['labels'],
                  schedule_unit=cohort['schedule_unit'], schedule_start_round=start_round,
                  screen=cohort['screen'], run_controls=controls, pool_receipts=pools,
                  preserved='rules, tracks, notes, conversations, checkpoints and unknown paths')
    write_json(successor / 'COHORT_CHANGE.json', change)
    return change


def restrict_prepared(prepared: Path, bundle: Path, bundle_hash: str) -> dict:
    """Filter only derived operator metadata; preserve retained oracle records exactly."""
    from collections import Counter
    from .reader.training import program_schedule
    modules = {}
    expected_targets = Counter()
    for dataset, key, identity in (("humaneval", "problems", "id"), ("coreutils", "binaries", "name")):
        manifest = read_json(bundle / dataset / 'MANIFEST.json')
        for program in manifest[key]:
            for level, build in program['levels'].items():
                path = '/training/' + dataset + '/' + build['stripped']
                modules[path] = (dataset + '/' + program[identity], level)
                if dataset == 'humaneval':
                    expected_targets[(path, level, build['entry'])] += 1
                else:
                    for function in manifest.get('functions', []):
                        for entry in function['binaries'].get(program[identity], {}).get(level, []):
                            expected_targets[(path, level, entry['address'])] += 1
    train = read_json(prepared / 'train.json')
    old_rows = train['objects']
    kept = []
    for row in old_rows:
        if row['module'] not in modules:
            continue
        program, level = modules[row['module']]
        if row['level'] != level:
            raise BundleError('retained target differs from its frozen program build')
        kept.append({**row, 'program': program})
    if not kept or {r['module'] for r in kept} != set(modules):
        raise BundleError('training restriction must retain every prepared optimization ELF')
    if Counter((r['module'],r['level'],r['entry']) for r in kept) != expected_targets:
        raise BundleError('restricted records must cover every manifest target association exactly')
    names = {r['name'] for r in kept}
    labels = {r['name'] + '_' + r['level'] for r in kept}
    for directory in ('records', 'records-before-binding-audit'):
        for record in (prepared / directory).glob('*.json'):
            if record.stem not in names:
                record.unlink()  # Only the new migration copy; original state is retained.
    train['objects'] = kept
    write_json(prepared / 'train.json', train)
    schedule = program_schedule(prepared / 'train.json')
    adapter = read_json(prepared / 'ADAPTER.json')
    selection = read_json(bundle / 'BUNDLE.json')['selection']
    utility_entries = sum(r['program'].startswith('coreutils/') for r in kept)
    adapter.update(program_selection=selection, binary_schedule=schedule, schedule_unit='program',
                   program_rounds=len(schedule), binary_rounds=len(modules), target_records=len(names),
                   target_variants=len(kept), utility_entries=utility_entries,
                   expected_utility_entries=sum(n for (module,_,_),n in expected_targets.items()
                                                if module.startswith('/training/coreutils/')))
    adapter['admissions'] = [a for a in adapter['admissions'] if a.get('utility') in selection['coreutils']]
    audit = read_json(prepared / 'SOURCE_BINDINGS.json')
    audit['entries'] = [r for r in audit['entries'] if r['label'] in labels]
    entries = audit['entries']
    audit.update(counts=dict(Counter(r['status'] for r in entries)),
                 duplicate_associations=len(entries)-len({(r.get('input_elf', r['label']),r['entry'],r['symbol']) for r in entries}),
                 verified_source_definitions=len({(r['file'],r['line']) for r in entries}),
                 missing_target_test_mapping=sum(r['target_test_mapping']=='unavailable' for r in entries))
    from .artifacts import without_checksums
    write_json(prepared / 'SOURCE_BINDINGS.json', without_checksums(audit))
    adapter['source_bindings'] = {k:v for k,v in audit.items() if k != 'entries'}
    write_json(prepared / 'ADAPTER.json', adapter)
    previous = read_json(prepared / 'PREPARED.json')
    write_json(prepared / 'PREPARED.json', without_checksums(previous))
    return dict(retained_targets=len(kept), removed_targets=len(old_rows)-len(kept),
                retained_records=len(names), program_rounds=len(schedule), retained_oracle_records_unchanged=True)


# Only framework-owned, rebuildable namespaces are omitted. In particular,
# toolchain workspaces, oracle results, private edits and unknown paths survive.
# Do not use basename globs such as **/cache: agents may use those names.
# Files a migration may rewrite are always private copies in a successor,
# never hard links shared with the original state.
_PRIVATE_DIRECTORIES = ('prepared/', 'checkpoint-history/', 'codex-runtime/')
_PRIVATE_NAMES = {'RUN.json', 'PREPARED.json', 'COHORT_CHANGE.json', 'BINDING.json', 'MIGRATION.json',
                  'CHECKPOINT.json'}


def private_file(key: str) -> bool:
    return '/' not in key or key.startswith(_PRIVATE_DIRECTORIES) or key.rsplit('/', 1)[-1] in _PRIVATE_NAMES


def copy_durable_state(source: Path, destination: Path, *, input_references: dict | None = None,
                       _defer_sync: bool = False, link: dict | None = None) -> dict:
    """Copy a quiescent checkpoint, never descending into disposable scratch.

    Hash every retained regular file, copy symlinks literally, reject special
    files and concurrent mutations. The caller publishes the temporary tree
    only after bundle/binding checks and explicit operator updates succeed.

    ``link`` maps paths to the SHA-256 a verified archive checkpoint recorded
    for them: such files are hard-linked into the successor instead of being
    read and copied (DESIGN 20.27), except files a migration may rewrite.
    Linking changes only the original's ctime; everything else is still
    checked before and after.
    """
    if source.is_symlink() or not source.is_dir():
        raise BundleError(f'expected a stopped state directory: {source}')
    if destination.is_symlink() or any(destination.iterdir()):
        raise BundleError('checkpoint destination must be an empty directory')
    entries, omitted = {}, []
    total_bytes = total_files = 0
    reference_bytes = reference_files = 0
    input_references = input_references or {}

    def identity(value):
        return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
                value.st_mtime_ns, value.st_ctime_ns)

    linked_files = linked_bytes = 0
    link = link or {}

    def visit(path: Path):
        nonlocal total_bytes, total_files, reference_bytes, reference_files, linked_files, linked_bytes
        key = path.relative_to(source).as_posix()
        before = path.lstat()
        reason = scratch_reason(key)
        if reason and stat.S_ISDIR(before.st_mode):
            omitted.append(dict(path=key, reason=reason))
            return  # Even enumerating hundreds of thousands of scratch files is unnecessary.
        target = destination / key
        mode = stat.S_IMODE(before.st_mode)
        reference = input_references.get(key)
        if (reference is not None and stat.S_ISREG(before.st_mode)
                and digest(path) == reference['sha256']):
            target.symlink_to(reference['target'])
            entries[key] = dict(kind='input_reference', size=before.st_size,
                                sha256=reference['sha256'], target=reference['target'])
            reference_files += 1
            reference_bytes += before.st_size
        elif stat.S_ISDIR(before.st_mode):
            target.mkdir()
            for child in sorted(path.iterdir()):
                visit(child)
            target.chmod(mode)
            entries[key] = dict(kind='directory', mode=mode)
        elif stat.S_ISLNK(before.st_mode):
            value = os.readlink(path)
            target.symlink_to(value)
            entries[key] = dict(kind='symlink', target=value)
        elif stat.S_ISREG(before.st_mode) and key in link and not private_file(key):
            os.link(path, target, follow_symlinks=False)
            after = path.lstat()
            if identity(after)[:5] != identity(before)[:5] or target.lstat().st_ino != before.st_ino:
                raise BundleError(f'checkpoint changed while linking: {path}')
            entries[key] = dict(kind='file', mode=mode, size=before.st_size, sha256=link[key], linked=True)
            total_bytes += before.st_size
            total_files += 1
            linked_files += 1
            linked_bytes += before.st_size
            return
        elif stat.S_ISREG(before.st_mode):
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as reader:
                if identity(os.fstat(reader.fileno())) != identity(before):
                    raise BundleError(f'checkpoint changed before copying: {path}')
                hasher = hashlib.sha256()
                with target.open('xb') as writer:
                    while chunk := reader.read(1024 * 1024):
                        hasher.update(chunk)
                        writer.write(chunk)
                    writer.flush()
                    if not _defer_sync:
                        os.fsync(writer.fileno())
                if identity(os.fstat(reader.fileno())) != identity(before):
                    raise BundleError(f'checkpoint changed while copying: {path}')
            target.chmod(mode)
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            checksum = hasher.hexdigest()
            if target.stat().st_size != before.st_size or digest(target) != checksum:
                raise BundleError(f'checkpoint copy verification failed: {key}')
            entries[key] = dict(kind='file', mode=mode, size=before.st_size, sha256=checksum)
            total_bytes += before.st_size
            total_files += 1
        else:
            raise BundleError(f'unsupported checkpoint file type: {path}')
        if identity(path.lstat()) != identity(before):
            raise BundleError(f'checkpoint changed while copying: {path}')

    before = source.stat()
    for path in sorted(source.iterdir()):
        visit(path)
    if identity(source.stat()) != identity(before):
        raise BundleError('checkpoint membership changed while copying')
    return dict(schema='rlcrafter.durable-checkpoint.v2', source_state=str(source),
                entries=entries, omitted=omitted, retained_files=total_files, retained_bytes=total_bytes,
                input_reference_files=reference_files, input_reference_bytes=reference_bytes,
                linked_files=linked_files, linked_bytes=linked_bytes,
                policy={**STATE_SCRATCH, 'oracle/[TRACK/][context-probes/]cargo-build-cache[-N]':
                        'rebuildable Cargo oracle dependency/artifact cache'},
                unknown_paths='preserved', symlinks='literal, never followed',
                original_state_modified=False)


def migrate_state(old_bundle: Path, new_bundle: Path, state: Path, destination: Path, reason: str,
                  *, restrict_training: bool = False, change_cohort: Path | None = None,
                  _managed: bool = False, link: dict | None = None) -> dict:
    """Operator-only recovery after a framework fix; preserve the exact cohort.

    Both bundles are verified, every non-framework byte must be unchanged,
    and the old container must have stopped. The original state is retained.
    This does not admit a different dataset, image, or old unbound run.
    """
    if not _managed and ((state.parent / 'storage/POLICY.json').exists()
                         or (state.parent / 'ACTIVE.json').exists()):
        raise BundleError('managed campaign: use python -m rlcrafter.state_storage upgrade; no state-vN copies')
    old, new = verify(old_bundle), verify(new_bundle)
    old_hash, new_hash = digest(old_bundle / 'BUNDLE.json'), digest(new_bundle / 'BUNDLE.json')
    inputs = lambda receipt: {k:v for k,v in receipt['files'].items() if not k.startswith('app/')}
    cohort = None
    if restrict_training and change_cohort is not None:
        raise BundleError('a cohort change and a training restriction are separate operations')
    if change_cohort is not None:
        # Chang, 2026-10-16: the same learners and rule base continue on a new cohort.
        if old['rustc'] != new['rustc']:
            raise BundleError('a cohort change keeps the compiler')
        cohort = validate_cohort_change(new, change_cohort)
    elif restrict_training:
        validate_training_restriction(old_bundle, new_bundle, old, new)
    elif (set(inputs(old)) != set(inputs(new)) or old['selection'] != new['selection']
          or old['rustc'] != new['rustc'] or any((old_bundle / name).read_bytes() != (new_bundle / name).read_bytes()
                                               for name in inputs(old))):
        raise BundleError('state migration requires byte-identical training inputs and the same compiler')
    binding = read_json(state / 'BINDING.json')
    if binding.get('selection', old['selection']) != old['selection']:
        raise BundleError('old state is not bound to the supplied old bundle')
    container = read_json(state / 'CONTAINER.json')
    stopped = subprocess.run(['docker', 'inspect', container['name'], '--format', '{{.State.Running}}'],
                             capture_output=True, text=True, timeout=30)
    if (stopped.returncode == 0 and stopped.stdout.strip() != 'false') or (
            stopped.returncode and 'No such object' not in stopped.stderr and 'No such container' not in stopped.stderr):
        raise BundleError('cannot prove that the previous training container has stopped')
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(state.resolve()):
        raise BundleError('migration needs a new destination outside the original state')
    if not reason.strip():
        raise BundleError('state migration needs an explicit repair reason')
    receipt = dict(schema='rlcrafter.training-state-migration.v2', old_bundle=str(old_bundle),
                   new_bundle=str(new_bundle), image=binding['image'], source_state=str(state),
                   reason=reason, input_files=len(inputs(new)),
                   inputs_byte_identical=not restrict_training and cohort is None,
                   retained_input_bytes_unchanged=cohort is None, training_restriction=restrict_training,
                   cohort_change=cohort is not None)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.state-migration-', dir=destination.parent))
    try:
        from .sandbox.inputs import migration_references
        references = migration_references(state, old['files'], new['files'], old_root=old_bundle, new_root=new_bundle)
        if link and not _managed:
            raise BundleError('only a managed storage transaction may hard-link a successor')
        manifest = copy_durable_state(state, temporary, input_references=references, _defer_sync=_managed,
                                      link=link)
        # Keep prior operator receipts in the successor as well as the original
        # state. A roster-only restart can reuse a bundle, so its hash alone
        # cannot identify all prior metadata generations.
        metadata = {}
        for name in ('BINDING.json', 'MIGRATION.json', 'CHECKPOINT.json'):
            previous = temporary / name
            if previous.is_symlink():
                raise BundleError(f'operator metadata cannot be a symlink: {name}')
            if previous.is_file():
                metadata[name] = digest(previous)
        generation = hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()
        history_root = f'checkpoint-history/{old_hash}/{generation}'
        for name, checksum in metadata.items():
            history = inside(temporary, f'{history_root}/{name}')
            history.parent.mkdir(parents=True, exist_ok=True)
            if history.exists() and digest(history) != checksum:
                raise BundleError(f'conflicting checkpoint history: {history}')
            shutil.copyfile(temporary / name, history)
        receipt['checkpoint_history'] = history_root
        if restrict_training:
            receipt['restriction'] = restrict_prepared(temporary / 'prepared', new_bundle, new_hash)
        if cohort is not None:
            receipt['cohort'] = apply_cohort_change(temporary, Path(change_cohort), cohort, reason, new_hash)
        from .artifacts import without_checksums
        write_json(temporary / 'BINDING.json', without_checksums({**binding, 'selection': new['selection']}))
        manifest['operator_updates'] = ['BINDING.json', 'MIGRATION.json', 'CHECKPOINT.json',
                                        'checkpoint-history/']
        if restrict_training:
            manifest['operator_updates'].append('prepared/')
        if cohort is not None:
            manifest['operator_updates'] += ['prepared/', 'COHORT_CHANGE.json', *receipt['cohort']['run_controls'],
                                             *receipt['cohort']['pool_receipts']]
        write_json(temporary / 'CHECKPOINT.json', manifest)
        receipt['checkpoint'] = dict(path='CHECKPOINT.json', sha256=digest(temporary / 'CHECKPOINT.json'),
                                    retained_files=manifest['retained_files'], retained_bytes=manifest['retained_bytes'],
                                    input_reference_files=manifest['input_reference_files'],
                                    input_reference_bytes=manifest['input_reference_bytes'],
                                    omitted=manifest['omitted'])
        write_json(temporary / 'MIGRATION.json', receipt)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return receipt


HOST_SUFFIXES = ('.py', '.sh', '.md', '.mjs', '.txt')


def compare_deployment(campaign: Path) -> dict:
    """The read-only in-place deployment comparison (DESIGN 20.30, 20.133).

    A. The active bundle verifies against its frozen inventory, every file
       ``app_sources`` would copy from this checkout is byte-identical under
       ``bundle/app``, and the reader boundary binary is present.
    B. The state binding, the container marker and a still-bound FlowLog cache
       store name the bundle's current selection and campaign (the store's
       recorded image is history while caching is disabled).
    C. The host transport copies equal ``codex-sdk`` (one level, source files
       only); no retired front end (transports, openai_api) is deployed.
    A difference is listed by path; nothing is written.  Formerly
    ``tests/campaign/test_inplace_framework.py``.
    """
    from .training_cache import BINDING as cache_marker, binding as cache_binding

    active = read_json(campaign / 'ACTIVE.json')
    if not active.get('bundle') or not active.get('state'):
        raise BundleError(f"{campaign / 'ACTIVE.json'} names no bundle and state: no rulebase is active, nothing to compare")
    bundle, state = Path(active['bundle']), Path(active['state'])
    control = read_json(campaign / 'HOSTED_CONTROL.json')
    host = Path(control['host_transport'])
    authorization = read_json(campaign / 'AUTHORIZATION.json')
    cache_binding_of = authorization.get('flowlog_cache') or {}
    cache = Path(cache_binding_of['host_directory']) if cache_binding_of.get('host_directory') else None
    differences: list[str] = []

    # A. the bundle's framework files
    receipt = verify(bundle)
    sources = app_sources()
    for relative_path, path in sources.items():
        target = bundle / 'app' / relative_path
        if not target.is_file():
            differences.append(f'app/{relative_path}: absent from the bundle')
        elif digest(target) != digest(path):
            differences.append(f'app/{relative_path}: differs from the checkout')
    listed = {name[len('app/'):] for name in receipt['files'] if name.startswith('app/')}
    extra = sorted(listed - set(sources) - {'toolchain/fs-isolate'})
    differences.extend(f'app/{name}: in the bundle, not in the checkout' for name in extra)
    if not (bundle / 'app/toolchain/fs-isolate').is_file():
        differences.append('app/toolchain/fs-isolate: the reader boundary binary is absent')

    # B. the bindings
    binding = read_json(state / 'BINDING.json')
    for name in ('BINDING.json', 'CONTAINER.json'):
        path = state / name
        if not path.is_file():
            differences.append(f'state/{name}: absent')
        elif read_json(path).get('selection') != receipt['selection']:
            differences.append(f'state/{name}: names another training selection')
    cache_enabled = bool(cache_binding_of.get('enabled'))
    if cache_enabled and cache is None:
        differences.append('AUTHORIZATION.json: the FlowLog cache is enabled but no store is bound')
    elif cache is not None:
        expected = cache_binding(receipt, binding['image'], str(state))
        if not (cache / cache_marker).is_file():
            differences.append(f'{cache / cache_marker}: absent')
        elif cache_enabled and read_json(cache / cache_marker) != expected:
            differences.append(f'{cache / cache_marker}: differs from the binding this bundle gives')
        elif not cache_enabled and any(read_json(cache / cache_marker).get(key) != expected[key]
                                       for key in ('schema', 'selection', 'state')):
            # The store is inactive (DESIGN 20.74): its inputs and campaign must still be this bundle's,
            # but the image it was bound to is history (an image rebind does not touch it, DESIGN 20.109).
            differences.append(f'{cache / cache_marker}: names other training inputs or another campaign')

    # C. the host transport copy
    source = ROOT / 'codex-sdk'
    for path in sorted(source.iterdir()):
        if not path.is_symlink() and path.is_file() and path.suffix in HOST_SUFFIXES:
            target = host / path.name
            if not target.is_file():
                differences.append(f'{target}: absent')
            elif digest(target) != digest(path):
                differences.append(f'{target}: differs from {path.relative_to(ROOT)}')
    for target in sorted(host.iterdir()):
        if target.is_file() and target.suffix in HOST_SUFFIXES and not (source / target.name).exists():
            differences.append(f'{target}: retired or unknown host transport file')
    # The transports package (the import shim and the retired API front end) left the application
    # on 2026-11-01; the bundle must carry nothing of it.
    if (bundle / 'app/transports').exists():
        differences.append('app/transports: retired transports package is still deployed')
    api = host.parent / 'openai_api'
    if api.exists():
        for path in api.iterdir():
            if path.is_file() and path.suffix in HOST_SUFFIXES:
                differences.append(f'{path}: retired API front end is still deployed')
    return dict(campaign=str(campaign), bundle=str(bundle), state=str(state), host_transport=str(host),
                framework_files=len(sources), differences=differences)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datasets", type=Path)
    parser.add_argument("--selection", type=Path, default=ROOT / "experiments/representative-16-4.yaml")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument('--compare', type=Path, metavar='CAMPAIGN',
                        help='the read-only in-place deployment comparison; lists differences, writes nothing')
    parser.add_argument('--migrate-state', type=Path)
    parser.add_argument('--old-bundle', type=Path)
    parser.add_argument('--new-bundle', type=Path)
    parser.add_argument('--reason')
    parser.add_argument('--restrict-training', action='store_true',
                        help='explicit operator-authorized removal of training programs; retained inputs stay identical')
    parser.add_argument('--change-cohort', type=Path, metavar='PREPARED',
                        help='explicit operator-authorized cohort change: a screened prepared set for the new bundle')
    args = parser.parse_args()
    try:
        if args.migrate_state:
            if not all((args.old_bundle, args.new_bundle, args.out, args.reason)):
                parser.error('migration requires --old-bundle, --new-bundle, --out and --reason')
            result = migrate_state(args.old_bundle, args.new_bundle, args.migrate_state, args.out, args.reason,
                                   restrict_training=args.restrict_training, change_cohort=args.change_cohort)
            print(json.dumps(result))
            return 0
        elif args.compare:
            result = compare_deployment(args.compare.resolve())
            print(json.dumps(dict(ok=not result['differences'], **result), indent=2))
            if result['differences']:
                print(f"deployment comparison FAIL: {len(result['differences'])} difference(s)")
                return 1
            print(f"deployment comparison PASS: {result['framework_files']} framework files, bindings and host copy match")
            return 0
        elif args.verify:
            result = verify(args.verify)
        elif args.datasets and args.out:
            result = prepare(args.datasets, args.out, args.selection)
        else:
            parser.error("give --datasets and --out, --verify, or --compare")
        print(json.dumps({"schema": result["schema"], "counts": result["counts"], "files": len(result["files"])}))
        return 0
    except (BundleError, OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"training bundle refused: {error}", file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
