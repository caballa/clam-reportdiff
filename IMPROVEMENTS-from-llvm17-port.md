# clam-reportdiff: improvements suggested by the LLVM 17 port

Written 2026-08-07, from using the tool to investigate the
`test-ssh-simplified` regressions when porting Clam from LLVM 16 to LLVM 17
(clam16 vs clam17, macOS/arm64, Boxes domain).

Honest scope note: the driver **never completed a run** in that session, so
everything below concerns phases 0-1 and the CLI. `explain_regression.py`,
`bundle.json` and batch mode were never exercised and are not assessed here.

---

## What actually found the root causes

Neither regression was diagnosed with a phase the tool currently has. Both fell
out of **diffing the LLVM IR that each version's `clam-pp` produced from the
same input bitcode**:

```bash
clang-16 -emit-llvm -c test.c -o in.bc ...          # one shared input
clam16/bin/clam-pp -o pp16.bc in.bc <same flags>    # each side's clam-pp
clam17/bin/clam-pp -o pp17.bc in.bc <same flags>
llvm-dis pp16.bc && llvm-dis pp17.bc && diff pp16.ll pp17.ll
```

- **Regression A** (12 tests): `grep '@llvm\.' pp17.ll` showed `llvm.umax.i32`
  present only on the LLVM 17 side. LLVM 17's InstCombine folds a min/max
  `select` into the intrinsic; CfgBuilder does not translate it, so the result
  was havoc'ed and every fact about the tracked variable was lost.
- **Regression B** (1 test): `grep '^declare' pp17.ll` showed
  `__VERIFIER_error` **gone**, and the module was 29 lines against 270. Undef
  from read-before-written locals had propagated through every branch
  condition and SimplifyCFG deleted the state machine.

Both are one-line answers from an IR-level diff. This is the single highest
-value thing the tool is missing.

### P5 — Add an LLVM-IR diff phase

Before (or alongside) the CrabIR program diff, run each side's `clam-pp` on a
shared `.bc` and report:

1. **Intrinsics present on one side only** — `@llvm.*` callees, set difference.
2. **Declared/defined functions present on one side only** — catches an
   assertion helper being optimized away.
3. **Instruction-opcode histogram delta** — `icmp 63 -> 0`, `phi 37 -> 0`,
   `call 12 -> 4` says "the optimizer ate the program" at a glance.
4. Line counts of the two `.ll` files.

Note both sides' `clam-pp` must read the *same* bitcode. That works because
LLVM reads older bitcode: compile once with the **older** clang and feed it to
both. Do not compile separately per side or frontend noise swamps the diff.

---

## Blocking usability issues

### P1 — There is no timeout (highest priority) — DONE

Two runs had to be killed by hand:

| configuration | outcome |
|---|---|
| shared args + `--crab-inter` | killed after ~10 min, no output |
| shared args, no `--crab-inter` | exceeded a 60 s external `timeout` |

An external `timeout(1)` around the driver kills it mid-phase and discards
everything, and in batch mode one bad program would sink the whole run.

**Add `--timeout SECS`** applied per clam invocation, reported as its own
outcome (`timed out` ≠ `failed` ≠ `no regression`), with batch mode continuing
to the next program. Consider a separate, larger `--total-timeout`.

*Implemented:* `--timeout SECS` per invocation, killing the whole process group
(`clam.py` spawns clang/opt/clam, so signalling the wrapper alone leaves the
real work running). New exit code **3** for "timed out and nothing else
failed"; batch mode continues and records the status in `rollup.json` and the
summary table. `--total-timeout` was **not** added.

### P2 — The report producer's cost is invisible, and domain-dependent

`--ojson-llm` forces `--crab-print-invariants=blocks --crab-store-invariants=true`
(the driver strips a user-supplied `--crab-print-invariants=false`). With the
**Boxes** domain, converting each LDD/BDD invariant to linear constraints
dominates everything else. Measured on `s3_clnt_1_true-unreach-call.cil.c`:

- analysis with invariant printing **off**: ~0.3 s
- same analysis with printing **on** (what the tool forces): did not finish in 60 s

So the tool is at its slowest exactly on the domain precise enough to *have* a
precision regression worth explaining. Interval-domain runs finish instantly
and are also the runs least likely to show anything.

**Suggested:** warn when the requested domain is a heavyweight one
(`boxes`, `oct`, `pplite`, `elina`) that report production will be far slower
than the bare analysis, and point at `--timeout`.

### P3 — Phase 0 should not pay the analysis domain's price

CrabIR construction is **domain-independent** — the translation is the same
whether the fixpoint runs over intervals or Boxes. So the program-identity
check can always run under `--crab-dom=int` regardless of the domain the
regression needs. Verified: `--crab-dom=int --crab-print-invariants=true`
produced the `.crabir` in about a second where Boxes did not finish.

This makes the most valuable phase (soundness bug vs precision loss)
essentially free, and decouples it from the expensive report.

Caveat worth encoding: `--ocrab` writes nothing unless invariant printing is
on, because `clam.py` only passes `--crab-store-invariants=true` in that case.
Phase 0 therefore cannot simply turn printing off — it has to switch domain.

### P4 — Run a cheap "does it even reproduce" check first

The first useful thing done by hand was running both sides with the plain lit
RUN line and comparing three lines of output:

```
clam16: 1 safe, 0 error, 0 warning
clam17: 0 safe, 0 error, 1 warning     <- reproduces
```

Two seconds per side, no `--ocrab`, no `--ojson-llm`. It confirms the
regression is real before committing to the expensive pipeline, and catches
"the two versions agree, there is nothing to explain".

**Suggested:** a phase -1 that parses the `Number of total {safe,error,warning}
checks` lines from both sides, plus a `--quick` flag that stops there.

---

