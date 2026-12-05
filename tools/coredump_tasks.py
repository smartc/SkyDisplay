"""List every task in an ESP32-S3 (Xtensa) ELF-format core dump: name, priority, PC and a windowed-ABI backtrace.
usage: python coredump_tasks.py dump.bin firmware.elf addr2line.exe"""
import struct, subprocess, sys

raw = open(sys.argv[1], 'rb').read()
elf, a2l_exe = sys.argv[2], sys.argv[3]
e = raw.find(b'\x7fELF')
d = raw[e:]
phoff, = struct.unpack_from('<I', d, 28)
phentsize, phnum = struct.unpack_from('<HH', d, 42)
mem = []   # (vaddr, bytes)
notes = []
for i in range(phnum):
    p_type, p_off, p_vaddr, _, p_filesz, _, _, _ = struct.unpack_from('<8I', d, phoff + i * phentsize)
    seg = d[p_off:p_off + p_filesz]
    if p_type == 1: mem.append((p_vaddr, seg))
    elif p_type == 4: notes.append(seg)

def rd(addr, n=4):
    for va, b in mem:
        if va <= addr and addr + n <= va + len(b): return b[addr - va:addr - va + n]
    return None
def word(addr):
    b = rd(addr); return struct.unpack('<I', b)[0] if b else None

tasks = []
extra = None
for seg in notes:
    o = 0
    while o + 12 <= len(seg):
        namesz, descsz, typ = struct.unpack_from('<3I', seg, o)
        name = seg[o + 12:o + 12 + namesz].rstrip(b'\0')
        do = o + 12 + ((namesz + 3) & ~3)
        desc = seg[do:do + descsz]
        o = do + ((descsz + 3) & ~3)
        if name == b'CORE' and typ == 1:
            tcb = struct.unpack_from('<I', desc, 24)[0]
            regs = struct.unpack_from('<%dI' % ((len(desc) - 72) // 4), desc, 72)
            tasks.append((tcb, regs))
        elif name == b'EXTRA_INFO':
            extra = struct.unpack_from('<%dI' % (len(desc) // 4), desc)

def fix(pc): return (pc & 0x3fffffff) | 0x40000000
def backtrace(regs, depth=14):
    pcs = [regs[0]]
    ra, sp = regs[64], regs[65]
    for _ in range(depth):
        if ra == 0 or sp is None: break
        pcs.append(fix(ra))
        nra, nsp = word(sp - 16), word(sp - 12)
        if nra is None or nsp is None or nsp <= sp: break
        ra, sp = nra, nsp
    return pcs

def a2l(pcs):
    out = subprocess.run([a2l_exe, '-pfiaC', '-e', elf] + ['0x%08x' % p for p in pcs], capture_output=True, text=True).stdout
    lines = []
    for ln in out.splitlines():
        ln = ln.replace('\\', '/')
        if ' at ' in ln:
            head, path = ln.split(' at ', 1)
            ln = head + ' at ' + path.rsplit('/', 1)[-1]
        lines.append('    ' + ln)
    return '\n'.join(lines)

if extra: print('crashed TCB 0x%08x, exccause %d, excvaddr 0x%08x' % (extra[0], extra[2], extra[4]))
for tcb, regs in tasks:
    nm = (rd(tcb + 52, 16) or b'?').split(b'\0')[0].decode('ascii', 'replace')
    w = [word(tcb + 44 + 4 * k) for k in range(18)]
    print('\n== task %-12s TCB 0x%08x  prio %s  words after name: %s' % (nm, tcb, w[0], ' '.join('%s' % x for x in w[6:14])))
    print(a2l(backtrace(regs)))
