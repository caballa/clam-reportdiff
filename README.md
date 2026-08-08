# clam-reportdiff

Compare two [Clam](https://github.com/seahorn/clam) analysis runs on the same C
program and explain any assertion whose result changed between them (typically
`OK → FAIL` after a Clam / LLVM upgrade).

Given two Clam builds (e.g. Clam 14 vs Clam 15), the tools here:

1. **Establish program identity first** — compare the two CrabIR programs with
   invariants stripped and region ids canonicalized. If they differ, the
   analysis is not at fault and the translation is; that is a soundness bug,
   not a precision regression, and every invariant difference below it is
   downstream noise.
2. Turn each Clam run into a per-assertion JSON report, both sides using the
   same producer so their abstract-state syntaxes are comparable.
3. Diff the two reports and classify assertions as regressed / fixed /
   unchanged / unmatched.
4. For each regression, produce a deterministic "facts lost" diff — with
   region renaming filtered out and causal claims gated on the constraint's
   operands — plus a self-contained bundle an LLM can read.

Python 3 standard library only — no third-party runtime dependencies.

## Quick start

```bash
pip install .
```

installs a `clam-reportdiff` command:

```bash
clam-reportdiff \
  --old-clam /path/to/clam14/install-release/bin/clam.py \
  --new-clam /path/to/clam15/install-release/bin/clam.py \
  --old-env  CLANG=/opt/homebrew/opt/llvm@14/bin/clang-14 \
  --old-env  CLANGPP=/opt/homebrew/opt/llvm@14/bin/clang++ \
  --outdir   ./out \
  -- -O0 --crab-inter --crab-track=sing-mem --crab-dom=int \
     --crab-check=assert /path/to/test.c
```

Without installing, run the driver from a checkout instead — same arguments:

```bash
python3 clam_reportdiff.py --old-clam ... --new-clam ... -- ...
```

Exit codes: **0** no regressions, **1** regressions found, **2** the tool itself
failed, **3** a Clam invocation hit `--timeout` (so CI can tell "found a
regression" from "could not run" from "ran out of time").

### Useful flags

| Flag | What |
|------|------|
| `--timeout SECS`                    | Bound each Clam invocation, killing its whole process group. `timed out` is reported as its own outcome, and batch mode continues to the next program instead of losing the run |
| `--producer {auto,ocrab,ojson-llm}` | How each report is produced. `auto` picks the *lowest common* producer across the two sides — never compares an `--ocrab` report against an `--ojson-llm` one, whose syntax cannot express region cells |
| `--source FILE` / `--lit-dir DIR`   | Batch mode: analyze many programs, then group regressions by root-cause signature ("1 distinct root cause across 4 tests") |
| `--from-lit-run FILE`               | Take the shared Clam args from the test's own `// RUN:` line instead of transcribing them by hand |
| `--no-program-diff`                 | Skip the phase-0 program-identity check |

## Documentation

Full setup, usage, JSON schema, and interpretation notes live in
**[clam_compare_guide.md](./clam_compare_guide.md)**.

## Tools

| Script | Role |
|--------|------|
| `crab_llm_json.py`         | JSON schema definition, invariant projector, region canonicalization, operand closure |
| `ocrab_to_json.py`         | Convert a frozen Clam's `--ocrab` text output to JSON |
| `crabir_program.py`        | Phase 0: are the two runs analyzing the same program? |
| `compare_results.py`       | Diff two JSON reports by assertion id |
| `explain_regression.py`    | Per-regression facts-lost diff + LLM bundle |
| `clam_reportdiff.py`       | One-command driver — start here |

## Development

```bash
pip install -e '.[dev]'
pytest
```

## License

MIT — see [LICENSE](./LICENSE).
