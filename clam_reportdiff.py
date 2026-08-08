#!/usr/bin/env python3
"""
One-command driver to compare two Clam versions (e.g. clam 14 vs clam 15) on the
SAME program(s) and explain any assertion that regressed (was proven, now fails).

It runs both clam.py's for you, obtains an LLM-JSON report from each, establishes
whether the two runs even analyze the same program, diffs them by assertion id,
and explains every regression (deterministic fact-loss diff + an LLM-consumable
bundle).

Phase 0 comes first: the two CrabIR programs are compared with invariants
stripped and region ids canonicalized. If they differ, the analysis diff below
is downstream of a translation bug and is reported as such -- that distinction
is what separates a soundness bug from a precision regression.

Report production is controlled by --producer:
  auto        (default) use the LOWEST COMMON producer across the two sides, so
              both sides speak the same abstract-state syntax. If either clam
              lacks --ojson-llm, both run --ocrab.
  ocrab       force the --ocrab text bridge on both sides.
  ojson-llm   force the native writer; sides that lack it fall back to --ocrab
              and the producer mismatch is reported loudly.

Everything is written under --outdir so a human can inspect each stage:
  <label>.log (clam output), <label>.crabir, <label>.json (the LLM-JSON report),
  program_diff.json, diff.json, bundle.json.

Usage:
  clam_reportdiff.py \\
      --old-clam /path/to/clam14/install-release/bin/clam.py \\
      --new-clam /path/to/clam15/install-release/bin/clam.py \\
      --outdir   ./cmp-out \\
      -- -O0 --crab-inter --crab-track=sing-mem --crab-dom=int \\
         --crab-check=assert /path/to/test.c

Everything after '--' is the shared clam command line (options + source file),
passed verbatim to BOTH clam versions. Use --crab-inter for variables-of-influence.

Batch mode: pass --source FILE (repeatable) or --lit-dir DIR and leave the source
out of the shared args; regressions are then grouped by root-cause signature.

Long runs: --timeout SECS bounds every clam invocation. A timed-out run is a
distinct outcome from a failed one -- it says nothing about the program, where
a failure usually means the command line was rejected -- and in batch mode the
run continues to the next program instead of losing everything.

Exit codes: 0 = no regressions, 1 = regressions found, 2 = the tool itself
failed, 3 = a clam invocation hit --timeout (and nothing else failed).
"""

import sys
import os
import re
import glob
import shlex
import shutil
import signal
import argparse
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J
import ocrab_to_json
import compare_results as C
import explain_regression as E
import crabir_program as P

# Options the --ocrab (frozen-clam) path needs; the native --ojson-llm path
# does not need these (the C++ writer computes voi/invariants itself).
OCRAB_REQUIRED = ["--crab-print-invariants=true", "--crab-print-voi=true"]

# Options this driver manages itself and therefore strips from the user args.
MANAGED_PREFIXES = ("--ocrab", "-ocrab", "--ojson", "-ojson", "--ojson-llm",
                    "-ojson-llm", "--crab-print-invariants", "--crab-print-voi")

EXIT_OK, EXIT_REGRESSIONS, EXIT_TOOL_ERROR, EXIT_TIMEOUT = 0, 1, 2, 3


def strip_managed(shared):
    clean, dropped = [], []
    skip_next = False
    for tok in shared:
        if skip_next:
            skip_next = False
            dropped.append(tok)
            continue
        if any(tok == p or tok.startswith(p + "=") for p in MANAGED_PREFIXES):
            dropped.append(tok)
            if "=" not in tok:  # space-separated form "--ocrab FILE"
                skip_next = True
            continue
        clean.append(tok)
    return clean, dropped


# --- lit RUN: lines (#6) -----------------------------------------------------

RE_RUN_LINE = re.compile(r"^\s*(?://|;|#)\s*RUN:\s*(?P<cmd>.*)$")


def parse_lit_run(test_path):
    """Extract the shared clam command line from a lit test's first RUN: line.

    Substitutes %s with the test path, drops the %clam driver token and the
    "| OutputCheck ..." tail, so the exact failing configuration is reproduced
    rather than hand-transcribed.

    Returns (args, raw_run_line). Raises ValueError if there is no RUN: line.
    """
    with open(test_path, "r") as fd:
        for line in fd:
            m = RE_RUN_LINE.match(line)
            if m:
                raw = m.group("cmd").strip()
                break
        else:
            raise ValueError("no RUN: line in {0}".format(test_path))

    # keep only the first stage of the pipeline (drop "| OutputCheck %s")
    cmd = raw.split("|")[0].strip()
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()

    args = []
    for tok in toks:
        if tok in ("2>&1", ">&1", "%clam", "%clam.py"):
            continue
        if tok.startswith("%clam"):
            continue
        args.append(tok.replace("%s", test_path))
    return args, raw


def warn_unresolved_substitutions(args):
    left = sorted({t for a in args for t in re.findall(r"%[A-Za-z_]+", a)})
    if left:
        print("warning: unresolved lit substitution(s) in the extracted command: "
              "{0}".format(" ".join(left)))


def warn_missing_word_size(shared):
    """clam.py defaults to -m32, which on an arm64 host silently produces an
    armv4t module with 32-bit pointers -- a documented port trap (#6)."""
    if not any(t == "-m32" or t == "-m64" for t in shared):
        print("warning: neither -m32 nor -m64 in the shared args; clam.py defaults "
              "to -m32, which on an arm64 host yields a 32-bit-pointer module.")


# --- producer selection (#2) -------------------------------------------------

_PROBE_CACHE = {}


