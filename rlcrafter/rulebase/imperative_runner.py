"""Isolated typed-row protocol runner. Contains no learned transformation."""
import contextlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
from types import MappingProxyType, SimpleNamespace


def rust(job, binary=None, syntax=None):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'src').mkdir()
        (root / 'Cargo.toml').write_text('[package]\nname="learned_relation_pass"\nversion="0.0.0"\nedition="2021"\n'
                                      '[dependencies]\nserde_json={version="1",features=["arbitrary_precision"]}\n')
        wrapper = '''
fn main() {
    let snapshot: serde_json::Value = serde_json::from_reader(std::io::stdin()).expect("snapshot JSON");
    let output = transform(snapshot);
    serde_json::to_writer(std::io::stdout(), &serde_json::json!({
        "output": output, "explanations": __rlcrafter_explanations()
    })).expect("output JSON");
}
'''
        if binary is not None:
            wrapper = '''
fn __rlcrafter_read() -> serde_json::Value {
    let mut line = String::new();
    std::io::stdin().read_line(&mut line).expect("input line");
    serde_json::from_str(&line).expect("input JSON")
}
pub fn binary_query(request: serde_json::Value) -> serde_json::Value {
    use std::io::Write;
    println!("{}", serde_json::json!({"binary_query": request}));
    std::io::stdout().flush().expect("flush binary query");
    let response = __rlcrafter_read();
    if let Some(error) = response.get("error") { panic!("binary query: {}", error); }
    response
}
fn main() {
    let snapshot = __rlcrafter_read();
    let output = transform(snapshot);
    println!("{}", serde_json::json!({"output": output, "explanations": __rlcrafter_explanations()}));
}
'''
            if syntax is not None:
                wrapper += '''
pub fn rust_syntax(request: serde_json::Value) -> serde_json::Value {
    use std::io::Write;
    println!("{}", serde_json::json!({"rust_syntax": request}));
    std::io::stdout().flush().expect("flush Rust syntax query");
    let response = __rlcrafter_read();
    if let Some(error) = response.get("error") { panic!("Rust syntax query: {}", error); }
    response
}
'''
        explanations = '''
std::thread_local! {
    static __RLCRAFTER_EXPLANATIONS: std::cell::RefCell<Vec<serde_json::Value>> =
        std::cell::RefCell::new(Vec::new());
}
pub fn explain_output(record: serde_json::Value) {
    __RLCRAFTER_EXPLANATIONS.with(|rows| rows.borrow_mut().push(record));
}
fn __rlcrafter_explanations() -> Vec<serde_json::Value> {
    __RLCRAFTER_EXPLANATIONS.with(|rows| rows.borrow().clone())
}
'''
        (root / 'src/main.rs').write_text(job['source'] + '\n' + explanations + wrapper)
        env = {**os.environ, 'CARGO_HOME': str(root / 'cargo'), 'CARGO_TARGET_DIR': str(root / 'target'),
               'CARGO_NET_OFFLINE': 'true', 'CARGO_BUILD_JOBS': '1', 'RUSTFLAGS': '-C codegen-units=1'}
        (root / 'cargo').mkdir()
        for name in ('registry', 'git'):
            (root / 'cargo' / name).symlink_to(Path('/opt/cargo') / name)
        built = subprocess.run(['cargo', 'build', '--offline', '--manifest-path', str(root / 'Cargo.toml')],
                               env=env, capture_output=True, text=True)
        if built.returncode:
            raise ValueError('Rust pass compilation failed: ' + built.stderr)
        if binary is not None:
            with (root / 'stderr').open('w+') as errors:
                process = subprocess.Popen([str(root / 'target/debug/learned_relation_pass')],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True)
                try:
                    process.stdin.write(json.dumps(job['snapshot']) + '\n')
                    process.stdin.flush()
                    output = None
                    for line in process.stdout:
                        message = json.loads(line)
                        if set(message) == {'binary_query'}:
                            try:
                                response = binary.query(message['binary_query'])
                            except Exception as error:
                                response = {'error': str(error)}
                            process.stdin.write(json.dumps(response) + '\n')
                            process.stdin.flush()
                        elif set(message) == {'rust_syntax'} and syntax is not None:
                            try:
                                response = syntax(message['rust_syntax'])
                            except Exception as error:
                                response = {'error': f'{type(error).__name__}: {error}'}
                            process.stdin.write(json.dumps(response) + '\n')
                            process.stdin.flush()
                        elif set(message) == {'output', 'explanations'} and output is None:
                            output = message
                        else:
                            raise ValueError('Rust pass returned an invalid binary protocol message')
                    code = process.wait()
                    if code or output is None:
                        errors.seek(0)
                        raise ValueError('Rust pass execution failed: ' + errors.read())
                    errors.seek(0)
                    sys.stderr.write(errors.read())
                    return output
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
        result = subprocess.run([str(root / 'target/debug/learned_relation_pass')],
                                input=json.dumps(job['snapshot']), capture_output=True, text=True)
        if result.returncode:
            raise ValueError('Rust pass execution failed: ' + result.stderr)
        sys.stderr.write(result.stderr)
        return json.loads(result.stdout)


def main():
    job = json.load(sys.stdin)
    resource.setrlimit(resource.RLIMIT_AS, (job['limits']['memory_mib'] << 20,) * 2)
    seconds = max(1, int(job['limits']['seconds']) + 1)
    resource.setrlimit(resource.RLIMIT_CPU, (seconds,) * 2)
    binary, syntax = None, None
    try:
        if 'binary' in job:
            import runpy
            import types
            helper = Path(job['binary_service'])
            decoder = types.ModuleType('extension_runner')
            decoder.__dict__.update(runpy.run_path(str(helper.with_name('extension_runner.py'))))
            sys.modules['extension_runner'] = decoder
            service = runpy.run_path(str(helper))['BinaryService']
            binary = service(**job['binary'])
        if 'rust_syntax' in job:
            import runpy
            service = runpy.run_path(job['rust_syntax']['helper'])['RustSyntax']
            syntax = service(job['rust_syntax']['tool'], job['limits']['seconds'])
        if job['language'] == 'rust':
            returned = rust(job, binary, syntax)
            output, explanations = returned['output'], returned['explanations']
        else:
            explanations = []
            def explain_output(record):
                explanations.append(json.loads(json.dumps(record, allow_nan=False)))
            snapshot = MappingProxyType({n: tuple(tuple(r) for r in rows) for n, rows in job['snapshot'].items()})
            namespace = {'__name__': 'learned_relation_pass', 'explain_output': explain_output}
            with contextlib.redirect_stdout(sys.stderr):
                exec(compile(job['source'], '<relation pass>', 'exec'), namespace)
                output = (namespace['transform'](snapshot, SimpleNamespace(binary=binary, rust_syntax=syntax))
                          if syntax is not None else namespace['transform'](snapshot, binary) if binary is not None
                          else namespace['transform'](snapshot))
        result = {'protocol': job['protocol'], 'rows': output, 'explanations': explanations}
    except BaseException as error:
        import traceback
        result = {'error': f'{type(error).__name__}: {error}', 'traceback': traceback.format_exc()}
    if binary is not None:
        result['binary_queries'] = binary.queries
    if syntax is not None:
        result['syntax_queries'] = syntax.queries
    print(json.dumps(result, allow_nan=False))


if __name__ == '__main__':
    main()
