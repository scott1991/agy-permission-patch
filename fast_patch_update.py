#!/usr/bin/env python3
"""Prepare an agy patch review, build a static candidate, or test and install locally.

Unknown instruction layouts fail closed and use PATCH-UPDATE.md instead.
The --reviewed switch records the operator's code review, not user approval.
"""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time

from patch_skip_permissions import locate, read_layout

ROOT = Path(__file__).resolve().parent
DEFAULT_TARGET = Path('/Users/scott/.local/bin/agy')
OBJDUMP = Path('/opt/homebrew/opt/llvm/bin/llvm-objdump')
# Reviewed permission-mode check through agy 1.6.2, including all relative
# branch offsets. 1.6.2 folds the mode check into one block whose final tbnz
# (0x1046bf1e8) branches to the auto-approve entry (0x1046bf428).
# The encoded address and call displacements are part of the exact match.
MODE_CHECK = tuple(int(word, 16) for word in '''
f9400064 a9439885 a9501c84 b5000067 aa0503e4 aa0603e7 f940d7e1 a9409825
b4000066 aa0603e5 14000010 b4000065 f9401ca5 14000002 aa1f03e5 b4000145
a94098a5 f0059288 91024108 eb0800bf 54000040 aa1f03e6 54000061 f94000c5
14000002 aa1f03e5 f90097e5 36000060 aa1f03e0 14000022 f10038ff 540003e1
f9400086 d28d8c27 f2ac2ee7 f2ce6f27 f2ee05a7 eb0700df 540002c1 b9400886
d28dee47 f2acac67 6b0700df 540001e1 79401884 d28c8ca6 6b06009f 54000060
aa1f03e0 1400000e aa0503e0 9724cfc2 f100001f 9a9f17e1 f94093e3 aa0103e0
f940d7e1 14000006 aa1f03e0 14000004 aa1f03e0 14000002 aa1f03e0 37001200
'''.split())
# agy 1.6.4 build 4620199824064512 relocates the ADRP/ADD pair and the call
# to ClassifyComputerPermission. Keep all three words tied to that snapshot.
MODE_CHECK_BY_SHA256 = {
    '13582618a5470511c1fdecfb77f725757076785defb807e6803a06413e43f926': (
        MODE_CHECK[:17] + (0xf0059ba8, 0x91150108) + MODE_CHECK[19:51]
        + (0x9722e392,) + MODE_CHECK[52:]
    ),
}
FLAG_REGISTRAR = 'google3/base/go/flag.(*FlagSet).declareFlag'
APPROVAL_CALLS = (
    'runtime.mallocgcSmallScanNoHeaderSC4', 'runtime.convTstring',
    'runtime.gcWriteBarrier2', 'runtime.convT64',
    'runtime.gcWriteBarrier2', 'google3/base/go/log.ctxlogf',
)
# The reviewed path from allocation to the auto-approval log, including
# the two forward branches around Go's write barriers. 1.6.2 keeps the nop after
# the second write barrier and loads the pending step after the log call;
# re-check the calls before editing.
APPROVAL_MNEMONICS = '''
orr adrp add orr bl str ldr ldp bl adrp add ldr str adrp ldr cbz ldr bl
stp str ldr ldr bl adrp add ldr str adrp ldr cbz ldr bl stp str nop mov mov
orr mov mov mov adrp add orr mov mov bl ldr
'''.split()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def run(argv, **kwargs):
    return subprocess.run([str(arg) for arg in argv], check=True, **kwargs)


def pair_address(words, index, pc, register):
    """Decode only ADRP Xn; ADD Xn, Xn, #imm12 (no shifted ADD)."""
    first, second = words[index:index + 2]
    require(first & 0x9f00001f == 0x90000000 | register, 'Expected ADRP')
    require(second & 0xffc003ff == 0x91000000 | register << 5 | register,
            'Expected unshifted ADD')
    pages = ((first >> 29 & 3) | (first >> 5 & 0x7ffff) << 2)
    if pages & (1 << 20):
        pages -= 1 << 21
    return (pc & ~4095) + pages * 4096 + (second >> 10 & 4095)


def disassemble(binary, target, output, complete=False):
    options = ['--disassemble', '--disassemble-zeroes'] if complete else ['--disassemble']
    result = run([OBJDUMP, *options, '--start-address=' + target['address'],
                  '--stop-address=' + target['end'], binary], capture_output=True, text=True)
    output.write_text(result.stdout)
    instructions = []
    for line in result.stdout.splitlines():
        match = re.match(r'^([0-9a-f]+):\s+([0-9a-f]{8})\s+(.+)$', line)
        if match:
            instructions.append((int(match[1], 16), int(match[2], 16), match[3]))
    require(instructions, 'No instructions returned by llvm-objdump')
    return instructions


def verify_disassembly(raw, target, instructions):
    start, end = (int(target[key], 16) for key in ('address', 'end'))
    require(end > start and start % 4 == end % 4 == 0 and
            [pc for pc, _, _ in instructions] == list(range(start, end, 4)),
            'Incomplete disassembly of ' + target['name'])
    require(all('<unknown>' not in asm for _, _, asm in instructions),
            'Undecoded instruction in ' + target['name'])
    segments, _ = read_layout(raw)
    offset = locate(segments, start, end - start, 4)
    decoded = struct.pack(f'<{len(instructions)}I', *(word for _, word, _ in instructions))
    require(raw[offset:offset + len(decoded)] == decoded,
            'Disassembly bytes differ from the snapshot for ' + target['name'])


def direct_call_name(row, function_names):
    pc, word, _ = row
    require(word & 0xfc000000 == 0x94000000, 'Expected a direct BL call')
    displacement = word & 0x03ffffff
    if displacement & (1 << 25):
        displacement -= 1 << 26
    return function_names.get(pc + displacement * 4)


