# clam-compare — setup & usage guide

Tooling to **compare two Clam binaries on the same C program** and explain any
assertion that used to be proven but now fails (or vice-versa). The canonical
use case: an assertion passes with Clam built on LLVM 14 but fails with Clam
built on LLVM 15 — find *which* assertion, and *why*.

It answers three questions:

1. **Machine-readable results** — turn Clam's analysis output into a compact,
   per-assertion JSON that is easy for tools/LLMs to parse.
2. **Regression detection** — diff two runs and report assertions whose status
   changed (proven → failing).
3. **Root-cause** — for each regression, produce a deterministic diff of the
   abstract facts that were lost, plus a self-contained "bundle" an LLM can read
   to narrate the underlying reason.

---

## Background: comparing a frozen Clam against a newer one

The typical setup has **two separate Clam checkouts/versions**:

- An **older, frozen Clam** (built on an older LLVM, e.g. LLVM 14). Its source is
  not changed, so it will never gain new output options. It can only produce the
  annotated CrabIR text via `--ocrab`.
- A **newer Clam** (e.g. LLVM 15) that is under active development and carries
  the native `--ojson-llm` option (see below).

To compare them, both sides must speak the **same JSON schema**:

- The newer Clam writes it directly with `--ojson-llm`.
- The frozen Clam's `--ocrab` text is converted to that schema by
  `ocrab_to_json.py` (a bridge that parses printed text — kept deliberately
  simple; prefer the native option whenever a Clam has it).

`clam_reportdiff.py` hides this: it probes each `clam.py` and picks the
right path automatically.

### The native `--ojson-llm` option (newer Clam)

`clam.py … prog.c --ojson-llm=FILE` writes one JSON record per assertion:
`id`, source location, constraint, `OK/FAIL` with safe/error/warning counts, the
abstract state at the **entry and exit** of the assertion's block, and the
**variables-of-influence**. The variables-of-influence are read straight from
the analysis' `discrete_domain` via its C++ API (no text parsing), and the voi
analysis is run automatically when `--ojson-llm` is set. It requires
`--crab-inter` (voi needs the inter-procedural analysis). Unlike the aggregate
`--ojson` (total check counts + block invariants), this is the per-assertion,
diff-ready view. If your Clam does not have this option, the `--ocrab` bridge
covers it.

### Matching clang per Clam version (important)

Each Clam frontend must be driven with a **matching clang**. An older Clam
(LLVM 14) cannot read opaque-pointer bitcode emitted by a newer system clang and
will fail with `Opaque pointers are only supported in -opaque-pointers mode`.
`clam.py` honors `CLANG` / `CLANGPP` env vars; point the older Clam at its own
clang, e.g. `CLANG=/opt/homebrew/opt/llvm@14/bin/clang-14`
`CLANGPP=/opt/homebrew/opt/llvm@14/bin/clang++`. The driver passes these
per-version via `--old-env` / `--new-env`.

---

## Populating the repo

Copy these files from the Clam source tree (`clam/scripts/`) into this repo:

| File | Role |
|------|------|
| `crab_llm_json.py`        | Schema definition, the invariant projector, and shared helpers. **Single source of truth for the JSON format.** |
| `ocrab_to_json.py`        | Converts a Clam `--ocrab` (`.crabir`) text file into the JSON format. Used for **frozen** Clam versions that lack the native `--ojson-llm` option (e.g. Clam 14). |
| `compare_results.py`      | Diffs two JSON reports by assertion id; classifies regressed / fixed / unchanged / unmatched. |
| `explain_regression.py`   | For each regression: deterministic "facts lost" diff **and** an LLM-consumable bundle. |
| `clam_reportdiff.py`      | One-command driver: runs both Clam versions, obtains JSON from each, compares, explains. Start here. |

