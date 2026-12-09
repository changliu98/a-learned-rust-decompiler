"""Bounded concrete x86-64 observations, run by the image's angr interpreter.

This is an instrument, never a lifter or a producer of rule facts. No external
calls, syscalls, symbolic choices, or writes outside witness-owned memory.
"""
import json
import logging
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

REGISTERS = ('rax', 'rbx', 'rcx', 'rdx', 'rsi', 'rdi', 'rbp', 'rsp',
             'r8', 'r9', 'r10', 'r11', 'r12', 'r13', 'r14', 'r15')
ADAPTER = 'rlcrafter.amd64-umul-flags.v1'


@contextmanager
def _unsigned_mul_flags():
    """Correct MUL's defined CF/OF bits only in this reference subprocess.

    The pinned angr helper shifts the truncated low product, losing the high
    half and sign-extending the low half instead. Intel MUL sets CF and OF
    exactly when the unsigned double-width product has a nonzero high half.
    Keep the engine's other (architecturally undefined) MUL flag values and
    restore its helper afterwards; the pinned installation is never edited.
    """
    import claripy
    from angr.engines.vex.claripy import ccall

    original = ccall.pc_actions_UMUL

    def corrected(state, nbits, cc_dep1, cc_dep2, cc_ndep, platform=None):
        _, pf, af, zf, sf, _ = original(
            state, nbits, cc_dep1, cc_dep2, cc_ndep, platform=platform)
        left = cc_dep1[nbits - 1:0].zero_extend(nbits)
        right = cc_dep2[nbits - 1:0].zero_extend(nbits)
        high = (left * right)[2 * nbits - 1:nbits]
        overflow = claripy.If(high != 0, claripy.BVV(1, 1), claripy.BVV(0, 1))
        return ccall.pc_make_rdata(ccall.data[platform]['size'],
                                  overflow, pf, af, zf, sf, overflow, platform=platform)

    ccall.pc_actions_UMUL = corrected
    try:
        yield
    finally:
        ccall.pc_actions_UMUL = original


def observe(request):
    with _unsigned_mul_flags():
        result = _observe(request)
    result.update(adapter=ADAPTER, adapter_sha256=sha256(Path(__file__).read_bytes()).hexdigest())
    return result


def _observe(request):
    import angr
    import capstone
    logging.getLogger('angr').setLevel(logging.ERROR)
    project = angr.Project(request['binary'], auto_load_libs=False)
    if project.arch.name != 'AMD64':
        raise ValueError('fragment observations support x86-64 only')
    decoder = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    decoder.detail = True
    answers = []
    for witness in request['witnesses']:
        try:
            state = project.factory.blank_state(addr=request['entry'])
            for name in REGISTERS:
                setattr(state.regs, name, witness.get('registers', {}).get(name, 0))
            state.regs.eflags = witness.get('rflags', 2)
            regions = witness.get('memory', [])
            for region in regions:
                if any(region['base'] <= s.max_addr and s.min_addr < region['base']+len(region['bytes'])
                       for s in project.loader.main_object.segments):
                    raise ValueError('witness memory overlaps the admitted ELF')
                state.memory.store(region['base'], bytes(region['bytes']))

            def concrete(value, st=None):
                st = state if st is None else st
                if st.solver.symbolic(value):
                    raise ValueError('reference touched an unspecified symbolic value')
                return st.solver.eval(value)

            def memory_access(st, write=False):
                prefix = 'mem_write' if write else 'mem_read'
                address = concrete(getattr(st.inspect, prefix+'_address'), st)
                width = getattr(st.inspect, prefix+'_length')
                size = width if isinstance(width, int) else concrete(width, st)
                owned = any(r['base'] <= address and address+size <= r['base']+len(r['bytes']) for r in regions)
                segment = project.loader.find_segment_containing(address)
                image_read = (not write and segment is not None and not segment.is_writable
                              and address+size-1 <= segment.max_addr)
                if not owned and not image_read:
                    raise ValueError(f'reference {prefix} outside witness memory at {address:#x}')

            state.inspect.b('mem_read', when=angr.BP_BEFORE, action=lambda st: memory_access(st))
            state.inspect.b('mem_write', when=angr.BP_BEFORE, action=lambda st: memory_access(st, True))

            def snapshot(st):
                values = [concrete(getattr(st.regs, name), st) for name in REGISTERS]
                memory = []
                for r in regions:
                    value = st.memory.load(r['base'], len(r['bytes']))
                    concrete(value, st)
                    memory.append(dict(base=r['base'], bytes=list(st.solver.eval(value, cast_to=bytes))))
                return dict(registers=values, rflags=concrete(st.regs.eflags, st), memory=memory)

            captured, trace = None, []
            for _ in range(request['max_steps']):
                pc = concrete(state.regs.rip)
                if captured is None and pc == request['start']:
                    captured = snapshot(state)
                if captured is not None and pc in request['exits']:
                    answers.append(dict(status='observed', captured=captured, output=snapshot(state), exit=pc, trace=trace))
                    break
                if project.is_hooked(pc) or not project.loader.main_object.contains_addr(pc):
                    raise ValueError('reference left the admitted ELF or entered a simulated external call')
                instruction = next(decoder.disasm(project.loader.memory.load(pc, 15), pc, count=1), None)
                if instruction is None:
                    raise ValueError('reference instruction could not be decoded')
                if (capstone.CS_GRP_CALL in instruction.groups or capstone.CS_GRP_INT in instruction.groups
                        or instruction.mnemonic in ('syscall', 'sysenter', 'int', 'iret', 'iretq')):
                    raise ValueError('calls, syscalls and interrupts are outside this fragment instrument')
                trace.append(pc)
                successors = project.factory.successors(state, num_inst=1)
                if len(successors.flat_successors) != 1 or successors.unconstrained_successors:
                    raise ValueError('reference did not produce one concrete successor')
                state = successors.flat_successors[0]
            else:
                raise ValueError('reference exceeded the instruction bound or never reached a declared exit')
        except Exception as error:
            answers.append(dict(status='unavailable', reason=f'{type(error).__name__}: {error}'))
    return dict(schema='rlcrafter.fragment-reference.v1', engine='angr', version=angr.__version__, cases=answers)


if __name__ == '__main__':
    try:
        print(json.dumps(observe(json.load(sys.stdin))))
    except Exception as error:
        print(json.dumps(dict(status='unavailable', reason=f'{type(error).__name__}: {error}')))
