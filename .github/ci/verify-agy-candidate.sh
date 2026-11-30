#!/usr/bin/env bash
set -euo pipefail

case_dir="$RUNNER_TEMP/agy-candidate"
candidate_log="$RUNNER_TEMP/agy-candidate.log"

if python3 fast_patch_update.py build-candidate \
    --source "$RUNNER_TEMP/upstream-agy" --out "$case_dir" \
    2>&1 | tee "$candidate_log"; then
  exit 0
fi

failure=other
structural_failure=false
pattern_failure=false
for marker in \
  'Flag binding not unique' \
  'No main.init candidates' \
  'Target functions changed'; do
  if grep -Fq "$marker" "$candidate_log"; then
    structural_failure=true
  fi
done

for marker in \
  'Permission-mode pattern changed or ambiguous' \
  'Permission-mode prologue changed' \
  'Permission-mode site is not a block entry' \
  'Auto-approve path changed' \
  'Auto-approve calls changed'; do
  if grep -Fq "$marker" "$candidate_log"; then
    pattern_failure=true
  fi
done

if [[ "$pattern_failure" == true ]]; then
  failure=strict_pattern
fi
if [[ "$structural_failure" == true ]]; then
  failure=target_selection
fi

if [[ "$structural_failure" == true || "$pattern_failure" == true ]]; then
  # Both classes get a lightweight proposal: agy-context.txt supplies
  # llvm-objdump excerpts around the prepared target ranges, so a structural
  # miss no longer forces full analysis before the strict validator runs.
  if bash .github/ci/propose-agy-recipe.sh "$candidate_log"; then
    if python3 fast_patch_update.py build-candidate \
        --source "$RUNNER_TEMP/upstream-agy" --out "$case_dir" \
        --recipe "$case_dir/recipe.proposed.json" \
        2>&1 | tee -a "$candidate_log"; then
      exit 0
    fi
    failure=llm_recipe_rejected
  elif [[ "$pattern_failure" == true ]]; then
    failure=llm_no_proposal
  fi
fi

printf 'candidate_failure=%s\n' "$failure" >> "$GITHUB_OUTPUT"
exit 1
