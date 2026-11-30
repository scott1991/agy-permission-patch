#!/usr/bin/env python3
import csv
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REGISTRAR = 'google3/base/go/flag.(*FlagSet).declareFlag'
OBJDUMP = Path('/opt/homebrew/opt/llvm/bin/llvm-objdump')


def objdump_lines(objdump, binary, start, end):
    result = subprocess.run(
        [str(objdump), '--disassemble', '--disassemble-zeroes',
         '--start-address=' + start, '--stop-address=' + end, str(binary)],
        capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode == 0 else []


def registrar_bl(line, registrar):
    match = re.search(r'\bbl\s+0x([0-9a-f]+)', line)
    return bool(match) and int(match.group(1), 16) in registrar


def excerpt(lines, registrar, full=False):
    if full or len(lines) <= 240:
        return lines[:600]
    hits = [i for i, line in enumerate(lines)
            if re.search(r'#0x1c(?![0-9a-f])', line, re.IGNORECASE)]
    if not hits:
        hits = [i for i, line in enumerate(lines) if registrar_bl(line, registrar)]
    if not hits:
        return lines[:80]
    spans = []
    for hit in hits[:4]:
        low, high = max(0, hit - 30), min(len(lines), hit + 31)
        if spans and low <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], high))
        else:
            spans.append((low, high))
    return [line for low, high in spans for line in lines[low:high]][:240]


def main():
    case = Path(sys.argv[1])
    targets = json.loads((case / 'targets.json').read_text())
    plan = json.loads((case / 'analysis-plan.json').read_text())
    with (case / 'recovered/functions.tsv').open() as stream:
        rows = list(csv.DictReader(stream, delimiter='\t'))
    registrar = {int(row['address'], 16) for row in rows if row['name'] == REGISTRAR}
    objdump = OBJDUMP if OBJDUMP.exists() else Path(shutil.which('llvm-objdump') or 'llvm-objdump')

    out = ['source_sha256=' + plan['sha256'], 'binary=input/agy']
    if registrar:
        out.append('registrar=%s@%s' % (REGISTRAR, hex(min(registrar))))
    for target in targets:
        name = target['name']
        if not (name.startswith('main.init')
                or name.endswith('.handleToolConfirmation')
                or name.endswith('.MaybeLaunchCLI')):
            continue
        lines = objdump_lines(objdump, case / 'input/agy', target['address'], target['end'])
        out.append('### ' + name)
        full = not name.startswith('main.init')
        out.extend(excerpt(lines, registrar, full=full))
    (case / 'agy-context.txt').write_text('\n'.join(out) + '\n')


if __name__ == '__main__':
    main()
