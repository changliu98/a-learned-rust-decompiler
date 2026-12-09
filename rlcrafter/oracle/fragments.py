"""Compare agent-supplied Rust fragments with bounded binary observations.

Source is compiled unchanged beside the documented state type. The reference
executes from the admitted target entry to the selected cut; the candidate
receives that captured state. Results are observations, not equivalence proofs.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import uuid

from .fragment_reference import REGISTERS
from ..toolchain import rustup_run

STATE_DECLARATION = '''
pub struct FragmentState {
    pub registers: [u64; 16],
    pub rflags: u64,
    pub memory: Vec<(u64, Vec<u8>)>,
}
'''
CONTRACT = dict(schema='rlcrafter.fragment.v1', registers=list(REGISTERS),
    candidate='fn fragment(state: &mut FragmentState) -> u64', state_declaration=STATE_DECLARATION,
    return_value='original binary address of the next declared exit',
    memory='(virtual base, bytes) regions; candidate maps addresses explicitly, never host addresses',
    scope='bounded concrete observations only; external calls, syscalls and symbolic choices unsupported',
    witness_defaults='unspecified general registers are zero; flags default to 2; memory must be explicit')


def _run(argv, directory, timeout, *, text=None, env=None):
    process = subprocess.Popen(argv, cwd=directory, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = process.communicate(text, timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    return process.returncode, out, err


def compare_fragment(binary, entry, *, source, start, exits, witnesses, outputs, root, max_steps=256):
    if not Path('/.dockerenv').is_file():
        raise ValueError('fragment execution requires the Docker toolchain boundary')
    if not isinstance(source, str):
        raise ValueError('fragment source must be Rust text')
    def integer(v): return type(v) is int and 0 <= v < 2**64
    if not integer(start) or not isinstance(exits, list) or not exits or not all(integer(v) for v in exits) or start in exits:
        raise ValueError('start and distinct exits must be ELF virtual addresses; start cannot be an exit')
    if type(max_steps) is not int or not 1 <= max_steps <= 4096:
        raise ValueError('max_steps must be 1..4096')
    if not isinstance(outputs, list) or not outputs or any(v not in (*REGISTERS, 'rflags', 'memory') for v in outputs):
        raise ValueError('outputs must explicitly select general registers, rflags, or memory')
    if not isinstance(witnesses, list) or not 1 <= len(witnesses) <= 32:
        raise ValueError('provide 1..32 concrete entry-state witnesses')
    for w in witnesses:
        if set(w) - {'registers', 'rflags', 'memory'}:
            raise ValueError('witness accepts registers, rflags and memory only')
        if any(k not in REGISTERS or not integer(v) for k,v in w.get('registers', {}).items()) or not integer(w.get('rflags',2)):
            raise ValueError('invalid witness register or flags value')
        intervals = []
        for region in w.get('memory', []):
            base, data = region['base'], region['bytes']
            if not integer(base) or not isinstance(data,list) or not 1 <= len(data) <= 65536 or any(type(b) is not int or not 0<=b<=255 for b in data):
                raise ValueError('memory regions require a u64 base and 1..65536 bytes')
            end = base+len(data)
            if end >= 2**64 or any(base<b and a<end for a,b in intervals):
                raise ValueError('witness memory regions overlap or overflow')
            intervals.append((base,end))
        if sum(b-a for a,b in intervals)>262144:
            raise ValueError('witness memory exceeds 256 KiB')
    directory = Path(root)/('fragment-'+uuid.uuid4().hex)
    directory.mkdir(parents=True)
    request = dict(binary=str(binary), entry=entry, start=start, exits=exits, witnesses=witnesses, max_steps=max_steps)
    identity = dict(binary_sha256=hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
                    candidate_sha256=hashlib.sha256(source.encode()).hexdigest(), outputs=outputs, **request)
    (directory/'REQUEST.json').write_text(json.dumps(identity,indent=2)+'\n')
    (directory/'candidate.rs').write_text(source)
    result = dict(contract=CONTRACT, identity=identity, directory=str(directory), cases=[],
                  equivalence_claim=False, full_function_acceptance=False)
    try:
        python = os.environ.get('OXIDIZER_EVAL_PYTHON')
        if not python: raise ValueError('the image does not name its angr interpreter')
        env={k:v for k,v in os.environ.items() if k!='PYTHONPATH'}
        env.setdefault('LOGNAME', env.get('USER') or 'rlcrafter')
        env.setdefault('USER', env['LOGNAME'])
        rc,out,err=_run([python,str(Path(__file__).with_name('fragment_reference.py'))], directory,120,
                        text=json.dumps(request),env=env)
        (directory/'reference.stderr').write_text(err)
        reference=json.loads(out) if not rc else dict(status='unavailable',reason=err[-2000:])
        (directory/'REFERENCE.json').write_text(json.dumps(reference,indent=2)+'\n')
        rows=reference.get('cases',[])
        ready=[(i,row) for i,row in enumerate(rows) if row['status']=='observed']
        result['reference_engine']={k:reference.get(k) for k in
                                   ('engine','version','adapter','adapter_sha256')}
        if not ready:
            result.update(status='unavailable',cases=rows,reason=reference.get('reason','no witness reached a comparable fragment'))
        else:
            branches=[]
            for i,row in ready:
                state=row['captured']
                memory=','.join(f"({m['base']}u64, vec!{m['bytes']})" for m in state['memory'])
                branches.append(f"{i} => FragmentState {{ registers: {state['registers']}, rflags: {state['rflags']}, memory: vec![{memory}] }}")
            harness = STATE_DECLARATION + '\n' + source + '\n' + r'''fn main() {
    let case: usize = std::env::args().nth(1).unwrap().parse().unwrap();
    let mut s = match case { CASE_ARMS, _ => panic!("unknown witness") };
    let exit = fragment(&mut s);
    println!("{{\"exit\":{},\"registers\":{:?},\"rflags\":{},\"memory\":[", exit, s.registers, s.rflags);
    for (i,(base,data)) in s.memory.iter().enumerate() {
        if i > 0 { print!(","); }
        print!("{{\"base\":{},\"bytes\":{:?}}}", base, data);
    }
    println!("]}}");
}'''.replace('CASE_ARMS', ','.join(branches))
            path=directory/'harness.rs';path.write_text(harness)
            executable=directory/'candidate'
            rc,out,err=_run([*rustup_run('rustc'),'--edition=2021',str(path),'-o',str(executable)],directory,60)
            (directory/'compile.stderr').write_text(err)
            if rc:result.update(status='compile_error',diagnostic=err[-5000:])
            else:
                for i,row in enumerate(rows):
                    if row['status']!='observed': result['cases'].append(row);continue
                    try:
                        rc,out,err=_run([str(executable),str(i)],directory,5)
                        actual=json.loads(out) if rc==0 else None
                        differences=[]
                        if actual is not None:
                            expected={**row['output'],'exit':row['exit']}
                            for name in ['exit',*outputs]:
                                want=expected['registers'][REGISTERS.index(name)] if name in REGISTERS else expected[name]
                                got=actual['registers'][REGISTERS.index(name)] if name in REGISTERS else actual[name]
                                if want!=got:differences.append(dict(observation=name,expected=want,actual=got))
                        result['cases'].append(dict(status='crashed' if rc else 'different' if differences else 'matched',
                            differences=differences,exit_status=rc,stderr=err[-2000:],captured=row['captured']))
                    except (subprocess.TimeoutExpired,ValueError,KeyError,IndexError) as error:
                        result['cases'].append(dict(status='unavailable',reason=str(error)))
                result['status']='measured'
    except (OSError,ValueError,subprocess.TimeoutExpired) as error:
        result.update(status='unavailable',reason=f'{type(error).__name__}: {error}')
    result['counts']={status:sum(r['status']==status for r in result['cases']) for status in ('matched','different','crashed','unavailable')}
    (directory/'RESULT.json').write_text(json.dumps(result,indent=2)+'\n')
    return result