def supports_ojson_llm(clam_py):
    """True if this clam.py exposes the --ojson-llm option (memoized, #7)."""
    key = (sys.executable, os.path.abspath(clam_py))
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    try:
        out = subprocess.run([sys.executable, clam_py, "--help"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=60).stdout.decode("utf-8", "replace")
        found = "ojson-llm" in out
    except Exception:
        found = False
    _PROBE_CACHE[key] = found
    return found


def resolve_producers(requested, old_clam, new_clam):
    """Pick the producer for each side.

    'auto' deliberately picks the lowest common producer rather than the best
    per side: comparing an --ocrab report against an --ojson-llm one compares
    two different abstract-state syntaxes, and region cell contents that the
    linear-constraint syntax cannot express look exactly like lost facts.
    """
    old_native = supports_ojson_llm(old_clam)
    new_native = supports_ojson_llm(new_clam)

    if requested == "ocrab":
        return "ocrab", "ocrab", "forced by --producer=ocrab"
    if requested == "ojson-llm":
        old_p = "ojson-llm" if old_native else "ocrab"
        new_p = "ojson-llm" if new_native else "ocrab"
        return old_p, new_p, "forced by --producer=ojson-llm"
    if old_native and new_native:
        return "ojson-llm", "ojson-llm", "both sides support --ojson-llm"
    which = "old" if not old_native else "new"
    return "ocrab", "ocrab", ("the {0} clam has no --ojson-llm, so both sides use "
                              "--ocrab to stay comparable".format(which))


# --- provenance (#7) ---------------------------------------------------------

def _git_rev(path):
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--short", "HEAD"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=15)
        return out.stdout.decode().strip() or None
    except Exception:
        return None


def _repo_root(start):
    d = os.path.dirname(os.path.abspath(start))
    for _ in range(8):
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def collect_provenance(clam_py, env_overrides):
    """Best-effort origin of one side: revisions, LLVM version, resolved clang.

    Reports get pasted into issues and their origin gets lost (#7). Never raises.
    """
    prov = {"clam_py": os.path.abspath(clam_py)}
    root = _repo_root(clam_py)
    if root:
        prov["clam_root"] = root
        prov["clam_revision"] = _git_rev(root)
        for cand in ("sea-dsa", "seadsa", os.path.join("external", "sea-dsa")):
            sd = os.path.join(root, cand)
            if os.path.isdir(sd):
                prov["seadsa_revision"] = _git_rev(sd)
                break
    clang = (env_overrides or {}).get("CLANG") or shutil.which("clang")
    prov["clang"] = clang
    if clang:
        try:
            out = subprocess.run([clang, "--version"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=15)
            prov["clang_version"] = out.stdout.decode("utf-8", "replace").splitlines()[0]
        except Exception:
            prov["clang_version"] = None
    return prov


# --- running one clam --------------------------------------------------------

def _kill_group(proc):
    """SIGTERM then SIGKILL the child's entire process group.

    clam.py is a wrapper: it spawns clang, opt and the clam binary. Signalling
    only the wrapper leaves the expensive child running and holding the CPU for
    the rest of the batch, so the timeout has to take out the whole group.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:  # already reaped
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def _run(cmd, logf, env_overrides, timeout=None):
    """Run one clam invocation. Returns (returncode, timed_out)."""
    env = dict(os.environ)
    env.update(env_overrides or {})
    if env_overrides:
        print("    env: " + " ".join("{0}={1}".format(k, v)
                                     for k, v in env_overrides.items()))
    print("    " + " ".join(cmd))
    timed_out = False
    with open(logf, "w") as log:
        # own process group, so a timeout can kill the whole toolchain
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            rc, timed_out = proc.returncode, True

    if timed_out:
        with open(logf, "a") as log:
            log.write("\n[clam-reportdiff] killed after {0}s by --timeout\n"
                      .format(timeout))
        print("    TIMED OUT after {0}s  log={1}".format(timeout, logf))
    else:
        print("    exit={0}  log={1}".format(rc, logf))
    return rc, timed_out


def get_report(label, clam_py, shared_args, outdir, verbose, env_overrides=None,
               producer="ocrab", want_crabir=True, timeout=None):
    """Run one clam version.

    Returns (report, crabir_path, status). status is "ok", "timeout" or
    "error"; report is None unless status is "ok", and crabir_path is None when
    no CrabIR was produced. CrabIR is requested even on the native path because
    phase 0 needs it and it costs one extra output file.

    A timeout is kept separate from an error on purpose: an error usually means
    clam rejected the command line, while a timeout means the configuration is
    simply too expensive and says nothing about the program.
    """
    logf = os.path.join(outdir, label + ".log")
    jpath = os.path.join(outdir, label + ".json")
    crabir = os.path.join(outdir, label + ".crabir")
    print("[{0}] clam={1}\n       producer: {2}".format(label, clam_py, producer))

    for stale in glob.glob(os.path.join(outdir, label + "*.crabir")) + \
            glob.glob(os.path.join(outdir, label + "*.json")):
        os.remove(stale)

    cmd = [sys.executable, clam_py] + list(shared_args)
    if producer == "ojson-llm":
        cmd.append("--ojson-llm=" + jpath)
        if want_crabir:
            cmd.append("--ocrab=" + crabir)
    else:
        cmd += OCRAB_REQUIRED + ["--ocrab=" + crabir]

    rc, timed_out = _run(cmd, logf, env_overrides, timeout)
    if timed_out:
        # Whatever reached disk is a partial write from a killed process; it is
        # not a report and must not be compared against a complete one.
        print("    [{0}] exceeded --timeout={1}s. See {2}".format(
            label, timeout, logf))
        return None, None, "timeout"

    crabir_path = _collect_crabir(outdir, label, crabir)
    if producer == "ojson-llm":
        produced = sorted(glob.glob(os.path.join(outdir, label + "*.json")))
        if not produced:
            return _fail(label, logf, verbose, rc), crabir_path, "error"
        report = _merge_reports([J.load(p) for p in produced], "clam --ojson-llm")
    else:
        if not crabir_path:
            return _fail(label, logf, verbose, rc), None, "error"
        report = ocrab_to_json.convert(crabir_path)

    report["source"] = clam_py
    J.dump(report, jpath)
    _report_diagnostics(label, report, jpath)
    return report, crabir_path, "ok"


def _collect_crabir(outdir, label, crabir):
    """Concatenate per-function .crabir parts (intra mode) into one file."""
    produced = sorted(glob.glob(os.path.join(outdir, label + "*.crabir")))
    if not produced:
        return None
    if len(produced) > 1 or produced[0] != crabir:
        with open(crabir, "w") as out:
            for f in produced:
                with open(f) as part:
                    out.write(part.read())
                if f != crabir:
                    os.remove(f)
    return crabir


# --- why did a run produce no report? (P8) -----------------------------------

# An option this clam does not know. LLVM's cl:: parser and clam.py's own
# argparse word it differently, and clam.py exits before clam even starts.
RE_REJECTED = re.compile(
    r"Unknown command line argument"
    r"|unrecognized arguments?:"
    r"|error: unknown argument"
    r"|may not occur positionally"
    r"|clam(?:\.py)?: error:",
    re.IGNORECASE)

# Naming the offending option is what makes the message actionable, so it is
# searched for separately -- the generic wordings above match earlier in the
# line and would otherwise win.
RE_REJECTED_OPT = re.compile(
    r"Unknown command line argument '([^']*)'"
    r"|unrecognized arguments?: (\S+)"
    r"|error: unknown argument:? '?([^' ]+)",
    re.IGNORECASE)

# A crash, not a configuration problem. Deliberately narrow: these have to be
# the C/C++ abort shapes, not the word "assertion" in clam's own check output.
RE_CRASHED = re.compile(
    r"PLEASE submit a bug report"
    r"|Stack dump:"
    r"|Assertion failed: \("
    r"|: Assertion `[^`']*' failed"
    r"|Segmentation fault"
    r"|Bus error"
    r"|terminate called after throwing"
    r"|libc\+\+abi:")


def _classify_failure(rc, log_text):
    """Why a run produced no report: rejected option / crash / silent run.

    Each calls for a different move -- fix the shared args, file a clam bug, or
    look at what was actually analyzed -- and the old "produced no analysis
    output" said none of it, so a config mistake read like a tool bug (P8).

    Returns (kind, headline, hint).
    """
    if RE_REJECTED.search(log_text):
        m = RE_REJECTED_OPT.search(log_text)
        opt = next((g for g in m.groups() if g), None) if m else None
        return ("rejected-option",
                "clam rejected an option" + (": " + opt if opt else ""),
                "This clam does not accept it; fix the shared args after '--'.")

    if (rc is not None and rc < 0) or RE_CRASHED.search(log_text):
        if rc is not None and rc < 0:
            detail = "killed by signal {0}".format(-rc)
        elif rc:
            detail = "exit {0}".format(rc)
        else:
            detail = "see the log"
        return ("crashed", "clam crashed ({0})".format(detail),
                "That is a clam bug rather than a configuration problem; the "
                "log is the bug report.")

    if rc == 0:
        return ("no-report", "clam exited 0 but wrote no report",
                "The run succeeded and produced nothing to compare: check that "
                "this clam supports the requested producer and that the source "
                "has functions to analyze.")

    return ("no-report",
            "clam exited {0} without writing a report".format(rc), None)


def _read_log(logf):
    try:
        with open(logf, "r", errors="replace") as log:
            return log.read()
    except OSError:
        return ""


def _log_tail(text, n=15):
    return [ln for ln in text.splitlines() if ln.strip()][-n:]


def _fail(label, logf, verbose, rc=None):
    """Report a run that produced no report, inline and classified.

    The log tail is printed here rather than left behind a path: the answer is
    almost always in the last few lines, and opening a file per side per test
    is what made batch failures opaque (P8).
    """
    text = _read_log(logf)
    _kind, headline, hint = _classify_failure(rc, text)
    print("    ERROR: [{0}] {1}. See {2}".format(label, headline, logf))
    if hint:
        print("           {0}".format(hint))

    if verbose:
        sys.stdout.write(text)
        return None
    tail = _log_tail(text)
    if not tail:
        print("           (the log is empty)")
    else:
        print("           last {0} line(s):".format(len(tail)))
        for line in tail:
            print("             | " + line)
    return None


def _merge_reports(reports, generator):
    if len(reports) == 1:
        return reports[0]
    merged = J.new_report(generator)
    for r in reports:
        merged["functions"].update(r.get("functions", {}))
    return merged


def _report_diagnostics(label, report, jpath):
    nass = sum(len(f["assertions"]) for f in report["functions"].values())
    nfail = sum(1 for _, a in J.iter_assertions(report) if a["result"] == "FAIL")
    no_inv = sum(1 for _, a in J.iter_assertions(report) if a.get("invariant") is None)
    no_voi = sum(1 for _, a in J.iter_assertions(report)
                 if not a.get("variables_of_influence"))
    print("       parsed -> {0}: {1} assertion(s), {2} failing".format(jpath, nass, nfail))
    if no_inv:
        print("       note: {0} assertion(s) have no invariant".format(no_inv))
    if no_voi:
        print("       note: {0} assertion(s) have no variables-of-influence "
              "(need --crab-inter)".format(no_voi))


# --- one comparison ----------------------------------------------------------

def run_one(args, shared, outdir, producers, source=None):
    """Compare the two clams on one program.

    Always returns a result dict; its "status" is "ok", "timed_out" or
    "failed", and only an "ok" result carries a diff.
    """
    os.makedirs(outdir, exist_ok=True)
    old_p, new_p = producers

    def _outcome(status):
        return {"source": source, "outdir": os.path.abspath(outdir),
                "status": status, "n_regressed": 0}

    old_report, old_crabir, old_status = get_report(
        args.old_label, args.old_clam, shared, outdir, args.verbose,
        _parse_env(args.old_env), old_p, not args.no_program_diff, args.timeout)
    print()
    new_report, new_crabir, new_status = get_report(
        args.new_label, args.new_clam, shared, outdir, args.verbose,
        _parse_env(args.new_env), new_p, not args.no_program_diff, args.timeout)

    sides = [(args.old_label, old_status), (args.new_label, new_status)]
    bad = [(label, st) for label, st in sides if st != "ok"]
    if bad:
        print("\nAborting: " + "; ".join(
            "[{0}] {1}".format(label, "timed out" if st == "timeout"
                               else "produced no report") for label, st in bad))
        # A timeout dominates: it is a budget problem, not a broken setup.
        return _outcome("timed_out" if any(st == "timeout" for _, st in bad)
                        else "failed")
    print()

    program_diff = None
    if not args.no_program_diff:
        if old_crabir and new_crabir:
            program_diff = P.compare_files(old_crabir, new_crabir)
            J.dump(program_diff, os.path.join(outdir, "program_diff.json"))
            P.print_human(program_diff)
            print()
        else:
            print("Phase 0: skipped (no CrabIR from {0} side)\n".format(
                "old" if not old_crabir else "new"))

    diff = C.compare(old_report, new_report)
    J.dump(diff, os.path.join(outdir, "diff.json"))
    C.print_summary(diff, args.verbose)

    _, explanations = E.explain(old_report, new_report)
    if explanations:
        print()
        E.print_human(explanations)

    provenance = {
        "old": collect_provenance(args.old_clam, _parse_env(args.old_env)),
        "new": collect_provenance(args.new_clam, _parse_env(args.new_env)),
        "shared_args": list(shared),
        "producers": {"old": old_p, "new": new_p},
    }
    bundle = E.build_bundle(diff, explanations, program_diff=program_diff,
                            provenance=provenance,
                            producers_differ=(old_p != new_p))
    J.dump(bundle, os.path.join(outdir, "bundle.json"))

    return {
        "source": source,
        "outdir": os.path.abspath(outdir),
        "status": "ok",
        "diff": diff,
        "explanations": explanations,
        "program_diff": program_diff,
        "n_regressed": len(diff["regressed"]),
    }


# --- batch grouping (#5) -----------------------------------------------------

def _mask(text):
    """Shape of a statement/fact: constants and region ids blanked out.

    Program-diff statements are already canonicalized to @R_n, facts are still
    raw @V_n; mask_shape handles both.
    """
    return P.mask_shape(text)


def signature(result):
    """Root-cause signature of one comparison.

    Two tests share a signature when their programs diverge in the same shape
    and the same facts are lost modulo constants and region numbering -- which
    is what "one bug, N failing tests" looks like.
    """
    pd = result.get("program_diff") or {}
    prog = (pd.get("status", "unknown"),
            tuple(sorted({(_mask(d.get("old")), _mask(d.get("new")))
                          for d in (pd.get("differences") or [])})))
    facts, constraints = set(), set()
    for ex in result.get("explanations", []):
        facts.update(_mask(f) for f in ex.get("facts_lost", []))
        constraints.add(_mask(ex.get("constraint")))
    return (prog, tuple(sorted(facts)), tuple(sorted(constraints)))


def group_results(results):
    groups = {}
    for r in results:
        groups.setdefault(signature(r), []).append(r)
    return list(groups.values())


def print_batch_summary(results, groups, failures=()):
    print("\n" + "=" * 78)
    print("BATCH SUMMARY")
    print("=" * 78)
    names = [os.path.basename(r["source"] or "?") for r in results]
    names += [os.path.basename(s) for s, _ in failures]
    width = max([len(n) for n in names] + [12])
    print("  {0:<{1}}  {2:>10}  {3}".format("test", width, "regressed", "program"))
    for r in results:
        pd = r.get("program_diff") or {}
        print("  {0:<{1}}  {2:>10}  {3}".format(
            os.path.basename(r["source"] or "?"), width, r["n_regressed"],
            pd.get("status", "n/a")))
    # A test that never ran is neither "0 regressed" nor a regression; it has
    # no row of its own unless we give it one.
    for src, status in failures:
        print("  {0:<{1}}  {2:>10}  {3}".format(
            os.path.basename(src), width, "-",
            "TIMED OUT" if status == "timed_out" else "FAILED"))

    n_with_reg = sum(1 for r in results if r["n_regressed"])
    reg_groups = [g for g in groups if any(r["n_regressed"] for r in g)]
    print("\n  {0} distinct root cause(s) across {1} test(s) with regressions."
          .format(len(reg_groups), n_with_reg))
    for i, g in enumerate(reg_groups, 1):
        names = ", ".join(os.path.basename(r["source"] or "?") for r in g)
        pd = (g[0].get("program_diff") or {})
        print("\n  [{0}] {1} test(s): {2}".format(i, len(g), names))
        print("      program: {0}".format(pd.get("headline", "n/a")))
        fd = pd.get("first_difference")
        if fd:
            print("      first divergence: {0} -> {1}".format(fd.get("old"), fd.get("new")))
        for ex in g[0].get("explanations", [])[:1]:
            print("      confidence: {0}".format(ex.get("confidence")))
            print("      verdict: {0}".format(ex.get("verdict")))


def build_rollup(results, groups):
    return {
        "tests": [{"source": r["source"], "outdir": r["outdir"],
                   "regressed": r["n_regressed"],
                   "program_status": (r.get("program_diff") or {}).get("status")}
                  for r in results],
        "groups": [{
            "tests": [r["source"] for r in g],
            "program_status": (g[0].get("program_diff") or {}).get("status"),
            "program_headline": (g[0].get("program_diff") or {}).get("headline"),
            "first_difference": (g[0].get("program_diff") or {}).get("first_difference"),
            "confidence": (g[0]["explanations"][0].get("confidence")
                           if g[0].get("explanations") else None),
            "verdict": (g[0]["explanations"][0].get("verdict")
                        if g[0].get("explanations") else None),
        } for g in groups if any(r["n_regressed"] for r in g)],
    }


# --- CLI ---------------------------------------------------------------------

def _parse_env(pairs):
    env = {}
    for kv in pairs or []:
        if "=" in kv:
            k, v = kv.split("=", 1)
            env[k] = v
    return env


def _outdir_for(base, source):
    stem = os.path.splitext(os.path.basename(source))[0]
    return os.path.join(base, re.sub(r"[^A-Za-z0-9_.-]", "_", stem))


def main(argv):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--old-clam", required=True, metavar="clam.py",
                   help="clam.py of the OLD/baseline version (assert passed here)")
    p.add_argument("--new-clam", required=True, metavar="clam.py",
                   help="clam.py of the NEW version (assert may fail here)")
    p.add_argument("--old-label", default="old")
    p.add_argument("--new-label", default="new")
    p.add_argument("--outdir", default="./clam-compare-out",
                   help="directory for all intermediate + result artifacts")
    p.add_argument("--old-env", action="append", default=[], metavar="KEY=VAL",
                   help="env var for the OLD clam run (repeatable), e.g. "
                        "--old-env CLANG=/opt/homebrew/opt/llvm@14/bin/clang-14")
    p.add_argument("--new-env", action="append", default=[], metavar="KEY=VAL",
                   help="env var for the NEW clam run (repeatable)")
    p.add_argument("--producer", choices=("auto", "ocrab", "ojson-llm"),
                   default="auto",
                   help="how each side's report is produced (default: auto, the "
                        "lowest common producer across the two sides)")
    p.add_argument("--timeout", type=float, default=None, metavar="SECS",
                   help="kill each clam invocation (and its whole process "
                        "group) after SECS seconds. Reported as 'timed out', "
                        "distinct from a failed run; in batch mode the run "
                        "continues to the next program")
    p.add_argument("--no-program-diff", action="store_true",
                   help="skip the phase-0 program-identity check")
    p.add_argument("--source", action="append", default=[], metavar="FILE.c",
                   help="program to analyze (repeatable); enables batch mode. "
                        "Leave the source out of the shared args when using it.")
    p.add_argument("--lit-dir", metavar="DIR", default=None,
                   help="analyze every .c/.cc file in DIR (batch mode)")
    p.add_argument("--from-lit-run", metavar="FILE", default=None,
                   help="take the shared clam args from FILE's lit '// RUN:' line")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("shared", nargs=argparse.REMAINDER,
                   help="after '--': the shared clam options + source file")
    args = p.parse_args(argv[1:])

    if args.timeout is not None and args.timeout <= 0:
        p.error("--timeout must be positive")

    shared = args.shared[1:] if args.shared and args.shared[0] == "--" else args.shared

    if args.from_lit_run:
        try:
            extracted, raw = parse_lit_run(args.from_lit_run)
        except (OSError, ValueError) as exc:
            p.error(str(exc))
        print("Extracted from {0}:\n  RUN: {1}\n  args: {2}\n"
              .format(args.from_lit_run, raw, " ".join(extracted)))
        warn_unresolved_substitutions(extracted)
        shared = extracted + list(shared)

    if not shared:
        p.error("no shared clam command line given after '--' (or via --from-lit-run)")

    shared, dropped = strip_managed(shared)
    if dropped:
        print("note: dropping options this driver manages itself: {0}\n"
              .format(" ".join(dropped)))
    warn_missing_word_size(shared)

    sources = list(args.source)
    if args.lit_dir:
        for ext in ("*.c", "*.cc", "*.cpp"):
            sources.extend(sorted(glob.glob(os.path.join(args.lit_dir, ext))))
    batch = bool(sources)

    old_p, new_p, why = resolve_producers(args.producer, args.old_clam, args.new_clam)
    print("Producers: old={0} new={1}  ({2})".format(old_p, new_p, why))
    if old_p != new_p:
        print("WARNING: the two sides use different producers. Their "
              "abstract-state syntaxes differ, so a fact absent on one side may "
              "be unrepresentable there rather than unproven.")
    print()

    os.makedirs(args.outdir, exist_ok=True)

    if not batch:
        result = run_one(args, shared, args.outdir, (old_p, new_p))
        print("\nArtifacts in {0}".format(os.path.abspath(args.outdir)))
        if result["status"] != "ok":
            return _exit_for([result["status"]])
        return EXIT_REGRESSIONS if result["n_regressed"] else EXIT_OK

    results, failures = [], []
    for src in sources:
        print("\n" + "#" * 78)
        print("# {0}".format(src))
        print("#" * 78)
        outdir = _outdir_for(args.outdir, src)
        result = run_one(args, list(shared) + [src], outdir, (old_p, new_p), src)
        if result["status"] != "ok":
            failures.append((src, result["status"]))
            continue
        results.append(result)

    if not results:
        print("\nAborting: no source produced a usable comparison.")
        return _exit_for([st for _, st in failures])

    groups = group_results(results)
    print_batch_summary(results, groups, failures)
    rollup = build_rollup(results, groups)
    rollup["failed"] = [{"source": s, "status": st} for s, st in failures]
    J.dump(rollup, os.path.join(args.outdir, "rollup.json"))
    print("\nArtifacts in {0}".format(os.path.abspath(args.outdir)))
    if failures:
        for status, title in (("timed_out", "timed out"), ("failed", "failed to run")):
            named = [s for s, st in failures if st == status]
            if named:
                print("NOTE: {0} source(s) {1}: {2}".format(
                    len(named), title, ", ".join(named)))
        return _exit_for([st for _, st in failures])
    return EXIT_REGRESSIONS if any(r["n_regressed"] for r in results) else EXIT_OK


def _exit_for(statuses):
    """Exit code for a run in which some comparison did not complete.

    A hard failure outranks a timeout: a rejected command line needs fixing,
    while a timeout only needs a larger budget.
    """
    if any(st == "failed" for st in statuses):
        return EXIT_TOOL_ERROR
    return EXIT_TIMEOUT if any(st == "timed_out" for st in statuses) else EXIT_TOOL_ERROR


def cli():
    """Console-script entry point (see [project.scripts] in pyproject.toml)."""
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
