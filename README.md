# agy skip-permissions patch

**For the next update, start with** `python3 fast_patch_update.py prepare`. Read the generated `review.md`, then run `python3 fast_patch_update.py apply --case updates/<hash> --reviewed`. The default apply run performs one headless skip-flag smoke test; add `--extended-tests` for the no-flag and outside-workspace checks. Apply also signs, backs up, installs, verifies, and prunes older tool-created originals in one pass. `prepare` is static and does not run Ghidra or use the network. If static discovery cannot locate the targets, follow the full analysis in the [patch update guide](PATCH-UPDATE.md).

The currently installed `~/.local/bin/agy` reports **1.5.20** (file timestamp 2026-11-30). No local update case records that build; the newest retained case is 1.5.14. The tool-created original is `agy.original-e8c2959bf474` (1.5.14), while `agy.backup-*` files are manual copies (1.5.14 and 1.5.18). `fast_patch_update.py apply` keeps the prepared version's original as `agy.original-<hash>` and prunes older tool-created originals. Retained install records, candidates, and review artifacts are under `updates/`.

## Automated release workflow

The [agy update workflow](.github/workflows/agy-update.yml) runs on the default branch and builds release assets when the official manifest reports a new version:

- It downloads the macOS ARM64 archive, verifies the manifest SHA-512, runs the offline tests, and calls `build-candidate`.
- Target discovery scans every direct `BL` to the Go flag registrar (`declareFlag`) and confirms the exact 28-byte `dangerously-skip-permissions` binding. The confirmation handler is found by name or by its unique permission-mode semantics tail.
- If structural discovery or the strict pattern check fails, CI generates a bounded `llvm-objdump` context (`agy-context.txt`) and asks the free opencode model for a recipe. `build-candidate --recipe` validates that proposal directly against the strict semantic checks before patching and signing.
- Releases are static-only: the workflow verifies the ad hoc signature and file hashes but does not run a live agy or LLM smoke test. Test behavior locally before relying on a build.

See the [patch update guide](PATCH-UPDATE.md) for the exact commands, recipe fields, and failure diagnostics.

## Historical records

The initial analysis below documents **1.2.14**, and its original binary backup has been removed. Later patches are recorded per version in `updates/<hash>/`:

- **1.5.14** is the newest retained case (`updates/e8c2959bf474/FAST-RESULT.md`). Cases for 1.5.0, 1.5.3, 1.5.4, and 1.5.5 are also retained.
- **1.3.0** passed interactive and print mode tests, a read outside the workspace, and a control test without the flag. See `updates/0e895226cb31/README.md`.
- **1.4.2** has a retained fast result at `updates/74935642426b/FAST-RESULT.md`; 1.4.9, 1.4.10, and 1.4.12 cases are also present.
- Records for 1.2.17 and 1.2.16 are in `updates/132ef8e1c0cb/` and `updates/7dca095cfc1d/`.

These records, along with `recovered/`, `patched/`, `verification/`, and `tools/`, are local artifacts excluded from Git by `.gitignore`; the paths exist only in a workspace that contains them.

The initial analysis of the then-installed `/Users/scott/.local/bin/agy` recovered a function index, partial CLI pseudocode, and embedded documents and examples. The results cover only part of the executable and do not form a buildable Go project.

The skip-permissions patch for 1.2.14 passed interactive and print mode tests. See `patched/README.md`.

## Local storage and retained files

Approximate sizes as of 2026-11-30:

| Retained item | Approximate size | Purpose |
| --- | --- | --- |
| `tools/ghidra_12.1.4_PUBLIC` | 887 MB | Ghidra with a native ARM64 decompiler for analyzing future versions |
| `tools/projects` | 298 MB | Original 1.2.14 Ghidra project with recovered function labels |
| `updates` | 2.6 GB | Update cases, candidates, and historical analysis and verification records |
| `recovered` | 26 MB | Function indexes, pseudocode, and embedded documents |
| `verification` | 224 KB | Test logs, results, and workflow test summaries |
| `patched` | 12 KB | Historical report and installation details for 1.2.14 |

For a smaller backup, move Ghidra and the main project out of this directory. New update cases create their own Ghidra project under `updates/<hash>/projects`; the retained original project is `tools/projects/agy.gpr`.

## Executable (1.2.14 analysis)

These values describe the 1.2.14 original used for the initial decompilation, not the currently installed build.

- Format is Mach-O 64-bit for Apple Silicon (ARM64).
- Size is 187,281,024 bytes.
- SHA-256 is `a33fdf084ecd199df00694f35a243200a3efacb1f4f3adf04ca19d76f7f714c4`.
- The binary reports Go build info `go1.28-20260721-RC03 cl/951519500 +3ebc191975 X:fieldtrack,boringcrypto,simd,mapsplitgroup`. This string comes directly from the executable and does not identify a public Go release.
- The analysis ran without executing agy or modifying the original binary.

## Analysis output (1.2.14)

These outputs live under `recovered/`, which is excluded from Git; the paths below are relative to the workspace root.

| Output | Contents |
| --- | --- |
| `recovered/decompiled/0x102696e10_main_main.c` | Decompiled C-like pseudocode for `main.main` |
| `recovered/decompiled/index.tsv` | Addresses, original Go names, and pseudocode files for 335 functions |
| `recovered/functions.tsv` | Addresses and lengths for 151,297 Go functions |
| `recovered/app_functions.tsv` | 5,285 functions under `main` and `third_party/jetski/cli` |
| `recovered/source_files.txt` | 6,237 original source paths recovered as names |
| `recovered/app_source_files.txt` | 384 CLI source paths |
| `recovered/embedded_manifest.json` | Source offsets, lengths, SHA-256 hashes, and descriptors for 305 files |
| `recovered/validation.json` | Output counts and parsing exceptions in the original lexer XML |
| `recovered/metadata.json` | Mach-O sections, Go build info, and SHA-256 |

Decompilation covers `main.*`, `cli/entrypoints`, `cli/printmode`, `cli/modelresolver`, and `cli/remotecontrol`. It includes functions for MCP add/remove/list, daemon start/stop/status, CLI settings, model backend selection, headless execution, and remote control. The other modules are indexed and only partially decompiled.

Ghidra produced about 1.85 MB of pseudocode across 335 functions. The Go function index supplied names for 3,235 unnamed direct calls in the pseudocode.

## Embedded content (1.2.14)

The 27 documents and example files in `recovered/embedded/assets` include the following groups.

- `assets/external/skills/agy-customizations` covers hooks, JSON settings, MCP, plugins, rules, and skills.
- `assets/external/skills/antigravity_guide` documents the app, CLI, IDE, and SDK.
- `assets/external/skills/ui-extension` contains UI extension documentation and examples in `main.mjs`, `app.js`, HTML, CSS, and JSON.
- `assets/shared/skills` includes documentation for automation, generative_ui, and plugins.

The extraction also recovered 278 syntax highlighting lexer files under `embedded/*.xml`.

Extraction used the paths, pointers, lengths, and content structure in adjacent Go embed descriptors. The original 16-byte build hash does not match the standard Go SHA-256 prefix, so the original build hash remains unverified. Each output has a separate SHA-256 and was compared with the corresponding byte range in the original executable. The JSON examples parse successfully. A strict XML parser rejects some original lexer files because they contain duplicate attributes. The validation record lists those cases, and the extracted bytes are preserved as found.

## Limitations

The pseudocode may misrepresent types, arguments, Go multiple return values, and stack growth. Some functions contain Ghidra markers such as `BADSPACEBASE` and `undefined`. Check the original instructions when interpreting the pseudocode. The embedded JS, HTML, CSS, and documentation are direct extracts.

## Reproduce the extraction

The current flow creates a per-version case and a matching `analyze.sh`:

```sh
python3 fast_patch_update.py prepare --source /path/to/agy
# or: python3 prepare_patch_update.py --source /path/to/agy --out updates/<hash>
updates/<hash>/analyze.sh
```

`prepare_patch_update.py` extracts the function table with `extract_agy.py` and invokes the retained Ghidra installation with `ExportAgy.java <case> <name-regex> recovered/analysis`. The decompiled functions are written to `updates/<hash>/recovered/analysis/`; the log is `updates/<hash>/ghidra.log`.

For the original 1.2.14 raw extraction, the lower-level commands are:

```sh
python3 extract_agy.py
python3 extract_embedded.py
```

The retained 1.2.14 Ghidra project is `tools/projects/agy.gpr`; its analysis log is `tools/ghidra-analysis.log`.

## Release usage

Close all agy sessions, then run the following in a writable directory. The release also provides `SHA256SUMS`, `manifest.json`, `recipe.verified.json`, and `review.md`.

```sh
base=https://github.com/scott1991/agy-permission-patch/releases/latest/download &&
curl -fsSL -o agy-darwin-arm64.tar.gz "$base/agy-darwin-arm64.tar.gz" &&
curl -fsSL -o SHA256SUMS "$base/SHA256SUMS" &&
grep ' agy-darwin-arm64.tar.gz$' SHA256SUMS | shasum -a 256 -c - &&
tar -xzf agy-darwin-arm64.tar.gz &&
codesign --verify --strict ./agy &&
cp -p ~/.local/bin/agy ~/.local/bin/agy.backup-$(date +%Y%m%d-%H%M%S) &&
install -m 755 ./agy ~/.local/bin/agy &&
~/.local/bin/agy --help
```