def _bitmask_value(n, imms, immr, sf):
    combined = ((n & 1) << 6) | ((~imms) & 0x3f)
    if combined == 0:
        return None
    length = combined.bit_length() - 1
    if length < 1:
        return None
    levels = (1 << length) - 1
    s, r = imms & levels, immr & levels
    if s == levels:
        return None
    esize = 1 << length
    mask = (1 << esize) - 1
    element = (1 << (s + 1)) - 1
    element = (((element >> r) | (element << (esize - r))) & mask) if r else element & mask
    value = 0
    for shift in range(0, 64, esize):
        value |= element << shift
    return value if sf else value & 0xffffffff


def _writes_constant(word, register, value):
    """True when one MOVZ/ORR-immediate writes the exact constant to a register."""
    if word & 0x1f != register:
        return False
    sf = word >> 31
    opc = (word >> 29) & 3
    if opc == 1 and (word >> 23) & 0x3f == 0x24:      # ORR (immediate)
        if (word >> 5) & 0x1f != 31:                  # must be the MOV alias (Rn=zr)
            return False
        return _bitmask_value((word >> 22) & 1, (word >> 10) & 0x3f,
                              (word >> 16) & 0x3f, sf) == value
    if opc == 2 and (word >> 23) & 0x3f == 0x25:      # MOVZ
        return (((word >> 5) & 0xffff) << (((word >> 21) & 3) * 16)) == value
    return False


def find_flag_binding(raw, init):
    segments, _ = read_layout(raw)
    binding = []
    words = [row[1] for row in init]
    for index in range(len(words) - 8):
        if not _writes_constant(words[index + 4], 4, 28):
            continue  # x4 = 28, the exact flag name length
        try:
            flag = pair_address(words, index, init[index][0], 2)
            name = pair_address(words, index + 2, init[index + 2][0], 3)
            offset = locate(segments, name, 28, 1)
            if raw[offset:offset + 28] != b'dangerously-skip-permissions':
                continue
            require(words[index + 8] & 0xfc000000 == 0x94000000, 'Expected flag registration BL')
            locate(segments, flag, 1, 2, file_backed=False)
            binding.append((flag, index))
        except ValueError:
            continue
    require(len(binding) == 1, 'Flag binding not unique; use full analysis')
    return binding[0]


def _mnemonic(row):
    return row[2].split()[0]


def _is_load(word):
    return ((word & 0x3B000000) == 0x39000000      # LDR (unsigned offset)
            or (word & 0x3A000000) == 0x28000000)  # LDP/STP (signed offset)


def _is_replayable_ldr(word):
    return ((word & 0xFFC00000) == 0xF9400000      # LDR X, unsigned offset
            and ((word >> 5) & 31) != 16          # base register not x16
            and (word & 31) != 16)                # dest register not x16


def _ends_block(word):
    return ((word & 0xFC000000) == 0x14000000      # b
            or (word & 0xFF000010) == 0x54000000   # b.cond
            or (word & 0x7E000000) == 0x34000000   # cbz/cbnz
            or (word & 0x7E000000) == 0x36000000   # tbz/tbnz
            or (word & 0xFFFFFC1F) == 0xD61F0000   # br
            or (word & 0xFFFFFC1F) == 0xD65F0000)  # ret


def _sign_extend(value, bits):
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def _direct_branch(word):
    """Return (kind, byte offset) for direct PC-relative ARM64 branches."""
    if (word & 0xFC000000) in (0x14000000, 0x94000000):
        return ('bl' if word & 0x80000000 else 'b',
                _sign_extend(word & 0x3FFFFFF, 26) * 4)
    if (word & 0xFF000010) == 0x54000000:
        return ('b.cond', _sign_extend((word >> 5) & 0x7FFFF, 19) * 4)
    if (word & 0x7E000000) == 0x34000000:
        return ('cbz', _sign_extend((word >> 5) & 0x7FFFF, 19) * 4)
    if (word & 0x7E000000) == 0x36000000:
        return ('tbz', _sign_extend((word >> 5) & 0x3FFF, 14) * 4)
    return None


_X16_LOAD_MNEMONICS = frozenset('''
ldr ldrb ldrh ldrsb ldrsh ldrsw ldur ldurb ldurh ldursb ldursh ldursw
ldp ldnp ldaxr ldxr ldar ldlar ldarb ldarh ldaxrb ldaxrh
'''.split())
_X16_WRITE_MNEMONICS = frozenset('''
mov adrp adr movz movn orr and add sub adds subs lsl lsr asr mul madd msub
udiv sdiv bic eor eon cset csel csinc csinv csneg neg negs mvn sxtw sxtb sxth
uxtb uxth ubfx sbfx
'''.split())


def _x16_access(row):
    """Return (reads, writes) for x16/w16; unknown forms count as reads."""
    asm = row[2]
    if not re.search(r'\b[wx]16\b', asm):
        return False, False

    def mentions(text):
        return re.search(r'\b[wx]16\b', text) is not None

    parts = asm.split(None, 1)
    mnemonic = parts[0]
    operands = parts[1] if len(parts) > 1 else ''
    if mnemonic in ('cmp', 'cmn', 'tst', 'tbz', 'tbnz', 'cbz', 'cbnz') \
            or mnemonic.startswith('st'):
        return True, False
    if mnemonic in _X16_LOAD_MNEMONICS:
        if '[' in operands:
            destination, address = operands.split('[', 1)
            return mentions(address), mentions(destination)
        destination, _, remaining = operands.partition(',')
        return mentions(remaining), mentions(destination)
    if mnemonic in _X16_WRITE_MNEMONICS:
        destination, _, remaining = operands.partition(',')
        return mentions(remaining), mentions(destination)
    return True, False


