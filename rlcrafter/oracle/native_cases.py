"""Supplemental behavioral assertions, run on the original and the candidate.

These belong to the oracle, not the learned decompiler or frozen input corpus.
Change ``rust.TEST_CONTRACT`` when changing their meaning so earlier measurements
cannot stand in for these checks. Case bodies assert observable behavior only.
Each case reaches the target through its bound name before branching on any result.

Each module of ``native_suites`` holds one function's cases. ``PACKAGE``, ``FILE``
and ``START`` name the function's immutable source span. ``PRELUDE`` holds the uses
and helpers that its cases share, and ``CASES`` maps each case name to its test body.
"""
from functools import cache
import importlib
from pathlib import Path, PurePosixPath
import pkgutil

from . import native_suites

_MODULE = '__rlcrafter_native_checks_v3'


@cache
def _suites():
    suites = {}
    for info in pkgutil.iter_modules(native_suites.__path__):
        suite = importlib.import_module(f'{native_suites.__name__}.{info.name}')
        key = (suite.PACKAGE, suite.FILE, suite.START)
        if key in suites:
            raise ValueError(f'two native suites name {key}')
        suites[key] = suite
    return suites


def _suite(reference):
    context = reference.context
    return _suites().get((context['package'], context['file'], context['start']))


def _module_path(file):
    """The test-name prefix of a uutils source file; src/uu/<util>/src/<util>.rs is the crate root."""
    parts = PurePosixPath(file).parts
    if len(parts) < 5 or parts[:2] != ('src', 'uu') or parts[3] != 'src' or not file.endswith('.rs'):
        raise ValueError(f'native suite file is not a uutils crate source: {file}')
    segments = list(PurePosixPath(*parts[4:]).with_suffix('').parts)
    if segments == [parts[2]]:
        return ''
    if segments[-1] == 'mod':
        segments.pop()
    return '::'.join(segments) + '::'


def case_names(reference):
    suite = _suite(reference)
    if suite is None:
        return ()
    prefix = _module_path(reference.context['file']) + _MODULE + '::'
    return tuple(prefix + name for name in suite.CASES)


def append_to_workspace(workspace, reference):
    suite = _suite(reference)
    if suite is None:
        return
    source = f'\n#[cfg(test)]\nmod {_MODULE} {{\n{suite.PRELUDE}'
    source += ''.join(f'#[test]\nfn {name}() {{\n{body}\n}}\n' for name, body in suite.CASES.items())
    source += '}\n'
    with (Path(workspace) / reference.context['file']).open('a') as output:
        output.write(source)
