# clam-reportdiff

Compare two [Clam](https://github.com/seahorn/clam) analysis runs on the same C
program and explain any assertion whose result changed between them (typically
`OK → FAIL` after a Clam / LLVM upgrade).

Given two Clam builds (e.g. Clam 14 vs Clam 15), the tools here:

1. Turn each Clam run into a per-assertion JSON report.
2. Diff the two reports and classify assertions as regressed / fixed /
   unchanged / unmatched.
3. For each regression, produce a deterministic "facts lost" diff plus a
   self-contained bundle an LLM can read to narrate the root cause.

Python 3 standard library only — no third-party runtime dependencies.

## Quick start

```bash
python3 compare_clam_versions.py \
  --old-clam /path/to/clam14/install-release/bin/clam.py \
  --new-clam /path/to/clam15/install-release/bin/clam.py \
  --old-env  CLANG=/opt/homebrew/opt/llvm@14/bin/clang-14 \
  --old-env  CLANGPP=/opt/homebrew/opt/llvm@14/bin/clang++ \
  --outdir   ./out \
  -- -O0 --crab-inter --crab-track=sing-mem --crab-dom=int \
     --crab-check=assert /path/to/test.c
```

Exit code is `1` when there is at least one regression, else `0`.

## Documentation

Full setup, usage, JSON schema, and interpretation notes live in
**[clam_compare_guide.md](./clam_compare_guide.md)**.

## Tools

| Script | Role |
|--------|------|
| `crab_llm_json.py`         | JSON schema definition, invariant projector, shared helpers |
| `ocrab_to_json.py`         | Convert a frozen Clam's `--ocrab` text output to JSON |
| `compare_results.py`       | Diff two JSON reports by assertion id |
| `explain_regression.py`    | Per-regression facts-lost diff + LLM bundle |
| `compare_clam_versions.py` | One-command driver — start here |

## Development

```bash
pip install -e '.[dev]'
pytest
```

## License

MIT — see [LICENSE](./LICENSE).