def _x16_dead_after(handler, entry_indices):
    """True when every path from the entries overwrites x16 before reading it."""
    require(all(0 <= position < len(handler) for position in entry_indices),
            'Insertion entry points are outside the handler')
    pcs = [row[0] for row in handler]
    index = {pc: position for position, pc in enumerate(pcs)}
    reads, writes, successors = [], [], []
    for position, row in enumerate(handler):
        pc, word, _ = row
        read, write = _x16_access(row)
        reads.append(read)
        writes.append(write)
        following = position + 1 if position + 1 < len(handler) else None
        branch = _direct_branch(word)
        if branch:
            kind, offset = branch
            target = index.get(pc + offset)
            if kind == 'b':
                successors.append([] if target is None else [target])
            elif kind == 'bl':
                successors.append([] if following is None else [following])
            else:
                successors.append(([] if target is None else [target])
                                  + ([] if following is None else [following]))
        elif (word & 0xFFFFFC1F) == 0xD61F0000:  # br
            successors.append([])
        elif (word & 0xFFFFFC1F) == 0xD63F0000:  # blr
            successors.append([] if following is None else [following])
        elif (word & 0xFFFFFC1F) == 0xD65F0000:  # ret
            successors.append([])
        else:
            successors.append([] if following is None else [following])
    live = [False] * len(handler)
    changed = True
    while changed:
        changed = False
        for position in range(len(handler) - 1, -1, -1):
            live_after = any(live[successor] for successor in successors[position])
            result = reads[position] or (not writes[position] and live_after)
            if result != live[position]:
                live[position] = result
                changed = True
    return not any(live[position] for position in entry_indices)


def _approve_index(handler, tail_end):
    """Find the auto-approve entry: the tail word or its direct branch target."""
    row = handler[tail_end]
    branch = _direct_branch(row[1])
    if branch is None:
        return tail_end
    kind, offset = branch
    require(kind in ('b', 'b.cond', 'cbz', 'tbz'),
            'Auto-approve branch changed; use full analysis')
    pcs = {row[0]: position for position, row in enumerate(handler)}
    target = pcs.get(row[0] + offset)
    require(target is not None,
            'Auto-approve branch target is outside the handler; use full analysis')
    return target


def _branch_reachable(pc, target):
    delta = target - pc
    return delta % 4 == 0 and -(1 << 27) <= delta < (1 << 27)


def _adrp_reachable(pc, target):
    pages = ((target & ~4095) - (pc & ~4095)) // 4096
    return -(1 << 20) <= pages < (1 << 20)


def _padding_candidates(plan):
    candidates = []
    for candidate in plan.get('padding_candidates', []):
        address = int(candidate['address'], 16)
        available = candidate.get('available_bytes')
        available = 24 if available is None else int(available)
        candidates.append((address, available))
    return candidates


def _choose_trampoline_locations(plan, site, approve, flag):
    resume = site + 4
    candidates = _padding_candidates(plan)
    for cave, available in candidates:
        if (available >= 24 and _branch_reachable(site, cave)
                and _branch_reachable(cave + 12, approve)
                and _branch_reachable(cave + 20, resume)
                and _adrp_reachable(cave, flag)):
            return cave, None
    mains = [(address, available) for address, available in candidates
             if available >= 40]
    relays = [address for address, available in candidates
              if available >= 12 and _branch_reachable(site, address)]
    for cave, _available in mains:
        if not (_adrp_reachable(cave, flag)
                and _adrp_reachable(cave + 12, approve)
                and _adrp_reachable(cave + 28, resume)):
            continue
        for relay in relays:
            if relay != cave and _adrp_reachable(relay, cave):
                return cave, relay
    raise ValueError('No executable padding within branch range; use full analysis')


def derive_site(handler, mode_check=MODE_CHECK):
    # Struct offsets change between releases. Keep the semantic tail (the mode
    # checks through the auto-approve entry) strict, and re-derive only the load
    # prologue and its block entry. Anything else still needs the full workflow.
    suffix = mode_check[3:]
    words = [row[1] for row in handler]
    matches = [i for i in range(len(words) - len(suffix) + 1)
               if tuple(words[i:i + len(suffix)]) == suffix]
    require(len(matches) == 1, 'Permission-mode pattern changed or ambiguous; use full analysis')
    end = matches[0]
    start = end
    while start > 0 and _is_load(handler[start - 1][1]):
        start -= 1
    require(start < end and _is_replayable_ldr(handler[start][1]),
            'Permission-mode prologue changed; use full analysis')
    require(start == 0 or _ends_block(handler[start - 1][1]),
            'Permission-mode site is not a block entry; use full analysis')
    return start, end + len(suffix) - 1


