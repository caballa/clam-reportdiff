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
import crabir_program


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


def _is_bottom(text):
    """True if an abstract state string denotes bottom (unreachable)."""
    if text is None:
        return False
    s = text.strip()
    return s.startswith("_|_") or s in ("{false}", "false")


def explain_one(entry, old_a=None, new_a=None):
    """Build an explanation dict for a single regressed assertion entry
    (an entry as produced by compare_results._entry, with old/new briefs).

    `old_a` / `new_a` are the full assertion records when available; they carry
    the unprojected entry and exit invariants, which are what distinguish an
    expected bottom from an anomalous one and what the operand closure is
    computed over.
    """
    old, new = entry["old"], entry["new"]
    old_facts, _old_note = _facts(old["invariant_sliced"])
    new_facts, _new_note = _facts(new["invariant_sliced"])

    raw_lost = sorted(old_facts - new_facts)
    raw_gained = sorted(new_facts - old_facts)

    # Region ids are renumbered across clam versions, which turns one real
    # fact into one spurious "lost" and one spurious "gained". Pair those off
    # before drawing any conclusion from the delta.
    renamed, lost, gained, consistent = J.detect_region_renaming(raw_lost, raw_gained)

    # Only claim causation when a lost fact actually mentions something the
    # constraint depends on. The closure is an over-approximation, so failing
    # this test is strong evidence that the cause lies elsewhere.
    inv_for_closure = (new_a or {}).get("invariant_exit") or \
        (new_a or {}).get("invariant") or new["invariant_sliced"]
    closure = J.operand_closure(entry.get("constraint", ""), inv_for_closure)
    relevant = [f for f in lost if any(J.mentions(f, v) for v in closure)]

    entry_bottom = _is_bottom((new_a or {}).get("invariant"))
    exit_bottom = _is_bottom((new_a or {}).get("invariant_exit"))

    if entry_bottom:
        verdict = ("The new run reaches this assertion's block with an empty "
                   "(bottom) ENTRY state, i.e. it considers the block "
                   "unreachable -- unexpected precision loss upstream.")
        confidence = "high"
    elif relevant:
        verdict = ("The new run no longer infers {0} fact(s) over the "
                   "constraint's operands that the old run had: {1}. That is "
                   "the most likely direct reason the assertion can no longer "
                   "be proven.".format(len(relevant), ", ".join(relevant)))
        confidence = "high"
    elif lost:
        verdict = ("{0} fact(s) were lost ({1}), but none of them mention the "
                   "constraint's operands ({2}); the cause is likely upstream "
                   "of this block rather than in these facts."
                   .format(len(lost), ", ".join(lost),
                           ", ".join(sorted(closure)) or "unknown"))
        confidence = "low"
    elif not old_facts and not new_facts:
        verdict = ("Neither run has voi-relevant facts recorded; the difference "
                   "likely lies outside the tracked variables of influence "
                   "(check the full invariants in the bundle).")
        confidence = "low"
    else:
        verdict = ("No voi-relevant fact was lost; the regression is not "
                   "explained by the projected state alone -- inspect the full "
                   "invariants and the constraint definition in the bundle.")
        confidence = "low"

    # Bottom at block EXIT after a FAIL is the expected shape, not an anomaly:
    # the assert's assumed constraint is contradictory with what was proven.
    if exit_bottom and new["result"] == "FAIL" and not entry_bottom:
        verdict += (" (Bottom at block exit is expected after a failing assert "
                    "-- the assumed constraint contradicts the inferred state "
                    "-- and is not itself an anomaly.)")
    if renamed:
        verdict += (" {0} further fact(s) differ only in region naming and were "
                    "ignored{1}.".format(len(renamed),
                                         "" if consistent else
                                         " (renaming is not a clean bijection)"))

    return {
        "id": entry["id"],
        "function": entry["function"],
        "location": entry["location"],
        "constraint": entry["constraint"],
        "old_result": old["result"],
        "new_result": new["result"],
        "variables_of_influence": new["variables_of_influence"] or old["variables_of_influence"],
        "operand_closure": sorted(closure),
        "facts_lost": lost,
        "facts_gained": gained,
        "facts_lost_over_operands": relevant,
        "facts_renamed_only": [{"old": o, "new": n} for o, n in renamed],
        "region_renaming_consistent": consistent if renamed else None,
        "old_invariant_projected": old["invariant_sliced"],
        "new_invariant_projected": new["invariant_sliced"],
        "confidence": confidence,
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
        oa = old_full[entry["id"]][1] if entry["id"] in old_full else None
        na = new_full[entry["id"]][1] if entry["id"] in new_full else None
        ex = explain_one(entry, oa, na)
        # attach the full (unprojected) entry AND exit invariants so an LLM can
        # reason semantically when the voi projection is thin.
        if oa is not None:
            ex["old_invariant_full"] = oa.get("invariant")
            ex["old_invariant_exit_full"] = oa.get("invariant_exit")
        if na is not None:
            ex["new_invariant_full"] = na.get("invariant")
            ex["new_invariant_exit_full"] = na.get("invariant_exit")
        explanations.append(ex)
    return diff, explanations


# How a consumer (human or LLM) should read a bundle. Phase 0 comes first: if
# the programs differ, everything below it is downstream noise. The wording
# about facts_lost is deliberately hedged -- a set difference is not causation.
HOW_TO_READ = (
    "Read in this order. (1) program_diff: if 'clean' is false the two runs do "
    "NOT analyze the same program, and every invariant difference below is "
    "downstream of that -- diagnose the translation first; a non-clean program "
    "diff usually means a soundness bug in the frontend, not a precision "
    "regression. (2) producers_differ: if true, the two sides were produced by "
    "different writers whose abstract-state syntax differs, so a fact that "
    "appears absent on one side may be unrepresentable there rather than "
    "unproven. (3) Each entry in regressions: 'facts_lost' are facts the old "
    "run inferred over the variables_of_influence and the new run did not, "
    "after facts differing only in region numbering have been removed into "
    "'facts_renamed_only'. 'facts_lost_over_operands' is the subset that "
    "mentions the constraint's operand closure; 'confidence' is high only when "
    "that subset is non-empty. A lost fact is a correlate, not a proven cause. "
    "(4) The *_invariant_full fields give the complete abstract state at the "
    "assertion's block for deeper analysis."
)


def build_bundle(diff, explanations, program_diff=None, provenance=None,
                 producers_differ=False):
    """Assemble the LLM-consumable bundle.

    Single source of truth: both this module's CLI and clam_reportdiff.py's
    one-command driver go through here, so the two paths cannot drift.
    """
    bundle = {
        "old_source": diff.get("old_source"),
        "new_source": diff.get("new_source"),
        "old_generator": diff.get("old_generator"),
        "new_generator": diff.get("new_generator"),
        "producers_differ": bool(producers_differ),
        "warnings": list(diff.get("warnings", [])),
        "program_diff": program_diff,
        "provenance": provenance,
        "regressions": explanations,
        "how_to_read": HOW_TO_READ,
    }
    if producers_differ:
        bundle["warnings"].append(
            "The two reports come from different producers; absent facts may be "
            "unrepresentable in one side's syntax rather than unproven.")
    if program_diff is not None and not program_diff.get("clean", True):
        bundle["warnings"].append(
            "The two runs do not analyze the same program ({0}); invariant "
            "differences are downstream of that."
            .format(program_diff.get("status")))
    return bundle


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
            over = set(ex.get("facts_lost_over_operands") or [])
            print("\n  >> LOST facts (present old, absent new):")
            for f in ex["facts_lost"]:
                print("       - {0}{1}".format(
                    f, "   [over constraint operands]" if f in over else ""))
        if ex["facts_gained"]:
            print("  << gained facts (absent old, present new):")
            for f in ex["facts_gained"]:
                print("       + {0}".format(f))
        if ex.get("facts_renamed_only"):
            print("  ~~ {0} fact(s) differ only in region naming (ignored)"
                  .format(len(ex["facts_renamed_only"])))
        print("\n  VERDICT [confidence: {0}]: {1}".format(
            ex.get("confidence", "unknown"), ex["verdict"]))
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
    p.add_argument("--old-crabir", metavar="OLD.crabir", default=None,
                   help="old run's CrabIR; with --new-crabir, adds the phase-0 "
                        "program-identity diff to the bundle")
    p.add_argument("--new-crabir", metavar="NEW.crabir", default=None,
                   help="new run's CrabIR (see --old-crabir)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv[1:])

    diff, explanations = explain(J.load(args.old), J.load(args.new), args.id)
    for w in diff["warnings"]:
        sys.stderr.write("WARNING: " + w + "\n")
    print_human(explanations)

    if args.bundle:
        program_diff = None
        if args.old_crabir and args.new_crabir:
            program_diff = crabir_program.compare_files(args.old_crabir,
                                                        args.new_crabir)
        bundle = build_bundle(
            diff, explanations, program_diff=program_diff,
            producers_differ=(diff.get("old_generator") !=
                              diff.get("new_generator")))
        J.dump(bundle, args.bundle)
        print("\nWrote LLM bundle to {0}".format(args.bundle))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass
