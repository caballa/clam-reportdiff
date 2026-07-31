#!/usr/bin/env python3
"""
Compare two Clam analysis runs (LLM-JSON format) on the SAME program and report
which assertions changed status -- in particular assertions that used to be
PROVEN and are now FAILING.

The canonical use case: an assertion is proven by clam 14 but fails with clam 15.
Produce a JSON with each run (see ocrab_to_json.py / clam --ojson-llm) and diff
them here.

Assertions are matched by their crab debug_info 'id' (the developer's chosen
identity). Ids present on only one side are reported separately so that any
instability of that assumption across versions is visible rather than silent.

Usage:
  compare_results.py --old OLD.json --new NEW.json [-o DIFF.json] [-v]
"""

import sys
import os
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J


def compare(old_report, new_report):
    old = J.index_by_id(old_report)
    new = J.index_by_id(new_report)

    result = {
        "old_source": old_report.get("source"),
        "new_source": new_report.get("source"),
        "old_generator": old_report.get("generator"),
        "new_generator": new_report.get("generator"),
        "regressed": [],     # OK -> FAIL   (the interesting case)
        "fixed": [],         # FAIL -> OK
        "changed_other": [], # any other status change (e.g. UNKNOWN involved)
        "unchanged": [],     # same status both sides
        "only_in_old": [],   # id disappeared in new run (possible id drift)
        "only_in_new": [],   # id appeared in new run (possible id drift)
    }

    for aid in sorted(set(old) | set(new)):
        in_old, in_new = aid in old, aid in new
        if in_old and not in_new:
            f, a = old[aid]
            result["only_in_old"].append(_entry(aid, f, old_a=a))
            continue
        if in_new and not in_old:
            f, a = new[aid]
            result["only_in_new"].append(_entry(aid, f, new_a=a))
            continue

        of, oa = old[aid]
        nf, na = new[aid]
        entry = _entry(aid, nf, old_a=oa, new_a=na)
        entry["function_mismatch"] = (of != nf)
        ores, nres = oa["result"], na["result"]
        if ores == nres:
            result["unchanged"].append(entry)
        elif ores == "OK" and nres == "FAIL":
            result["regressed"].append(entry)
        elif ores == "FAIL" and nres == "OK":
            result["fixed"].append(entry)
        else:
            result["changed_other"].append(entry)

    # heuristic: flag likely id drift so the id-only matching assumption is
    # not silently trusted.
    n_only = len(result["only_in_old"]) + len(result["only_in_new"])
    n_matched = len(result["unchanged"]) + len(result["regressed"]) + \
        len(result["fixed"]) + len(result["changed_other"])
    result["warnings"] = []
    if n_only and n_matched == 0:
        result["warnings"].append(
            "No assertion ids matched between the two runs. The id-based "
            "matching is likely invalid across these versions.")
    elif n_only > n_matched:
        result["warnings"].append(
            "More ids are unmatched ({0}) than matched ({1}); id-based "
            "matching may be unreliable across these versions."
            .format(n_only, n_matched))
    if any(e.get("function_mismatch") for e in
           result["regressed"] + result["fixed"] + result["unchanged"] +
           result["changed_other"]):
        result["warnings"].append(
            "Some matched ids belong to different function names in the two "
            "runs; treat those matches with caution.")
    return result


def _entry(aid, function, old_a=None, new_a=None):
    e = {"id": aid, "function": function}
    if old_a is not None:
        e["old"] = _brief(old_a)
    if new_a is not None:
        e["new"] = _brief(new_a)
    # a stable, human-facing location taken from whichever side we have
    src = new_a or old_a
    e["location"] = "{0}:{1}:{2}".format(src["file"], src["line"], src["col"])
    e["constraint"] = src["constraint"]
    return e


def _brief(a):
    return {
        "result": a["result"],
        "counts": a["counts"],
        "invariant_sliced": a["invariant_sliced"],
        "variables_of_influence": a["variables_of_influence"],
    }


def print_summary(diff, verbose):
    def hdr(t):
        print("\n" + t)
        print("-" * len(t))

    print("Comparing:")
    print("  old: {0}  [{1}]".format(diff["old_source"], diff["old_generator"]))
    print("  new: {0}  [{1}]".format(diff["new_source"], diff["new_generator"]))

    for w in diff["warnings"]:
        print("WARNING: " + w)

    print("\nSummary:")
    print("  regressed (OK -> FAIL): {0}".format(len(diff["regressed"])))
    print("  fixed     (FAIL -> OK): {0}".format(len(diff["fixed"])))
    print("  other status changes  : {0}".format(len(diff["changed_other"])))
    print("  unchanged             : {0}".format(len(diff["unchanged"])))
    print("  only in old run       : {0}".format(len(diff["only_in_old"])))
    print("  only in new run       : {0}".format(len(diff["only_in_new"])))

    if diff["regressed"]:
        hdr("REGRESSED assertions (were proven, now fail)")
        for e in diff["regressed"]:
            print("  id={0} {1}  {2}  [{3}]".format(
                e["id"], e["location"], e["constraint"], e["function"]))
            if verbose:
                print("      old voi-invariant: {0}".format(e["old"]["invariant_sliced"]))
                print("      new voi-invariant: {0}".format(e["new"]["invariant_sliced"]))

    if verbose and diff["fixed"]:
        hdr("FIXED assertions (were failing, now proven)")
        for e in diff["fixed"]:
            print("  id={0} {1}  {2}".format(e["id"], e["location"], e["constraint"]))

    if diff["only_in_old"] or diff["only_in_new"]:
        hdr("Unmatched ids (possible id drift across versions)")
        for e in diff["only_in_old"]:
            print("  only in OLD: id={0} {1} {2}".format(e["id"], e["location"], e["constraint"]))
        for e in diff["only_in_new"]:
            print("  only in NEW: id={0} {1} {2}".format(e["id"], e["location"], e["constraint"]))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--old", required=True, metavar="OLD.json",
                   help="baseline run (e.g. clam 14, where the assert passed)")
    p.add_argument("--new", required=True, metavar="NEW.json",
                   help="new run (e.g. clam 15, where the assert may fail)")
    p.add_argument("-o", "--output", metavar="DIFF.json", default=None,
                   help="write the full machine-readable diff here")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv[1:])

    diff = compare(J.load(args.old), J.load(args.new))
    print_summary(diff, args.verbose)
    if args.output:
        J.dump(diff, args.output)
        print("\nWrote machine-readable diff to {0}".format(args.output))
    # exit code 1 if there are regressions (handy in scripts / CI)
    return 1 if diff["regressed"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass
