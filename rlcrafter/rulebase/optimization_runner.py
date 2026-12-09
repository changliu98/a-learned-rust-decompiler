"""Isolated Python side of the optimization snapshot protocol; no repo imports."""
import contextlib
import io
import json
import resource
import sys
from types import MappingProxyType


def main():
    job = json.load(sys.stdin)
    memory = job['limits']['memory_mib'] << 20
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    seconds = max(1, int(job['limits']['seconds']) + 1)
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    snapshot = MappingProxyType({name: tuple(tuple(row) for row in rows)
                                 for name, rows in job['snapshot'].items()})
    profiler = None
    if job.get('profile'):
        import cProfile
        profiler = cProfile.Profile()
    syntax = None
    try:
        if 'rust_syntax' in job:
            import runpy
            service = runpy.run_path(job['rust_syntax']['helper'])['RustSyntax']
            syntax = service(job['rust_syntax']['tool'], job['limits']['seconds'])
        namespace = {'__name__': 'optimization'}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            exec(compile(job['source'], '<optimization>', 'exec'), namespace)
            if profiler is not None:
                profiler.enable()
            try:
                result = (namespace['optimize'](snapshot, syntax) if syntax is not None
                          else namespace['optimize'](snapshot))
            finally:
                if profiler is not None:
                    profiler.disable()
        if not isinstance(result, dict) or set(result) != set(job['outputs']):
            raise ValueError('return a dict containing exactly the declared output relations, including empty tables')
        for relation, rows in result.items():
            if not isinstance(rows, (tuple, list)):
                raise ValueError(f'{relation}: expected an array of rows')
            for index, row in enumerate(rows):
                if not isinstance(row, (tuple, list)) or any(v is not None and type(v) not in (str, int, bool) for v in row):
                    raise ValueError(f'{relation} row {index}: expected string/int/bool/null cells')
        response = {'protocol': job['protocol'], 'rows': result}
    except BaseException as error:
        # A named error, not an undecoded Python traceback, crosses the protocol.
        response = {'error': f'{type(error).__name__}: {error}'}
    if syntax is not None:
        response['syntax_queries'] = syntax.queries
    if profiler is not None:
        import pstats
        stats = pstats.Stats(profiler)
        response['profile'] = [dict(file=file, line=line, function=function, primitive_calls=cc,
                                    calls=nc, self_seconds=tt, cumulative_seconds=ct)
                               for (file, line, function), (cc, nc, tt, ct, _callers) in stats.stats.items()]
        response['profile'].sort(key=lambda row: (-row['cumulative_seconds'], row['file'], row['line']))
    print(json.dumps(response, allow_nan=False))


if __name__ == '__main__':
    main()