## Diagnostics and classification

### P6 — "The assertion was deleted" needs its own category

In regression B, clam17 reported **0 safe, 0 error, 0 warning**: the assert
was gone before Crab ran. That is categorically different from an assertion
that regressed `OK -> FAIL`, and different again from `unmatched` (which reads
like an id-matching artifact). It points at the LLVM pipeline, not at the
analysis, and the current classification buries that.

The phase -1 check-count comparison above detects it directly: total checks
dropped, so the program changed rather than the analysis getting weaker.

### P7 — `--from-lit-run` does not resolve lit substitutions

Extracting from `tests/ssh-simplified/s3_clnt_1_true-unreach-call.cil.c` gave:

```
args: --inline --lower-select ... --crab-check=assert %opts --crab-sanity-checks <src>
warning: unresolved lit substitution(s) in the extracted command: %opts
```

`%opts` was passed through to clam verbatim; both sides exited 2 and reported
only `produced no analysis output`, which looks like a tool bug rather than a
config problem. `%opts` is defined in `lit.local.cfg` **in the test's own
directory**:

```python
config.substitutions.append(('%opts', '--crab-widening-delay=15 --crab-narrowing-iterations=2'))
```

**Suggested:** walk up from the test file reading `lit.local.cfg` /`lit.cfg`
and apply `config.substitutions`; failing that, **hard-fail** instead of
warning and continuing — an unresolved substitution guarantees both sides die.

Also: `--from-lit-run` supplies the source file, so passing the source in the
shared args too duplicates it on the command line. Either detect the duplicate
or document that the source must be omitted.

### P8 — Surface the actual clam error — DONE

`ERROR: [clam16] produced no analysis output. See .../clam16.log` requires
opening the log to learn anything. Print the last ~15 lines inline, and
distinguish *clam rejected an option* / *clam crashed* / *clam ran but wrote
no report*.

*Implemented:* all three, each with the action it calls for, plus the log tail
inline (`-v` still dumps the whole log). A rejected option is named where the
message contains it, so the `%opts` case now reads `clam rejected an option:
%opts` instead of `produced no analysis output`. Crash detection is limited to
signal deaths and the C/C++ abort shapes, so clam's own use of the word
"assertion" in check output is not mistaken for one.

### P9 — The CrabIR program diff is drowned in block renaming

Phase 0 output on regression A was 825 diff lines, essentially all of it
positional drift:

```
<   goto __@bb_126,__@bb_127;          >   goto __@bb_123,__@bb_124;
<   PHILowerSelect57 = true;           >   PHILowerSelect54 = true;
<   goto TrueLowerSelect55;            >   goto TrueLowerSelect52;
```

The programs really did differ, but a same-shaped program with one extra block
early on would produce a diff just as large. The tool canonicalizes region ids
already; it should also canonicalize **basic-block labels** (`__@bb_<N>`) and
the **generated select-lowering names** (`TrueLowerSelect<N>`,
`FalseLowerSelect<N>`, `PHILowerSelect<N>`) — renumber both by order of
appearance. A structural (per-block, per-statement-kind) summary alongside the
textual diff would help more than either alone.

### P11 — Domain probing as automatic triage

Running the same two versions under `--crab-dom=int` gave **1 warning on both
sides** — identical. That single fact says the difference is precision-related
and only observable in a domain strong enough to prove the property, which is
useful triage before any invariant-level explanation.

**Suggested:** `--probe-domains int,boxes` reporting the check counts per
domain per side.

---

## Documentation fixes

### P10 — `CLANG`/`CLANGPP` are no longer needed for clam >= 15

`README.md` and `clam_compare_guide.md` present per-side
`--old-env CLANG=...` as required ("important"). Since clam 15, `clam.py`
derives its toolchain from the generated `clam_config.py`
(`llvm_version`, from `CLAM_LLVM_VERSION`). Verified: clam16's `clam.py`,
invoked with **no** env vars, selected `/opt/homebrew/opt/llvm@16/bin/clang-16`
on its own.

Reword as a fallback for clams older than 15 or for non-standard toolchain
locations, rather than a standing requirement.

Also in the guide: *"Use `--crab-inter` in the shared options: variables-of-
influence require the inter-procedural analysis."* On SVCOMP-scale programs
with Boxes this does not terminate in any usable time. It needs a warning and
a statement of what is lost by omitting it (voi becomes empty; the diff still
works).

### Keep: the `-m32` warning

```
warning: neither -m32 nor -m64 in the shared args; clam.py defaults to -m32,
which on an arm64 host yields a 32-bit-pointer module.
```

Correct, non-obvious, and exactly the kind of thing that silently invalidates a
comparison. Good as is.

---

## Priority summary

| | Item | Why |
|---|---|---|
| 1 | ~~`--timeout` per clam run (P1)~~ **done** | Tool was unusable without it |
| 2 | LLVM-IR diff phase (P5) | Where both root causes actually were |
| 3 | Cheap phase 0 via `--crab-dom=int` (P3) | Makes the best phase free |
| 4 | Quick check-count reproduce step (P4) | 2 s, gates everything else |
| 5 | Resolve `lit.local.cfg` substitutions (P7) | `--from-lit-run` is broken for suites that use `%opts` |
| 6 | "Assertion deleted" classification (P6) | Distinguishes LLVM-pipeline from analysis causes |
| 7 | Cost warning for heavy domains (P2) | Explains the wait instead of looking hung |
| 8 | ~~Inline clam error output (P8)~~ **done** | Config errors currently look like tool bugs |
| 9 | Canonicalize block/select names (P9) | Program diff is unreadable otherwise |
| 10 | `--probe-domains` (P11) | Cheap triage |
| 11 | Doc fixes (P10) | Stale `CLANG` guidance, unqualified `--crab-inter` advice |