Suggested layout (name the repo's landing doc yourself):

```
clam-compare/
├── clam_compare_guide.md     # this file
├── CLAM_IMPROVEMENTS.md      # asks for Clam to make debugging more deterministic
├── crab_llm_json.py
├── ocrab_to_json.py
├── compare_results.py
├── explain_regression.py
└── clam_reportdiff.py
```

No third-party dependencies — Python 3 standard library only.

---

## Prerequisites

- Two built Clam trees, each with a working `clam.py` (e.g.
  `.../clam14/install-release/bin/clam.py` and
  `.../clam15/install-release/bin/clam.py`).
- Each Clam must be driven with a **matching clang**. Older Clam (LLVM 14)
  cannot read opaque-pointer bitcode from a newer system clang; point it at the
  right compiler with the `CLANG` / `CLANGPP` env vars (see below).
- Use `--crab-inter` in the shared options: variables-of-influence require the
  inter-procedural analysis.

### How each side's JSON is obtained (auto-selected)

The driver probes each `clam.py` for the `--ojson-llm` option:

- **supports `--ojson-llm`** (Clam 15+): used directly — native, no text parsing.
- **otherwise** (frozen Clam 14, only `--ocrab`): the driver adds
  `--ocrab --crab-print-invariants=true --crab-print-voi=true` and converts the
  resulting `.crabir` with `ocrab_to_json.py`.

Both paths emit the **same** schema, so the comparison is version-agnostic.

---

## Quick start

`pip install .` puts a `clam-reportdiff` command on your `PATH`; use it in place
of `python3 clam_reportdiff.py` below if you installed the package.

```bash
python3 clam_reportdiff.py \
  --old-clam /path/to/clam14/install-release/bin/clam.py \
  --new-clam /path/to/clam15/install-release/bin/clam.py \
  --old-env  CLANG=/opt/homebrew/opt/llvm@14/bin/clang-14 \
  --old-env  CLANGPP=/opt/homebrew/opt/llvm@14/bin/clang++ \
  --outdir   ./out \
  -- -O0 --crab-inter --crab-track=sing-mem --crab-dom=int \
     --crab-check=assert /path/to/test.c
```

Everything after `--` is the shared Clam command line (options + source file),
passed verbatim to **both** versions. The driver adds the output/printing
options itself — don't pass `--ocrab`, `--ojson-llm`,
`--crab-print-invariants`, or `--crab-print-voi` (they are stripped with a note
if present).

Exit code is `1` when there is at least one regression, else `0` (handy in CI).

### Artifacts (under `--outdir`)

| File | What |
|------|------|
| `old.log`, `new.log`       | full Clam output of each run (first stop when a run fails) |
| `old.crabir`               | raw `--ocrab` (only for the `--ocrab` path) |
| `old.json`, `new.json`     | the per-assertion JSON report of each run |
| `diff.json`                | machine-readable comparison |
| `bundle.json`              | per-regression LLM bundle (full entry+exit invariants, facts lost) |

---

## Using the pieces individually

```bash
# 1. Convert a frozen-Clam --ocrab file to JSON
python3 ocrab_to_json.py run.crabir -o run.json

# 2. Diff two reports
python3 compare_results.py --old old.json --new new.json -o diff.json -v

# 3. Explain the regressions
python3 explain_regression.py --old old.json --new new.json \
        --bundle bundle.json [-v] [--id N]
```

To produce a JSON directly from a Clam that has the native option:

```bash
clam.py -O0 --crab-inter --crab-check=assert prog.c --ojson-llm=prog.json
```

---

## The JSON schema (v1.x)

Defined and documented in `crab_llm_json.py`. One report per run:

```jsonc
{
  "schema_version": "1.0",
  "generator": "ocrab_to_json.py" | "clam --ojson-llm",
  "source": "<path analyzed>",
  "functions": {
    "<function name>": {
      "declaration": "<crab 'declare' line>",
      "assertions": [
        {
          "id": 4,                       // crab debug-info id  (the join key)
          "file": "test.c", "line": 21, "col": 3,
          "kind": "assert"|"bool_assert"|"ref_assert",
          "constraint": "cmp14",
          "result": "OK"|"FAIL"|"UNKNOWN",
          "counts": {"safe":0,"error":0,"warning":1},
          "block": "for.end",
          "invariant":      "<abstract state at ENTRY of the block>",
          "invariant_exit": "<abstract state at EXIT of the block>",
          "variables_of_influence": ["_0","_1","_2"],
          "invariant_sliced": "<invariant projected onto the voi>"
        }
      ]
    }
  }
}
```

Notes:
- **Matching across versions is by `id`** (the developer's chosen identity).
  `compare_results.py` reports ids present on only one side separately, so any
  instability of that assumption is visible rather than silent.
- `invariant_sliced` is computed by `crab_llm_json.enrich()` (called on load),
  so the projection lives in exactly one place regardless of producer. It
  prefers the **exit** invariant (an assert usually sits at the end of its
  block, where its operands are constrained) and falls back to the entry state.

---

## Interpreting the output

- **regressed (OK → FAIL)** — the assertions you care about.
- **fixed (FAIL → OK)** — became provable in the new version.
- **only in old / only in new** — ids that did not match. A large count here
  means id-based matching is unreliable across those two versions (a warning is
  printed).
- For each regression, `explain_regression.py` prints the voi-projected facts
  before/after and the **facts lost**; the `bundle.json` additionally carries the
  full entry and exit invariants for both runs so an LLM can reason about causes
  the block-level voi projection cannot capture (see Limitations).

### Worked example (real result)

Comparing Clam 14 vs Clam 15 on `test-array-adaptive-1.c` with
`--crab-track=sing-mem --crab-dom=int`:

- `compare` reported **1 regressed** (`id=4`, `cmp14`), 3 unchanged, 0 unmatched
  → id-matching was stable.
- The deterministic diff flagged a lost fact about `_0`.
- The **bundle** made the true cause obvious: Clam 14's block invariant carried
  the exact array-cell contents (`@V_9[8...11] -> [3,3]`, … and hence
  `call13 -> [90,90]`), so it proved `cmp14 = (call13 == 90)`. Clam 15's
  invariant was just `{true; -i.0<=-10; i.0<=10}` — it **lost the array-cell
  facts**, so the call result was unconstrained and the assertion failed. Root
  cause: a precision regression in Clam 15's `sing-mem` memory/array
  abstraction, not a change in the property.

---

## Limitations (read before trusting a single number)

- **Interprocedural assertions**: when an assertion depends on a call result,
  the block-level variables-of-influence are thin; the real cause lives in the
  callee and/or memory regions. Use `bundle.json`'s full invariants (and an LLM)
  for those. See `CLAM_IMPROVEMENTS.md` for the Clam changes that would make this
  deterministic.
- **Cross-version invariant text formats differ** (e.g. Clam 14 prints
  `v -> [lo,hi]`, Clam 15 prints linear constraints `v <= k`). Id-matching and
  OK/FAIL status are exact; the fact-diff normalizes whitespace but a raw textual
  diff of full invariants across versions carries some format noise.
- The `--ocrab` converter is a **bridge** for frozen Clams; it parses printed
  text and is therefore sensitive to Clam's print format. The native
  `--ojson-llm` path has no such fragility — prefer it whenever available.
