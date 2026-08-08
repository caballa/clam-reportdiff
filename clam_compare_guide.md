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
| `crabir_program.py`       | Phase 0: strips invariants, canonicalizes region ids and diffs the two CrabIR **programs** — are the two runs even analyzing the same thing? |
| `explain_regression.py`   | For each regression: deterministic "facts lost" diff **and** an LLM-consumable bundle. |
| `clam_reportdiff.py`      | One-command driver: runs both Clam versions, obtains JSON from each, compares, explains. Start here. |

Suggested layout (name the repo's landing doc yourself):

```
clam-compare/
├── clam_compare_guide.md     # this file
├── crab_llm_json.py
├── ocrab_to_json.py
├── crabir_program.py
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

### How each side's JSON is obtained (`--producer`, default `auto`)

The driver probes each `clam.py` for `--ojson-llm` and picks the **lowest common
producer across the two sides** — not the best available per side:

- **both sides support `--ojson-llm`** (Clam 15+): both use it — native, no
  text parsing.
- **either side lacks it** (a frozen Clam 14): **both** run
  `--ocrab --crab-print-invariants=true --crab-print-voi=true` and their
  `.crabir` is converted by `ocrab_to_json.py`.

Both paths emit the same schema, but *not* the same abstract-state syntax, and
that is why the common producer matters. `--ojson-llm` prints a linear
constraint system, which has no representation for region cell contents:

```
--ocrab:      ({}, {@V_9[8...11] -> [3,3]; @V_3[4...7] -> [10,10]; ...})
--ojson-llm:  {true; -i.0 <= -10; i.0 <= 10}
```

Diffing one against the other makes every memory fact look *lost* when it is
merely unrepresentable. Force a side with `--producer=ocrab|ojson-llm` if you
need to; when the two producers end up differing, the driver warns and
`bundle.json` carries `"producers_differ": true`.

### Phase 0: program identity

Before any invariant is compared, `crabir_program.py` strips the
`/** INVARIANTS: ... **/` annotations from both `.crabir` files, canonicalizes
region ids by structural position, and diffs the statement lists. The result is
classified as `identical` / `renaming_only` / `constants_differ` /
`region_operands_differ` / `statement_count_differs` / `statements_differ`.

This exists because a fact-loss diff has only one vocabulary — "a fact was
lost" — and will therefore describe a *translation* bug as a precision
regression. Those are opposite diagnoses. "Same statements, different
constants" is the strongest signal available and gets its own headline: it is
what a wrong byte offset in the frontend looks like.

When phase 0 is clean the driver says so explicitly, which is what licenses
reading the invariant diff as a genuine precision regression. Skip it with
`--no-program-diff`.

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

Exit codes: **0** no regressions, **1** regressions found, **2** the tool itself
failed, **3** a Clam invocation hit `--timeout` and nothing else failed — so CI
can distinguish "found a regression" from "could not run" from "ran out of
time".

### Bounding the run time (`--timeout`)

Some configurations do not finish in any usable time. Printing invariants is
the usual culprit, and its cost depends on the domain: with **Boxes**, turning
each LDD/BDD invariant into linear constraints can dominate the analysis by
orders of magnitude, so a program that analyzes in a second may never produce
a report.

`--timeout SECS` bounds **each Clam invocation** (both sides are given the same
budget):

```bash
clam-reportdiff --old-clam ... --new-clam ... --timeout 300 -- ...
```

Why not just wrap the driver in `timeout(1)`: an external kill lands mid-phase
and discards every artifact, and in batch mode one slow program takes the whole
run with it. `--timeout` instead:

- kills the invocation's **whole process group** — `clam.py` is a wrapper that
  spawns `clang`, `opt` and the `clam` binary, so signalling only the wrapper
  would leave the expensive child running;
- records `timed out` as an outcome distinct from `failed`. A failure usually
  means Clam rejected the command line and needs fixing; a timeout says nothing
  about the program and only needs a bigger budget;
- in batch mode, moves on to the next program. Timed-out tests appear in the
  summary table as `TIMED OUT` and in `rollup.json` under `failed` with their
  status.

Partial output from a killed run is discarded rather than compared: a truncated
CrabIR file diffed against a complete one is all noise.

### Artifacts (under `--outdir`)

| File | What |
|------|------|
| `old.log`, `new.log`       | full Clam output of each run (first stop when a run fails) |
| `old.crabir`, `new.crabir` | raw `--ocrab`; requested on both paths because phase 0 needs it |
| `old.json`, `new.json`     | the per-assertion JSON report of each run |
| `program_diff.json`        | phase-0 program-identity result |
| `diff.json`                | machine-readable comparison |
| `bundle.json`              | per-regression LLM bundle (program diff, provenance, full invariants, facts lost) |
| `rollup.json`              | batch mode only: per-test results grouped by root cause |

In batch mode each source gets its own subdirectory under `--outdir`, with
`rollup.json` at the top.

### When a side produces no report

The driver prints the last 15 non-empty lines of that side's log inline, and
classifies the failure, because the three kinds need different fixes:

| Reported as | Means | What to do |
|-------------|-------|------------|
| `clam rejected an option: X` | This Clam does not know `X` — an option added or renamed between versions, or an unresolved lit substitution such as `%opts` | Fix the shared args after `--` |
| `clam crashed (killed by signal N)` | Died on a signal, or printed an LLVM crash handler / C++ abort | A Clam bug; the log is the bug report |
| `clam exited 0 but wrote no report` | Ran cleanly and wrote nothing | Check that this Clam supports the requested `--producer`, and that the source has functions to analyze |

A run killed by `--timeout` is none of these and is reported separately.
`-v` prints the whole log instead of the tail.

### Batch mode

```bash
clam-reportdiff --old-clam ... --new-clam ... --outdir ./out \
  --lit-dir /path/to/clam/tests/array-adapt \
  -- -m64 -O0 --crab-inter --crab-check=assert
```

Leave the source file out of the shared args; each `--source` / `--lit-dir`
entry is appended in turn. Regressions are then grouped by root-cause
signature — the shape of the program divergence plus the lost facts modulo
constants and region numbering — and reported as *"N distinct root cause(s)
across M test(s)"*. "One bug, four failing tests" is the normal case.

### Taking the flags from a lit test

```bash
clam-reportdiff --old-clam ... --new-clam ... \
  --from-lit-run /path/to/clam/tests/array-adapt/test-array-adaptive-5.c
```

Parses the test's first `// RUN:` line, substitutes `%s`, drops `%clam` and the
`| OutputCheck` tail, and prints what it extracted. Transcribing those flags by
hand risks comparing something other than the failing configuration —
`test-array-adaptive-5.c` needs `--lower-unsigned-icmp`, which is easy to miss.

Note that `clam.py` defaults to `-m32`, which on an arm64 host silently yields
an `armv4t-apple-macosx` module with 32-bit pointers; the driver warns when the
shared args contain neither `-m32` nor `-m64`.

---

## Using the pieces individually

```bash
# 1. Convert a frozen-Clam --ocrab file to JSON
python3 ocrab_to_json.py run.crabir -o run.json

# 2. Are the two runs even analyzing the same program?
python3 crabir_program.py old.crabir new.crabir -o program_diff.json

# 3. Diff two reports
python3 compare_results.py --old old.json --new new.json -o diff.json -v

# 4. Explain the regressions
python3 explain_regression.py --old old.json --new new.json \
        --bundle bundle.json [--old-crabir old.crabir --new-crabir new.crabir] \
        [-v] [--id N]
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

**Read the confidence, not just the fact list.** A lost fact is a correlate,
not a proven cause. The tool computes the constraint's operand closure and
reports `confidence: high` only when a lost fact actually mentions something in
it; otherwise it says so and points upstream. Facts that differ only in region
numbering are moved into `facts_renamed_only` and excluded from `facts_lost`,
because region ids are not stable across Clam versions and each shift would
otherwise manufacture one spurious "lost" and one spurious "gained" fact.

Bottom (`_|_`) at a block's **exit** alongside a `FAIL` is the expected shape —
the failing assert's own assumed constraint is contradictory with what was
proven — and is not flagged. Bottom at block **entry** is the anomaly.

### Worked example (real result, and a correction)

Comparing Clam 14 vs Clam 15 on `test-array-adaptive-1.c` with
`--crab-track=sing-mem --crab-dom=int`:

- `compare` reported **1 regressed** (`id=4`, `cmp14`), 3 unchanged, 0 unmatched
  → id-matching was stable. That part was genuinely useful.
- The deterministic diff flagged a lost fact about `_0`.

An earlier version of this guide concluded from that a precision regression in
Clam 15's `sing-mem` memory abstraction. **That conclusion was wrong**, and both
errors behind it are what phase 0 and the confidence gate now exist to prevent:

- `_0` belongs to a *different, still-passing* assertion. The facts that
  actually mattered were never in the variables-of-influence at all. The tool
  now reports `confidence: low` here rather than calling `_0` the direct cause.
- Clam 15 appeared to have "lost all memory facts" only because the two sides
  were compared across different producers: `--ojson-llm` cannot print region
  cells, so they vanished from its output. With `--producer=auto` both sides now
  speak `--ocrab` and the facts are comparable.

The real cause was found by diffing the two CrabIR programs with invariants
stripped — exactly what phase 0 now does automatically. 121 statements on both
sides, differing in two constants in `main`'s global-initializer expansion:

```
                        LLVM 14                     LLVM 15
table2[1][1]   array_store(@V_5, 12, 20)   array_store(@V_5,  8, 2)
table2[5][1]   array_store(@V_7, 44, 60)   array_store(@V_7, 24, 4)
```

`table2`'s sea-dsa node had fields `{4, 44, 12}` under LLVM 14 and `{4, 8, 24}`
under LLVM 15; the bug was in `computeGepOffset` in `sea-dsa`, so `t[1][1]` on a
`uint32_t[6][2]` landed at byte 8 instead of 12. This was never a precision
regression — Clam 15 *proved* `w == 16` for a program where `w` is 90, which is
a soundness bug and the more serious diagnosis.

---

## Limitations (read before trusting a single number)

- **Interprocedural assertions**: when an assertion depends on a call result,
  the block-level variables-of-influence are thin; the real cause lives in the
  callee and/or memory regions. Use `bundle.json`'s full invariants (and an LLM)
  for those. Making this deterministic needs changes on the Clam side.
- **The operand closure is an approximation.** The JSON report carries no
  def-use chains, so the closure used to gate causal claims is computed from the
  constraint's identifiers plus whatever shares an invariant clause with them.
  It over-approximates — which is the safe direction, since it is used to
  *withhold* a claim, not to make one.
- **Cross-version invariant text formats differ** (e.g. Clam 14 prints
  `v -> [lo,hi]`, Clam 15 prints linear constraints `v <= k`). Keeping both
  sides on one producer (`--producer=auto`) avoids the worst of this; id-matching
  and OK/FAIL status are exact, and the fact-diff normalizes whitespace and
  region numbering, but a raw textual diff of full invariants across versions
  still carries some format noise.
- **Phase 0 needs CrabIR from both sides.** It is requested automatically, but
  if a Clam produces none the phase is skipped with a note rather than silently
  passing.
- The `--ocrab` converter is a **bridge** for frozen Clams; it parses printed
  text and is therefore sensitive to Clam's print format. The native
  `--ojson-llm` path has no such fragility — prefer it whenever available.
