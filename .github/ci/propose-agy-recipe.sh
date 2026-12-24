#!/usr/bin/env bash
set -euo pipefail

case_dir="$RUNNER_TEMP/agy-candidate"
proposal="$case_dir/recipe.proposed.json"
log="${1:-$RUNNER_TEMP/agy-candidate.log}"

if [[ ! -f "$case_dir/analysis-plan.json" || ! -f "$case_dir/input/agy" ]]; then
  echo "No prepared case to analyze; skipping the proposal." >&2
  exit 1
fi

cp "$log" "$case_dir/failure.log" 2>/dev/null || true

python3 "$(dirname -- "${BASH_SOURCE[0]}")/extract-agy-context.py" "$case_dir"

IFS= read -r -d '' prompt <<'PROMPT' || true
You are assisting the maintainer's automated release pipeline for agy
(Google Antigravity CLI, macOS ARM64). agy documents an opt-in operator flag,
--dangerously-skip-permissions. When the operator passes that flag, routine
tool confirmations (RunCommand, ViewFile, etc.) take the binary's existing
pre-approved branch instead of prompting. Upstream 1.6.2 has a regression:
the flag is still registered and the approved branch still exists, but the
permission-mode compare no longer reads the flag's settings field. This
pipeline repairs that wiring: with the flag absent nothing changes; with the
flag present the confirmation routine follows its existing approved path.

Your part is strictly offline disassembly analysis. Read these files in the
current directory:
- analysis-plan.json (source SHA-256, target functions, padding_candidates)
- targets.json (recovered target function address ranges)
- agy-context.txt (llvm-objdump excerpts; the confirmation handler may be absent)
- init.disasm (flag-registrar init disassembly)
- recovered/functions.tsv (Go function table: address, end, size, name)
- failure.log (why the deterministic locator stopped)
confirmation.disasm is only written after the confirmation handler is located;
in this case it may be missing. That is expected: locate the handler yourself
using the procedure below. Use shell tools (grep, llvm-objdump) on input/agy
as needed.

Output exactly one JSON object inside a fenced ```json block, with these keys:
  expected_sha256, site, resume, approve, flag, cave, original_hex
Add "relay" only when the direct trampoline does not fit in ±128 MiB:
  expected_sha256, site, resume, approve, flag, cave, relay, original_hex

Derivation procedure:
1. expected_sha256: copy analysis-plan.json -> sha256.
2. cave: pick an address from analysis-plan.json -> padding_candidates with
   available_bytes >= 24. If site cannot branch directly to cave (±128 MiB),
   or the trampoline at cave cannot branch directly to approve/resume, choose
   cave with available_bytes >= 40 and add relay: another padding_candidates
   entry (different from cave, available_bytes >= 12) within ±128 MiB of site.
3. flag: in init.disasm find the single flag-registration window. It contains
   a write of the constant 28 (the flag-name length, e.g. mov w4, #0x1c) into
   x4, an adrp/add pair loading the flag global (x2), an adrp/add pair loading
   the 28-byte name string (x3), and a BL to the flag registrar
   (google3/base/go/flag.(*FlagSet).declareFlag). The flag value is the address
   of the bool global loaded by the x2 adrp/add pair (not the string address).
4. Locate the confirmation handler (the name may have changed):
     grep -iE 'confirmation|permission|approval' recovered/functions.tsv
   For each candidate range disassemble with:
     /opt/homebrew/opt/llvm/bin/llvm-objdump --disassemble --disassemble-zeroes \
       --start-address=<address> --stop-address=<end> input/agy
   Pick the function that contains the permission-mode compare: an LDR from
   the settings struct (for example LDR x3,[x0] or LDR x4,[x3]) followed by
   field compares and a branch to an approved path.
5. site: address of that first instruction of the permission-mode compare
   (the LDR that loads the settings struct).
6. resume: site + 4.
7. approve: address on the auto-approve path that returns "approved" after the
   permission-mode compare (the branch target of the permission-mode check).
8. original_hex: the four little-endian bytes at site as 8 hex digits without
   0x (e.g. f9400003).

Addresses are hex strings such as "0x1030f3038".
If you cannot determine a value with confidence, output exactly:
{"error": "<short description of what you could not determine>"}
Do not guess. Do not modify any file.
Output only one fenced ```json block.
PROMPT

raw="$(env -u GITHUB_TOKEN -u OPENCODE_CONSOLE_TOKEN \
  opencode run --pure --dir "$case_dir" -m opencode/deepseek-v4.1-flash-free \
  "$prompt" 2>"$case_dir/proposal.stderr.txt")" || {
  echo "opencode did not return a proposal." >&2
  exit 1
}
printf '%s\n' "$raw" > "$case_dir/proposal.raw.txt"

python3 - "$raw" "$proposal" <<'PY'
import json
import re
import sys

text, out = sys.argv[1], sys.argv[2]
blocks = re.findall(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.S)
candidate = blocks[-1] if blocks else text
start, end = candidate.find('{'), candidate.rfind('}')
if start < 0 or end < start:
    raise SystemExit('No JSON object in the model response.')
try:
    obj = json.loads(candidate[start:end + 1])
except json.JSONDecodeError as error:
    raise SystemExit(f'Invalid JSON: {error}')
if 'error' in obj:
    raise SystemExit('Model declined: ' + str(obj['error']))
required = {'expected_sha256', 'site', 'resume', 'approve', 'flag', 'cave', 'original_hex'}
missing = required - obj.keys()
if missing:
    raise SystemExit('Missing keys: ' + ', '.join(sorted(missing)))
with open(out, 'w') as stream:
    json.dump(obj, stream, indent=2)
    stream.write('\n')
PY

echo "Wrote $proposal"