def locate_recipe(raw, plan, init, handler, function_names=None):
    source_sha256 = hashlib.sha256(raw).hexdigest()
    mode_check = MODE_CHECK_BY_SHA256.get(source_sha256, MODE_CHECK)
    flag, binding_index = find_flag_binding(raw, init)
    segments, _ = read_layout(raw)
    words = [row[1] for row in init]
    handler_words = [row[1] for row in handler]
    sites = [i for i in range(len(handler_words) - len(mode_check) + 1)
             if tuple(handler_words[i:i + len(mode_check)]) == mode_check]
    require(len(sites) <= 1, 'Permission-mode pattern ambiguous; use full analysis')
    if sites:
        site_index = sites[0]
        tail_end = site_index + len(mode_check) - 1
    else:
        site_index, tail_end = derive_site(handler, mode_check)
    approve_index = _approve_index(handler, tail_end)
    require(approve_index > site_index, 'Auto-approve entry does not follow the site')
    site = handler[site_index][0]
    approve = handler[approve_index][0]
    print(f'Permission-mode site {hex(site)}: '
          + ('exact pattern match' if sites else 'derived from the strict semantic tail'))
    # The trampoline clobbers x16 before entering either path. Reject when x16
    # is read before being overwritten on any path from resume or approve.
    require(_x16_dead_after(handler, [site_index + 1, approve_index]),
            'x16 use after patch site; use full analysis')
    log_marker = b'Always-proceed: auto-approving tool confirmation %q at step %d'
    log_refs = []
    for j in range(approve_index + 1, min(approve_index + 100, len(handler_words) - 1)):
        try:
            address = pair_address(handler_words, j, handler[j][0], 6)
            offset = locate(segments, address, len(log_marker), 1)
            if raw[offset:offset + len(log_marker)] == log_marker:
                log_refs.append(j)
        except ValueError:
            pass
    require(len(log_refs) == 1, 'Auto-approve log reference changed; use full analysis')
    require(plan['padding_candidates'], 'No executable padding; use full analysis')
    cave, relay = _choose_trampoline_locations(plan, site, approve, flag)
    automated = function_names is not None
    if automated:
        # Between the flag arguments and BL, only x5 and x6 are initialized.
        description = binding_index + 5
        pair_address(words, description, init[description][0], 5)
        require(words[binding_index + 7] == 0xd2800766 and
                direct_call_name(init[binding_index + 8], function_names) == FLAG_REGISTRAR,
                'Flag registration call changed; use full analysis')
        approval = handler[approve_index:approve_index + len(APPROVAL_MNEMONICS)]
        require(len(approval) == len(APPROVAL_MNEMONICS) and
                [asm.split()[0] for _, _, asm in approval] == APPROVAL_MNEMONICS and
                [word for _, word, asm in approval if asm.split()[0] == 'cbz']
                == [0x34000083, 0x34000081],
                'Auto-approve path changed; use full analysis')
        require(tuple(direct_call_name(row, function_names) for row in approval
                      if row[2].split()[0] == 'bl') == APPROVAL_CALLS,
                'Auto-approve calls changed; use full analysis')
        require(approve_index < log_refs[0] < approve_index + len(APPROVAL_MNEMONICS),
                'Auto-approve log reference changed; use full analysis')
    note = ('Automated static review passed for the source SHA256 and known ARM64 paths.'
            if automated else 'Strict instruction pattern matched; read review.md before --reviewed.')
    recipe = dict(expected_sha256=source_sha256, site=hex(site),
                  resume=hex(site + 4), approve=hex(approve), flag=hex(flag),
                  cave=hex(cave),
                  original_hex=handler[site_index][1].to_bytes(4, 'little').hex(),
                  review=dict(flag_binding_verified=automated, approve_branch_verified=automated,
                              x16_dead_verified=automated, note=note))
    if relay is not None:
        recipe['relay'] = hex(relay)
    snippet = ['Flag registration (x2 = bool, x3 = exact flag name):']
    snippet += [f'{pc:#x}: {word:08x}  {asm}'
                for pc, word, asm in init[max(0, binding_index - 5):binding_index + 9]]
    snippet += ['', 'Permission check, allocation and auto-approve log path:']
    snippet += [f'{pc:#x}: {word:08x}  {asm}'
                for pc, word, asm in handler[max(0, site_index - 3):log_refs[0] + 6]]
    return recipe, '\n'.join(snippet)


def _check_recipe(raw, plan, handler, function_names, recipe, flag):
    # Gate for externally proposed recipes (including LLM output). The patcher
    # still re-checks bytes, protection, padding and branch ranges; these checks
    # cover the semantic choices that the patcher cannot know.
    source_sha256 = hashlib.sha256(raw).hexdigest()
    require(source_sha256 == plan['sha256'].lower(), 'Snapshot hash mismatch')
    require(str(recipe.get('expected_sha256', '')).lower() == source_sha256,
            'Recipe SHA256 mismatch')
    mode_check = MODE_CHECK_BY_SHA256.get(source_sha256, MODE_CHECK)
    try:
        proposed_flag = int(str(recipe.get('flag')), 16)
    except ValueError:
        proposed_flag = None
    require(proposed_flag == flag, 'Recipe flag differs from the skip-flag binding')
    by_pc = {row[0]: index for index, row in enumerate(handler)}
    site = int(recipe['site'], 16)
    approve = int(recipe['approve'], 16)
    require(site in by_pc and approve in by_pc, 'Recipe site or approve is outside the handler')
    site_index, approve_index = by_pc[site], by_pc[approve]
    require(_is_replayable_ldr(handler[site_index][1]),
            'Recipe site is not a replayable LDR instruction')
    require(site_index == 0 or _ends_block(handler[site_index - 1][1]),
            'Recipe site is not a block entry')
    tail = [row[1] for row in handler[site_index + 3:site_index + len(mode_check)]]
    require(tail == list(mode_check[3:]), 'Recipe site does not match the strict semantic tail')
    require(int(recipe['resume'], 16) == site + 4, 'Recipe resume must be site + 4')
    resume_index = by_pc.get(site + 4)
    require(resume_index is not None, 'Recipe resume is outside the handler')
    require(str(recipe.get('original_hex', '')).lower().removeprefix('0x')
            == handler[site_index][1].to_bytes(4, 'little').hex(),
            'Recipe original_hex does not match the site')
    require(approve_index > site_index, 'Recipe approve must follow the site')
    tail_end = site_index + len(mode_check) - 1
    require(tail_end < len(handler), 'Recipe site is too close to the end of the handler')
    require(approve == handler[_approve_index(handler, tail_end)][0],
            'Recipe approve is not the auto-approve branch target')
    require(_x16_dead_after(handler, [resume_index, approve_index]),
            'x16 use after patch site; reject the recipe')
    approval = handler[approve_index:approve_index + len(APPROVAL_MNEMONICS)]
    require(len(approval) == len(APPROVAL_MNEMONICS), 'Auto-approve path is truncated')
    require([_mnemonic(row) for row in approval] == APPROVAL_MNEMONICS,
            'Auto-approve path changed; reject the recipe')
    require([word for _, word, asm in approval if asm.split()[0] == 'cbz']
            == [0x34000083, 0x34000081], 'Auto-approve path changed; reject the recipe')
    require(tuple(direct_call_name(row, function_names) for row in approval
                  if _mnemonic(row) == 'bl') == APPROVAL_CALLS,
            'Auto-approve calls changed; reject the recipe')
    candidates = {}
    for candidate in plan.get('padding_candidates', []):
        available = candidate.get('available_bytes')
        candidates[int(candidate['address'], 16)] = 24 if available is None else int(available)
    try:
        cave = int(str(recipe.get('cave', '')), 16)
    except ValueError:
        cave = None
    require(cave in candidates, 'Recipe cave is not an executable padding candidate')
    relay_value = recipe.get('relay')
    if relay_value not in (None, ''):
        try:
            relay = int(str(relay_value), 16)
        except ValueError:
            relay = None
        require(relay in candidates and relay != cave,
                'Recipe relay is not a distinct executable padding candidate')
        require(candidates[relay] >= 12, 'Recipe relay padding is too small')
        require(candidates[cave] >= 40,
                'Recipe cave padding is too small for the extended trampoline')
        require(_branch_reachable(site, relay), 'Recipe relay is out of branch range')
        require(_adrp_reachable(cave, flag)
                and _adrp_reachable(cave + 12, approve)
                and _adrp_reachable(cave + 28, site + 4)
                and _adrp_reachable(relay, cave),
                'Recipe extended trampoline address is out of range')
    else:
        require(candidates[cave] >= 24, 'Recipe cave padding is too small')
        require(_branch_reachable(site, cave)
                and _branch_reachable(cave + 12, approve)
                and _branch_reachable(cave + 20, site + 4),
                'Recipe cave is out of branch range; provide relay')
        require(_adrp_reachable(cave, flag), 'Recipe flag address is out of ADRP range')
    recipe['review'] = dict(flag_binding_verified=True, approve_branch_verified=True,
                            x16_dead_verified=True,
                            note='External proposal validated against the strict semantic checks.')
    return recipe


