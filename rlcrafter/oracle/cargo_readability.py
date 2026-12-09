"""Prepare immutable reference metrics for an admitted Cargo source/binary.

Only reference preparation is reused. Candidates are still independently
graded by the unchanged Oxidizer harness; no FlowLog or evaluation cache.
"""
from functools import lru_cache
import fcntl
import hashlib
import json
from pathlib import Path

from .oxidizer_eval import _run_driver, OxidizerEvalError, receipt


@lru_cache(maxsize=32)
def _identity(root, original, stripped):
    root, original = Path(root), Path(original)
    # The crate source is the frozen bundle's, read-only: its path names it; its
    # thousands of files are not hashed for every reference (Chang, 2026-10-31).
    return dict(source_root=str(root), original_sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
                stripped_sha256=hashlib.sha256(Path(stripped).read_bytes()).hexdigest(),
                harness=receipt(), schema='rlcrafter.cargo-oxidizer-reference.v1')


def prepare(record, level, root):
    build = record.build(level)
    context = record.cargo
    if context is None or not build.original:
        raise OxidizerEvalError('Cargo source context and the exact unstripped twin are required')
    source = Path(context['root'])
    identity = _identity(str(source),build.original,build.elf)
    key = hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
    directory = Path(root)/key
    directory.mkdir(parents=True,exist_ok=True)
    with (directory/'prepare.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        receipt_path=directory/'REFERENCE.json'
        if not receipt_path.exists():
            output = _run_driver(['ground-truth',str(source),'2021',build.original,str(directory),'auto'])
            identity = {**identity, 'output':output, 'index':json.loads((directory/'index.json').read_text())}
            receipt_path.write_text(json.dumps(identity,indent=2)+'\n')
    return directory
