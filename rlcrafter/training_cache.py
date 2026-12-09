"""An optional, campaign-bound FlowLog store outside authoritative learner state.

Only the trusted launcher initializes a store. A nonempty unbound directory or
a store from another training input set, image or campaign is refused. Framework
changes do not clear the cache: FlowLog keys its units by rules and input rows.
"""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path

from .training_bundle import BundleError, read_json, write_json

SCHEMA = "rlcrafter.training-flowlog-cache.v1"
MOUNT = Path("/flowlog-cache")
BINDING = "BINDING.json"


def binding(bundle: dict, image: str, state: str) -> dict:
    return dict(schema=SCHEMA, image=image, state=state,
                selection=bundle['selection'])


def descriptor(expected: dict) -> dict:
    return dict(mount=str(MOUNT), directory=str(MOUNT / "strata"), binding=expected)


def validate(root: Path, expected: dict) -> None:
    path = root / BINDING
    if root.is_symlink() or not root.is_dir() or path.is_symlink() or not path.is_file():
        raise BundleError("FlowLog cache has no regular campaign binding")
    if read_json(path) != expected:
        raise BundleError("FlowLog cache belongs to different training inputs, image or campaign")
    if (root / "strata").is_symlink() or not (root / "strata").is_dir():
        raise BundleError("FlowLog stratum cache must be a real directory inside its bound store")


def prepare(root: Path, expected: dict) -> dict:
    if root.is_symlink() or not root.is_dir():
        raise BundleError("FlowLog cache root must be a real directory")
    lock = root / ".binding.lock"
    if lock.is_symlink():
        raise BundleError("FlowLog cache binding lock cannot be a symlink")
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        path = root / BINDING
        if path.exists() or path.is_symlink():
            validate(root, expected)
        else:
            if any(p.name != lock.name for p in root.iterdir()):
                raise BundleError("unbound FlowLog cache is not empty; existing data cannot enter training")
            (root / "strata").mkdir()
            write_json(path, expected)
    return descriptor(expected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--container", required=True)
    args = parser.parse_args()
    try:
        # train.sh has already verified the immutable bundle before this call.
        bundle = read_json(args.bundle / "BUNDLE.json")
        cache = prepare(args.cache, binding(bundle, args.image, args.state))
        print(json.dumps(dict(schema="rlcrafter.training-runtime.v1",
                              image=args.image, container=args.container, flowlog_cache=cache)))
        return 0
    except (OSError, ValueError, KeyError, BundleError) as error:
        parser.exit(2, f"training FlowLog cache refused: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