def validate_recipe(raw, plan, init, handler, function_names, recipe):
    flag, _ = find_flag_binding(raw, init)
    return _check_recipe(raw, plan, handler, function_names, recipe, flag)


def already_installed(target, toolkit=None):
    toolkit = toolkit or ROOT
    digest = sha(target)
    for receipt_path in (toolkit / 'updates').glob('*/install-receipt.json'):
        receipt = json.loads(receipt_path.read_text())
        if receipt.get('signed_sha256') == digest:
            print('Already patched:', target, '\nReceipt:', receipt_path)
            return True
    return False


def prepare(source):
    if already_installed(source):
        return
    digest = sha(source)
    case = ROOT / 'updates' / digest[:12]
    if not case.exists():
        run([sys.executable, ROOT / 'prepare_patch_update.py', '--source', source])
    plan = json.loads((case / 'analysis-plan.json').read_text())
    require(plan['sha256'] == digest, 'Case/source hash mismatch')
    # A previous cleanup may have removed the rebuildable snapshot.
    binary = case / 'input/agy'
    if not binary.exists():
        binary.parent.mkdir(exist_ok=True)
        shutil.copy2(source, binary)
    require(sha(binary) == digest, 'Snapshot hash mismatch')
    review_snapshot(case, binary, plan)
    print('Static preparation complete. Read:', case / 'review.md')
    print('After code review: python3 fast_patch_update.py apply --case', case, '--reviewed')


def _init_candidates(targets):
    return [t for t in targets if re.fullmatch(r'main\.init(\.\d+)?', t['name'])]


def _load_function_table(case):
    rows = []
    with (case / 'recovered/functions.tsv').open() as stream:
        for row in csv.DictReader(stream, delimiter='\t'):
            rows.append((int(row['address'], 16), int(row['end'], 16), row['name']))
    rows.sort()
    return rows


def _read_words(raw, segments, start, end):
    length = end - start
    require(length >= 4 and length % 4 == 0, 'Function range is not word-aligned')
    offset = locate(segments, start, length, 4)
    return memoryview(raw)[offset:offset + length].cast('I')


def _scan_direct_callers(raw, segments, functions, target):
    # Match a BL to one address by decoding the encoded displacement instead of
    # disassembling every function, which keeps discovery static and fast.
    hits = []
    for start, end, name in functions:
        if end - start < 4 or (end - start) % 4:
            continue
        try:
            words = _read_words(raw, segments, start, end)
        except ValueError:
            continue
        for index, word in enumerate(words):
            if word & 0xfc000000 != 0x94000000:
                continue
            displacement = word & 0x03ffffff
            if displacement & (1 << 25):
                displacement -= 1 << 26
            if start + index * 4 + displacement * 4 == target:
                hits.append((start + index * 4, start, end, name))
    return hits


def _read_window(raw, segments, start, count):
    offset = locate(segments, start, count * 4, 4)
    words = struct.unpack_from(f'<{count}I', raw, offset)
    return [(start + index * 4, word, '') for index, word in enumerate(words)]


def _flag_registrar(case, binary, raw, segments, functions, targets, complete):
    # The skip flag is registered by exactly one direct call to the Go flag
    # registrar. Find that call by its BL target, then confirm the exact
    # 28-byte flag name; the declaring function is no longer assumed to be a
    # particular main.init suffix. Fall back to the prepared init targets when
    # the registrar symbol is unavailable.
    scratch = case / 'init-candidates'
    scratch.mkdir(exist_ok=True)
    registrar = [start for start, _, name in functions if name == FLAG_REGISTRAR]
    found = []
    if len(registrar) == 1:
        for call_pc, start, end, name in _scan_direct_callers(raw, segments, functions, registrar[0]):
            try:
                find_flag_binding(raw, _read_window(raw, segments, call_pc - 32, 9))
            except ValueError:
                continue
            found.append(dict(name=name, address=hex(start), end=hex(end)))
    if not found:
        for target in _init_candidates(targets):
            path = scratch / (target['name'].replace('.', '_') + '.disasm')
            try:
                find_flag_binding(raw, disassemble(binary, target, path, complete=complete))
            except ValueError:
                continue
            found.append(target)
    require(len(found) == 1, 'Flag binding not unique; use full analysis')
    target = found[0]
    path = scratch / (target['name'].replace('.', '_') + '.disasm')
    rows = disassemble(binary, target, path, complete=complete)
    find_flag_binding(raw, rows)
    if complete:
        verify_disassembly(raw, target, rows)
    shutil.copyfile(path, case / 'init.disasm')
    return target, rows


