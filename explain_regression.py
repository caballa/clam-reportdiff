#!/usr/bin/env python3
"""
Explain WHY an assertion that used to be proven now fails, by comparing the two
runs' abstract states at the failing assertion.

Given two LLM-JSON runs (old = where it passed, new = where it fails), for every
regressed assertion this produces:

  1. A DETERMINISTIC diff (no LLM): the set of abstract facts about the
     variables-of-influence that the OLD run knew and the NEW run lost. Losing
     the fact(s) that entailed the assertion is, in the overwhelming majority of
     cases, the direct reason the proof no longer goes through.

  2. An LLM BUNDLE: a compact, self-contained JSON (--bundle FILE) carrying the
     assertion, both full invariants, both projections, the variables of
     influence and the computed fact delta -- everything an LLM needs to narrate
     the root cause without access to the original crab output.

Usage:
  explain_regression.py --old OLD.json --new NEW.json [--bundle BUNDLE.json] \\
                        [--id N] [-v]
"""

import sys
import os
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J
import compare_results as C


def _facts(sliced):
    """Normalised set of atomic facts from a projected invariant string."""
    if sliced is None:
        return set(), None
    s = sliced.strip()
    if s in ("_|_", "top", "") or s.startswith("top ("):
        return set(), s
    facts = set()
    for c in J.split_clauses(s):
        facts.add("".join(c.split()))  # drop all whitespace for stable compare
    return facts, None


def explain_one(entry):
    """Build an explanation dict for a single regressed assertion entry
    (an entry as produced by compare_results._entry, with old/new briefs)."""
    old, new = entry["old"], entry["new"]
    old_facts, old_note = _facts(old["invariant_sliced"])
    new_facts, new_note = _facts(new["invariant_sliced"])

    lost = sorted(old_facts - new_facts)
    gained = sorted(new_facts - old_facts)

    # a compact deterministic verdict
    if new_note == "_|_":
        verdict = ("The new run reaches this assertion with an empty (bottom) "
                   "state, i.e. it considers the point unreachable/contradictory "
                   "-- unexpected precision loss upstream.")
    elif lost:
        verdict = ("The new run no longer infers {0} fact(s) about the variables "
                   "of influence that the old run had: {1}. Losing these is the "
                   "direct reason the assertion can no longer be proven."
                   .format(len(lost), ", ".join(lost)))
    elif not old_facts and not new_facts:
        verdict = ("Neither run has voi-relevant facts recorded; the difference "
                   "likely lies outside the tracked variables of influence "
                   "(check the full invariants in the bundle).")
    else:
        verdict = ("No voi-relevant fact was lost; the regression is not "
                   "explained by the projected state alone -- inspect the full "
                   "invariants and the constraint definition in the bundle.")

    return {
        "id": entry["id"],
        "function": entry["function"],
        "location": entry["location"],
        "constraint": entry["constraint"],
        "old_result": old["result"],
        "new_result": new["result"],
        "variables_of_influence": new["variables_of_influence"] or old["variables_of_influence"],
        "facts_lost": lost,
        "facts_gained": gained,
        "old_invariant_projected": old["invariant_sliced"],
        "new_invariant_projected": new["invariant_sliced"],
        "verdict": verdict,
    }


def explain(old_report, new_report, only_id=None):
    diff = C.compare(old_report, new_report)
    # enrich bundles with the FULL (unprojected) invariants, looked up by id
    old_full = J.index_by_id(old_report)
    new_full = J.index_by_id(new_report)

    explanations = []
    for entry in diff["regressed"]:
        if only_id is not None and entry["id"] != only_id:
            continue
        ex = explain_one(entry)
        # attach the full (unprojected) entry AND exit invariants so an LLM can
        # reason semantically when the voi projection is thin.
        if entry["id"] in old_full:
            oa = old_full[entry["id"]][1]
            ex["old_invariant_full"] = oa.get("invariant")
            ex["old_invariant_exit_full"] = oa.get("invariant_exit")
        if entry["id"] in new_full:
            na = new_full[entry["id"]][1]
            ex["new_invariant_full"] = na.get("invariant")
            ex["new_invariant_exit_full"] = na.get("invariant_exit")
        explanations.append(ex)
    return diff, explanations


def print_human(explanations):
    if not explanations:
        print("No regressed assertions to explain.")
        return
    for ex in explanations:
        print("=" * 78)
        print("Assertion id={0}  {1}".format(ex["id"], ex["location"]))
        print("  function   : {0}".format(ex["function"]))
        print("  constraint : {0}".format(ex["constraint"]))
        print("  status     : {0} (old)  ->  {1} (new)".format(
            ex["old_result"], ex["new_result"]))
        print("  variables of influence: {0}".format(
            ", ".join(ex["variables_of_influence"]) or "(none)"))
        print("\n  facts known BEFORE (old, voi-projected):")
        print("    {0}".format(ex["old_invariant_projected"]))
        print("  facts known NOW    (new, voi-projected):")
        print("    {0}".format(ex["new_invariant_projected"]))
        if ex["facts_lost"]:
            print("\n  >> LOST facts (present old, absent new):")
            for f in ex["facts_lost"]:
                print("       - {0}".format(f))
        if ex["facts_gained"]:
            print("  << gained facts (absent old, present new):")
            for f in ex["facts_gained"]:
                print("       + {0}".format(f))
        print("\n  VERDICT: {0}".format(ex["verdict"]))
    print("=" * 78)


def main(argv):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--old", required=True, metavar="OLD.json",
                   help="run where the assertion passed")
    p.add_argument("--new", required=True, metavar="NEW.json",
                   help="run where the assertion fails")
    p.add_argument("--id", type=int, default=None,
                   help="only explain this assertion id")
    p.add_argument("--bundle", metavar="BUNDLE.json", default=None,
                   help="write the LLM-consumable bundle here")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv[1:])

    diff, explanations = explain(J.load(args.old), J.load(args.new), args.id)
    for w in diff["warnings"]:
        sys.stderr.write("WARNING: " + w + "\n")
    print_human(explanations)

    if args.bundle:
        bundle = {
            "old_source": diff["old_source"], "new_source": diff["new_source"],
            "old_generator": diff["old_generator"],
            "new_generator": diff["new_generator"],
            "warnings": diff["warnings"],
            "regressions": explanations,
            "how_to_read": (
                "Each regression lists an assertion that was proven in the old "
                "run and fails in the new one. 'facts_lost' are the abstract "
                "facts over the variables_of_influence that the old run inferred "
                "and the new run did not; they are the most likely root cause. "
                "The *_invariant_full fields give the complete abstract state at "
                "the assertion's block for deeper analysis."),
        }
        J.dump(bundle, args.bundle)
        print("\nWrote LLM bundle to {0}".format(args.bundle))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass
