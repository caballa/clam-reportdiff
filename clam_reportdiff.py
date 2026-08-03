#!/usr/bin/env python3
"""
One-command driver to compare two Clam versions (e.g. clam 14 vs clam 15) on the
SAME program and explain any assertion that regressed (was proven, now fails).

It runs both clam.py's for you, obtains an LLM-JSON report from each, diffs them
by assertion id, and explains every regression (deterministic fact-loss diff +
an LLM-consumable bundle).

How each report is obtained is auto-selected per version:
  * if the clam supports --ojson-llm (clam 15+), it is used directly -- native,
    no text parsing;
  * otherwise (a frozen clam 14 that only has --ocrab) the driver adds
    --ocrab + --crab-print-invariants + --crab-print-voi and converts the
    resulting .crabir with ocrab_to_json.py.

Everything is written under --outdir so a human can inspect each stage:
  <label>.log (clam output), <label>.crabir (only in --ocrab mode),
  <label>.json (the LLM-JSON report), diff.json, bundle.json.

Usage:
  clam_reportdiff.py \\
      --old-clam /path/to/clam14/install-release/bin/clam.py \\
      --new-clam /path/to/clam15/install-release/bin/clam.py \\
      --outdir   ./cmp-out \\
      -- -O0 --crab-inter --crab-track=sing-mem --crab-dom=int \\
         --crab-check=assert /path/to/test.c

Everything after '--' is the shared clam command line (options + source file),
passed verbatim to BOTH clam versions. Use --crab-inter for variables-of-influence.
"""

import sys
import os
import glob
import json
import argparse
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J
import ocrab_to_json
import compare_results as C
import explain_regression as E

# Options the --ocrab (frozen-clam) path needs; the native --ojson-llm path
# does not need these (the C++ writer computes voi/invariants itself).
OCRAB_REQUIRED = ["--crab-print-invariants=true", "--crab-print-voi=true"]

# Options this driver manages itself and therefore strips from the user args.
MANAGED_PREFIXES = ("--ocrab", "-ocrab", "--ojson", "-ojson", "--ojson-llm",
                    "-ojson-llm", "--crab-print-invariants", "--crab-print-voi")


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


def supports_ojson_llm(clam_py):
    """True if this clam.py exposes the --ojson-llm option."""
    try:
        out = subprocess.run([sys.executable, clam_py, "--help"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=60).stdout.decode("utf-8", "replace")
    except Exception:
        return False
    return "ojson-llm" in out


def _run(cmd, logf, env_overrides):
    env = dict(os.environ)
    env.update(env_overrides or {})
    if env_overrides:
        print("    env: " + " ".join("{0}={1}".format(k, v)
                                     for k, v in env_overrides.items()))
    print("    " + " ".join(cmd))
    with open(logf, "w") as log:
        proc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
    print("    exit={0}  log={1}".format(proc.returncode, logf))
    return proc.returncode


def get_report(label, clam_py, shared_args, outdir, verbose, env_overrides=None):
    """Run one clam version and return its LLM-JSON report (or None on failure)."""
    logf = os.path.join(outdir, label + ".log")
    jpath = os.path.join(outdir, label + ".json")
    native = supports_ojson_llm(clam_py)
    mode = "--ojson-llm (native)" if native else "--ocrab + convert"
    print("[{0}] clam={1}\n       mode: {2}".format(label, clam_py, mode))

    for stale in glob.glob(os.path.join(outdir, label + "*.crabir")) + \
            glob.glob(os.path.join(outdir, label + "*.json")):
        os.remove(stale)

    if native:
        cmd = [sys.executable, clam_py] + list(shared_args) + ["--ojson-llm=" + jpath]
        if _run(cmd, logf, env_overrides) != 0 and \
                not glob.glob(os.path.join(outdir, label + "*.json")):
            return _fail(label, logf, verbose)
        produced = sorted(glob.glob(os.path.join(outdir, label + "*.json")))
        if not produced:
            return _fail(label, logf, verbose)
        report = _merge_reports([J.load(p) for p in produced], "clam --ojson-llm")
    else:
        crabir = os.path.join(outdir, label + ".crabir")
        cmd = [sys.executable, clam_py] + list(shared_args) + OCRAB_REQUIRED + \
            ["--ocrab=" + crabir]
        _run(cmd, logf, env_overrides)
        produced = sorted(glob.glob(os.path.join(outdir, label + "*.crabir")))
        if not produced:
            return _fail(label, logf, verbose)
        if len(produced) > 1 or produced[0] != crabir:  # intra: per-function files
            with open(crabir, "w") as out:
                for f in produced:
                    with open(f) as part:
                        out.write(part.read())
                    if f != crabir:
                        os.remove(f)
        report = ocrab_to_json.convert(crabir)

    report["source"] = clam_py
    J.dump(report, jpath)
    _report_diagnostics(label, report, jpath)
    return report


def _fail(label, logf, verbose):
    print("    ERROR: [{0}] produced no analysis output. See {1}".format(label, logf))
    if verbose and os.path.exists(logf):
        with open(logf) as log:
            sys.stdout.write(log.read())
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
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("shared", nargs=argparse.REMAINDER,
                   help="after '--': the shared clam options + source file")
    args = p.parse_args(argv[1:])

    shared = args.shared[1:] if args.shared and args.shared[0] == "--" else args.shared
    if not shared:
        p.error("no shared clam command line given after '--'")
    shared, dropped = strip_managed(shared)
    if dropped:
        print("note: dropping options this driver manages itself: {0}\n"
              .format(" ".join(dropped)))

    def parse_env(pairs):
        env = {}
        for kv in pairs:
            if "=" not in kv:
                p.error("--*-env expects KEY=VAL, got: {0}".format(kv))
            k, v = kv.split("=", 1)
            env[k] = v
        return env

    os.makedirs(args.outdir, exist_ok=True)

    old_report = get_report(args.old_label, args.old_clam, shared, args.outdir,
                            args.verbose, parse_env(args.old_env))
    print()
    new_report = get_report(args.new_label, args.new_clam, shared, args.outdir,
                            args.verbose, parse_env(args.new_env))
    if old_report is None or new_report is None:
        print("\nAborting: one of the clam runs did not produce a report.")
        return 2
    print()

    diff = C.compare(old_report, new_report)
    J.dump(diff, os.path.join(args.outdir, "diff.json"))
    C.print_summary(diff, args.verbose)

    _, explanations = E.explain(old_report, new_report)
    if explanations:
        print()
        E.print_human(explanations)
        J.dump({"old_source": diff["old_source"], "new_source": diff["new_source"],
                "warnings": diff["warnings"], "regressions": explanations},
               os.path.join(args.outdir, "bundle.json"))

    print("\nArtifacts in {0}".format(os.path.abspath(args.outdir)))
    return 1 if diff["regressed"] else 0


def cli():
    """Console-script entry point (see [project.scripts] in pyproject.toml)."""
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