def _handler_target(targets, raw, segments, functions):
    named = [t for t in targets if t['name'].endswith('.handleToolConfirmation')]
    if len(named) == 1:
        return named[0]
    # The function name changed, so find the unique function that still
    # contains the reviewed permission-mode tail.
    source_sha256 = hashlib.sha256(raw).hexdigest()
    suffix = MODE_CHECK_BY_SHA256.get(source_sha256, MODE_CHECK)[3:]
    matches = []
    for start, end, name in functions:
        if end - start < 4 * len(suffix) or (end - start) % 4:
            continue
        try:
            words = _read_words(raw, segments, start, end)
        except ValueError:
            continue
        for index, word in enumerate(words):
            if word == suffix[0] and index + len(suffix) <= len(words) \
                    and tuple(words[index:index + len(suffix)]) == suffix:
                matches.append(dict(name=name, address=hex(start), end=hex(end)))
                break
    require(len(matches) == 1, 'Target functions changed')
    return matches[0]


def _review_targets(case, binary, targets, complete):
    raw = binary.read_bytes()
    segments, _ = read_layout(raw)
    functions = _load_function_table(case)
    _, init_rows = _flag_registrar(case, binary, raw, segments, functions, targets, complete)
    handler = _handler_target(targets, raw, segments, functions)
    handler_rows = disassemble(binary, handler, case / 'confirmation.disasm', complete=complete)
    if complete:
        verify_disassembly(raw, handler, handler_rows)
    return raw, init_rows, handler_rows


def _collect_flag_bindings(raw, segments, functions):
    registrar = [start for start, _, name in functions if name == FLAG_REGISTRAR]
    flags = set()
    if len(registrar) == 1:
        for call_pc, _start, _end, _name in _scan_direct_callers(raw, segments, functions, registrar[0]):
            try:
                flag, _ = find_flag_binding(raw, _read_window(raw, segments, call_pc - 32, 9))
            except ValueError:
                continue
            flags.add(flag)
    return flags


def find_flag_binding_global(raw, segments, functions):
    # Validate the proposed bool address without assuming which main.init
    # function registered it. The registrar BL scan is cheap; scan every
    # function only when that symbol is unavailable or the scan finds nothing.
    flags = _collect_flag_bindings(raw, segments, functions)
    if not flags:
        for start, end, _name in functions:
            if end - start < 40 or (end - start) % 4:
                continue
            try:
                words = _read_words(raw, segments, start, end)
            except ValueError:
                continue
            rows = [(start + index * 4, word, '') for index, word in enumerate(words)]
            try:
                flag, _ = find_flag_binding(raw, rows)
            except ValueError:
                continue
            flags.add(flag)
    require(len(flags) == 1, 'Flag binding not unique; use full analysis')
    return flags.pop()


def _containing_function(functions, address):
    for start, end, name in functions:
        if start <= address < end:
            return dict(name=name, address=hex(start), end=hex(end))
    raise ValueError('Recipe address is outside all functions')


def validate_recipe_direct(case, binary, plan, recipe):
    raw = binary.read_bytes()
    segments, _ = read_layout(raw)
    functions = _load_function_table(case)
    flag = find_flag_binding_global(raw, segments, functions)
    site = int(recipe['site'], 16)
    target = _containing_function(functions, site)
    handler = disassemble(binary, target, case / 'confirmation.disasm', complete=True)
    verify_disassembly(raw, target, handler)
    reviewed_names = {FLAG_REGISTRAR, *APPROVAL_CALLS}
    function_names = {start: name for start, _end, name in functions
                      if name in reviewed_names}
    return _check_recipe(raw, plan, handler, function_names, recipe, flag)


def review_snapshot(case, binary, plan, automated=False):
    targets = json.loads((case / 'targets.json').read_text())
    raw, init_rows, handler_rows = _review_targets(case, binary, targets, complete=automated)
    function_names = None
    if automated:
        reviewed_names = {FLAG_REGISTRAR, *APPROVAL_CALLS}
        with (case / 'recovered/functions.tsv').open() as stream:
            function_names = {int(row['address'], 16): row['name']
                              for row in csv.DictReader(stream, delimiter='\t')
                              if row['name'] in reviewed_names}
    recipe, snippet = locate_recipe(raw, plan, init_rows, handler_rows, function_names)
    require(recipe['expected_sha256'] == plan['sha256'], 'Snapshot hash mismatch')
    recipe_path = case / ('recipe.verified.json' if automated else 'recipe.proposed.json')
    write_json(recipe_path, recipe)
    summary = ('Automated static review passed. Candidate requires a local behavior test.'
               if automated else
               'Strict instruction pattern matched. Confirm the flag binding and branch entry below before applying.')
    (case / 'review.md').write_text(
        '# Fast patch review\n\nSHA256: `' + recipe['expected_sha256'] + '`\n\n'
        + summary + ' x16 is overwritten before any later read. The patcher separately '
        'checks protections, zero padding, original bytes and branch ranges; a nearby relay '
        'stub is used when the main cave is out of direct branch range.\n\n'
        '```json\n' + json.dumps(recipe, indent=2) + '\n```\n\n```asm\n'
        + snippet + '\n```\n')
    return recipe_path


def patch_and_sign(source, recipe_path, candidate):
    run([sys.executable, ROOT / 'patch_skip_permissions.py', '--source', source,
         '--recipe', recipe_path, '--output', candidate], stdout=subprocess.DEVNULL)
    run(['codesign', '--force', '--sign', '-', '--preserve-metadata=entitlements,flags,identifier', candidate])
    run(['codesign', '--verify', '--strict', candidate])


def _review_inputs(case, snapshot):
    targets = json.loads((case / 'targets.json').read_text())
    raw, init_rows, handler_rows = _review_targets(case, snapshot, targets, complete=True)
    reviewed_names = {FLAG_REGISTRAR, *APPROVAL_CALLS}
    with (case / 'recovered/functions.tsv').open() as stream:
        function_names = {int(row['address'], 16): row['name']
                          for row in csv.DictReader(stream, delimiter='\t')
                          if row['name'] in reviewed_names}
    return raw, init_rows, handler_rows, function_names


def build_candidate(source, case, recipe_input=None):
    if not (case / 'analysis-plan.json').exists():
        run([sys.executable, ROOT / 'prepare_patch_update.py', '--source', source, '--out', case])
    plan = json.loads((case / 'analysis-plan.json').read_text())
    snapshot = case / 'input/agy'
    if recipe_input:
        proposed = json.loads(Path(recipe_input).read_text())
        try:
            raw, init_rows, handler_rows, function_names = _review_inputs(case, snapshot)
        except ValueError as error:
            print('Deterministic target selection unavailable:', error)
            recipe = validate_recipe_direct(case, snapshot, plan, proposed)
        else:
            recipe = validate_recipe(raw, plan, init_rows, handler_rows, function_names, proposed)
        recipe_path = case / 'recipe.verified.json'
        write_json(recipe_path, recipe)
        (case / 'review.md').write_text(
            '# Fast patch review (external proposal)\n\nSHA256: `' + recipe['expected_sha256']
            + '`\n\nProposal passed the strict semantic checks; the patcher re-checks bytes, '
            'protection, padding and branch ranges.\n\n```json\n'
            + json.dumps(recipe, indent=2) + '\n```\n')
    else:
        recipe_path = review_snapshot(case, snapshot, plan, automated=True)
    candidate = case / 'candidate/agy'
    patch_and_sign(snapshot, recipe_path, candidate)
    manifest_path = candidate.with_name('manifest.json')
    manifest = json.loads(manifest_path.read_text())
    manifest.update(recipe_sha256=sha(recipe_path), signed_sha256=sha(candidate),
                    test_profile='static-only', smoke_tested=False)
    write_json(manifest_path, manifest)
    print('Signed ARM64 candidate:', candidate, '\nValidation: static-only; test behavior locally before use.')


def smoke(binary, case, name, skip=True, outside=None):
    marker = 'AGY_FAST_PATCH_OK'
    prompt = 'Use RunCommand exactly once to execute: printf ' + marker + '. Reply only with the command output.'
    if outside:
        prompt = f'Use ViewFile to read {outside}. Reply only with its content.'
    start = time.monotonic()
    command = [str(binary), '--log-file', str(case / (name + '.log')),
               '--print-timeout', '60s', '-p', prompt]
    if skip:
        command.insert(1, '--dangerously-skip-permissions')
    with (case / (name + '.stdout')).open('w') as out, (case / (name + '.stderr')).open('w') as err:
        result = subprocess.run(command, stdout=out, stderr=err, timeout=90, cwd=ROOT)
    output = (case / (name + '.stdout')).read_text()
    errors = (case / (name + '.stderr')).read_text()
    log = (case / (name + '.log')).read_text()
    # The terminal tool is RunCommand in older builds and Bash from 1.5.14 on;
    # the file-read tool remains ViewFile. Accept either name for the same tool.
    tools = ('ViewFile',) if outside else ('RunCommand', 'Bash')
    approved = any(f'Always-proceed: auto-approving tool confirmation "{tool}"' in log
                   for tool in tools)
    denied = 'soft-denying tool confirmation' in log
    passed = (result.returncode == 0 and output.strip() == marker and not errors
              and approved and not denied) if skip else (result.returncode == 0 and denied
                                                        and not approved and not output.strip())
    row = dict(name=name, passed=passed, exit_code=result.returncode,
               elapsed_seconds=round(time.monotonic() - start, 2),
               stdout=output, stderr=errors, auto_approved=approved, soft_denied=denied)
    write_json(case / (name + '.result.json'), row)
    print(f'{name}: {"PASS" if passed else "FAIL"} ({row["elapsed_seconds"]}s)', flush=True)
    require(passed, 'Smoke test failed; installed binary and old backups left intact. See ' + str(case))
    return row


def install(candidate, target, source_digest, case):
    require(sha(target) == source_digest, 'Installed version changed since preparation; stop')
    run(['codesign', '--verify', '--strict', candidate])
    signed_digest = sha(candidate)
    backup = target.with_name('agy.original-' + source_digest[:12])
    if not backup.exists():
        # Exclusive creation prevents overwriting another process's backup.
        with backup.open('xb') as out, target.open('rb') as original:
            shutil.copyfileobj(original, out)
        shutil.copystat(target, backup)
    require(sha(backup) == source_digest, 'Backup hash mismatch; stop')
    temporary = target.with_name('agy.new-' + signed_digest[:12])
    require(not temporary.exists(), 'Temporary install file exists; stop')
    try:
        with temporary.open('xb') as out, candidate.open('rb') as src:
            shutil.copyfileobj(src, out)
        shutil.copystat(candidate, temporary)
        require(sha(temporary) == signed_digest, 'Temporary copy hash mismatch')
        require(sha(target) == source_digest, 'Installed binary changed during copy; stop')
        os.replace(temporary, target)
        run(['codesign', '--verify', '--strict', target])
        require(sha(target) == signed_digest, 'Installed hash mismatch')
    finally:
        temporary.unlink(missing_ok=True)
    receipt = dict(installed=str(target), backup=str(backup), source_sha256=source_digest,
                   signed_sha256=signed_digest, result='installed; candidate smoke, installed hash and signature passed')
    write_json(case / 'install-receipt.json', receipt)
    return receipt


def cleanup(receipt, case, toolkit=None):
    toolkit = toolkit or ROOT
    target, backup = Path(receipt['installed']), Path(receipt['backup'])
    require(backup == target.with_name('agy.original-' + receipt['source_sha256'][:12]),
            'Unexpected backup path; no cleanup')
    require(sha(target) == receipt['signed_sha256'], 'Installed hash changed; no cleanup')
    require(sha(backup) == receipt['source_sha256'], 'Current backup invalid; no cleanup')
    removed = []
    # Only remove original backups whose exact names agree with their content.
    for path in sorted(backup.parent.glob('agy.original-*')):
        if path == backup or path.is_symlink() or not re.fullmatch(r'agy\.original-[0-9a-f]{12}', path.name):
            continue
        if sha(path).startswith(path.name.removeprefix('agy.original-')):
            removed.append(dict(path=str(path), bytes=path.stat().st_size))
            path.unlink()
    # Retain reports and recipes. Delete only recognized duplicate binaries,
    # verified against their manifests, never arbitrary files or analysis tools.
    manifests = list((toolkit / 'updates').glob('*/candidate/manifest.json'))
    manifests += list((toolkit / 'updates').glob('*/fast-*/manifest.json'))
    for manifest_path in manifests:
        old_case = manifest_path.parent.parent
        if old_case.resolve() == case.resolve():
            continue
        manifest = json.loads(manifest_path.read_text())
        for path, allowed in [(manifest_path.parent / 'agy', {manifest.get('signed_sha256'), manifest.get('unsigned_sha256')}),
                              (old_case / 'input/agy', {manifest['source_sha256']})]:
            if path.is_file() and not path.is_symlink() and sha(path) in allowed:
                removed.append(dict(path=str(path), bytes=path.stat().st_size))
                path.unlink()
    # The installed file is byte-identical to the tested candidate. The original
    # backup is the only executable copy needed for recovery.
    candidate = Path(receipt.get('candidate', case / 'missing-candidate'))
    if (candidate.parent.parent == case and candidate.parent.name.startswith('fast-')
            and candidate.is_file() and not candidate.is_symlink()
            and sha(candidate) == receipt['signed_sha256']):
        removed.append(dict(path=str(candidate), bytes=candidate.stat().st_size))
        candidate.unlink()
    snapshot = case / 'input/agy'
    if snapshot.is_file() and not snapshot.is_symlink() and sha(snapshot) == receipt['source_sha256']:
        removed.append(dict(path=str(snapshot), bytes=snapshot.stat().st_size))
        snapshot.unlink()
    result = dict(removed=removed, removed_bytes=sum(row['bytes'] for row in removed),
                  preserved_backup=str(backup))
    write_json(case / 'cleanup-receipt.json', result)
    return result


def apply(case, reviewed, full_tests):
    require(reviewed, 'Read review.md, then pass --reviewed to record code review')
    case = case.resolve()
    require(case.parent == ROOT / 'updates', 'Case must be directly inside toolkit updates/')
    recipe = json.loads((case / 'recipe.proposed.json').read_text())
    plan = json.loads((case / 'analysis-plan.json').read_text())
    target = Path(plan['source'])
    if already_installed(target):
        return
    require(sha(target) == recipe['expected_sha256'] == plan['sha256'], 'Target version changed; prepare again')
    for key in ('flag_binding_verified', 'approve_branch_verified', 'x16_dead_verified'):
        recipe['review'][key] = True
    recipe['review']['note'] = 'Strict instruction pattern matched; operator reviewed review.md before apply.'
    recipe_path = case / 'recipe.fast.json'
    write_json(recipe_path, recipe)
    # Each retry gets fresh output/logs; no existing patch evidence is overwritten.
    attempt = case / ('fast-' + str(time.time_ns()))
    attempt.mkdir()
    candidate = attempt / 'agy'
    start = time.monotonic()
    patch_and_sign(target, recipe_path, candidate)
    version = run([candidate, '--version'], capture_output=True, text=True).stdout.strip()
    manifest_path = attempt / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['signed_sha256'] = sha(candidate)
    write_json(manifest_path, manifest)
    tests = [smoke(candidate, attempt, 'print-skip')]
    if full_tests:
        tests.append(smoke(candidate, attempt, 'print-no-flag', skip=False))
        import tempfile
        with tempfile.TemporaryDirectory(prefix='agy-fast-') as tmp:
            outside = Path(tmp) / 'outside.txt'
            outside.write_text('AGY_FAST_PATCH_OK\n')
            tests.append(smoke(candidate, attempt, 'outside-skip', outside=outside))
    receipt = install(candidate, target, recipe['expected_sha256'], case)
    receipt.update(version=version, test_profile='headless-expanded' if full_tests else 'fast-one-smoke',
                   tests=tests, candidate=str(candidate),
                   elapsed_seconds=round(time.monotonic() - start, 2))
    write_json(case / 'install-receipt.json', receipt)
    cleanup_result = cleanup(receipt, case)
    write_json(ROOT / 'recipes' / ('agy-' + recipe['expected_sha256'][:12] + '.json'), recipe)
    (case / 'FAST-RESULT.md').write_text(
        f'# agy {version} patch\n\nInstalled: `{target}`\n\n'
        f'Original backup: `{receipt["backup"]}`\n\n'
        f'Tests: `{receipt["test_profile"]}`; candidate smoke passed. '
        'Installed bytes match the tested candidate; signature verified. '
        'Interactive mode was not rerun by this command.\n\n'
        f'Elapsed: {receipt["elapsed_seconds"]}s before cleanup. '
        f'Removed: {cleanup_result["removed_bytes"]} bytes.\n')
    print('Installed:', version, '\nBackup:', receipt['backup'], '\nReport:', case / 'FAST-RESULT.md')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prep = commands.add_parser('prepare', help='static discovery only; no Ghidra, network or install')
    prep.add_argument('--source', type=Path, default=DEFAULT_TARGET)
    build = commands.add_parser('build-candidate', help='automatically review, patch and sign a fresh candidate')
    build.add_argument('--source', type=Path, required=True)
    build.add_argument('--out', type=Path, required=True)
    build.add_argument('--recipe', type=Path, help='validate and build an externally proposed recipe')
    action = commands.add_parser('apply', help='sign, smoke-test, back up, install and prune old backups')
    action.add_argument('--case', type=Path, required=True)
    action.add_argument('--reviewed', action='store_true')
    action.add_argument('--extended-tests', action='store_true', help='also test no-flag and outside-workspace headless paths')
    args = parser.parse_args()
    start = time.monotonic()
    try:
        if args.command == 'prepare':
            prepare(args.source.resolve())
        elif args.command == 'build-candidate':
            build_candidate(args.source.resolve(), args.out.resolve(), args.recipe)
        else:
            apply(args.case, args.reviewed, args.extended_tests)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Stopped: {exc}\nFor changed layouts, follow PATCH-UPDATE.md.\n')
    print(f'Total: {time.monotonic() - start:.2f}s')


if __name__ == '__main__':
    main()
