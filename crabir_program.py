#!/usr/bin/env python3
"""
Program identity: are the two runs analyzing the SAME CrabIR program?

The invariant diff in explain_regression.py can only ever say "a fact was
lost", so it describes every divergence as a precision regression. That is the
wrong diagnosis when the two Clam versions translated the source into different
CrabIR -- there the analysis is fine and the *translation* is broken, which is
a soundness bug and the more serious finding.

This module answers that question first, from the .crabir text both sides can
always produce:

  * strip the /** INVARIANTS: ... **/ annotations, comments and blank lines,
    leaving the statement list -- the program itself;
  * canonicalize region ids positionally, so that renumbering across versions
    (@V_9 here, @V_3 there) does not masquerade as a real difference (#4);
  * diff the statement lists and classify the result.

"Same shape, different constants" is the strongest possible signal and gets its
own headline: it is what a wrong byte offset in the frontend looks like.

Usage:
  crabir_program.py OLD.crabir NEW.crabir [-o PROGDIFF.json]
"""

import sys
import os
import re
import difflib
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J

RE_DECLARE = re.compile(r"\bdeclare\s+([^\s(]+)\s*\(")
RE_LABEL = re.compile(r"^([^\s/(][^\s:]*):\s*$")

# An integer literal, but not the trailing digits of an identifier such as
# "i.0", "call14" or "@V_5" -- those are names, not constants.
RE_INT_LITERAL = re.compile(r"(?<![A-Za-z0-9_.@])-?\d+(?![A-Za-z0-9_.@])")

# Inline debug-info comments: "assert(cmp7) /* loc(file=a.c line=20 col=3) id=1 */;"
RE_INLINE_COMMENT = re.compile(r"/\*.*?\*/")

# Canonical region names produced by canonicalize(); J.region_blind only knows
# about the raw @V_n form, so masking canonicalized text needs both.
RE_CANON_REGION = re.compile(r"@R_\d+")

STATUS_HEADLINES = {
    "identical": "programs are identical -- differences are genuinely in the analysis",
    "renaming_only": "programs identical modulo region renaming -- differences are "
                     "genuinely in the analysis",
    "constants_differ": "SAME statements, DIFFERENT constants -- the two runs do not "
                        "analyze the same program",
    "region_operands_differ": "same statements, different region operands -- the two "
                              "runs do not analyze the same program",
    "statement_count_differs": "different number of statements -- the two runs do not "
                               "analyze the same program",
    "statements_differ": "statements differ -- the two runs do not analyze the same "
                         "program",
}

CLEAN = ("identical", "renaming_only")


def _strip_annotations(lines):
    """Drop /** ... **/ blocks, // comments and blank lines."""
    out, in_ann = [], False
    for raw in lines:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if in_ann:
            if "**/" in stripped:
                in_ann = False
            continue
        if stripped.startswith("/**"):
            if "**/" not in stripped:
                in_ann = True
            continue
        if not stripped or stripped.startswith("//"):
            continue
        out.append(stripped)
    return out


def extract_program(path_or_lines):
    """Parse a .crabir into {function_name: [statement, ...]}.

    Block labels are kept as statements: losing or gaining a basic block is a
    real structural difference and should show up in the diff.
    """
    if isinstance(path_or_lines, str):
        with open(path_or_lines, "r") as fd:
            lines = fd.readlines()
    else:
        lines = list(path_or_lines)

    funcs, cur = {}, None
    for stripped in _strip_annotations(lines):
        m = RE_DECLARE.search(stripped)
        if m and not stripped.startswith("assert"):
            cur = m.group(1)
            funcs.setdefault(cur, [])
            continue
        if cur is None:
            continue
        stmt = RE_INLINE_COMMENT.sub("", stripped).strip()
        stmt = re.sub(r"\s+", " ", stmt)
        # removing an inline comment leaves "assert(cmp14) ;" -- normalize, or a
        # run that printed debug info would differ from one that did not
        stmt = re.sub(r"\s+([;,)\]])", r"\1", stmt)
        if stmt:
            funcs[cur].append(stmt)
    return funcs


def canonicalize(funcs):
    """Relabel region ids positionally, per program (see J.build_region_map)."""
    flat = [s for name in sorted(funcs) for s in funcs[name]]
    mapping = J.build_region_map(flat)
    return ({name: [J.canonicalize_regions(s, mapping) for s in stmts]
             for name, stmts in funcs.items()}, mapping)


def _mask_constants(stmt):
    return RE_INT_LITERAL.sub("#", stmt or "")


def mask_regions(stmt):
    """Blank out region ids in either raw (@V_n) or canonical (@R_n) form."""
    return RE_CANON_REGION.sub("@R_?", J.region_blind(stmt or ""))


def mask_shape(stmt):
    """Blank out both region ids and integer constants: the statement's shape."""
    return _mask_constants(mask_regions(stmt))


def _classify(old_can, new_can, raw_equal):
    if old_can == new_can:
        return "identical" if raw_equal else "renaming_only"
    if len(old_can) != len(new_can):
        return "statement_count_differs"
    if [_mask_constants(s) for s in old_can] == [_mask_constants(s) for s in new_can]:
        return "constants_differ"
    if [mask_regions(s) for s in old_can] == [mask_regions(s) for s in new_can]:
        return "region_operands_differ"
    return "statements_differ"


def _diff_statements(fname, old_stmts, new_stmts):
    """Aligned differences between two statement lists, in program order."""
    diffs = []
    sm = difflib.SequenceMatcher(a=old_stmts, b=new_stmts, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        span = max(i2 - i1, j2 - j1)
        for k in range(span):
            diffs.append({
                "function": fname,
                "index": i1 + k,
                "old": old_stmts[i1 + k] if i1 + k < i2 else None,
                "new": new_stmts[j1 + k] if j1 + k < j2 else None,
            })
    return diffs


def compare_programs(old_funcs, new_funcs):
    """Diff two extracted programs and classify the result."""
    old_can, old_map = canonicalize(old_funcs)
    new_can, new_map = canonicalize(new_funcs)

    old_flat = [s for n in sorted(old_can) for s in old_can[n]]
    new_flat = [s for n in sorted(new_can) for s in new_can[n]]
    raw_equal = ([s for n in sorted(old_funcs) for s in old_funcs[n]] ==
                 [s for n in sorted(new_funcs) for s in new_funcs[n]])
    status = _classify(old_flat, new_flat, raw_equal)

    diffs = []
    for fname in sorted(set(old_can) | set(new_can)):
        diffs.extend(_diff_statements(fname, old_can.get(fname, []),
                                      new_can.get(fname, [])))

    return {
        "status": status,
        "headline": STATUS_HEADLINES[status],
        "clean": status in CLEAN,
        "old_statements": len(old_flat),
        "new_statements": len(new_flat),
        "old_functions": sorted(old_can),
        "new_functions": sorted(new_can),
        "region_renaming": (status == "renaming_only" or old_map != new_map),
        "differences": diffs,
        "first_difference": diffs[0] if diffs else None,
    }


def print_human(pd, limit=20):
    print("Phase 0: program identity")
    print("  CrabIR statements: {0} old / {1} new".format(
        pd["old_statements"], pd["new_statements"]))
    if pd["clean"]:
        print("  {0}".format(pd["headline"].upper()[:1] + pd["headline"][1:]))
        if pd["status"] == "renaming_only":
            print("  (region ids were renumbered across versions; ignored)")
        return
    print("  DIFFERENT: {0} statement(s) differ".format(len(pd["differences"])))
    print()
    for d in pd["differences"][:limit]:
        print("    - {0:<38} + {1}".format(d["old"] or "(absent)",
                                           d["new"] or "(absent)"))
    if len(pd["differences"]) > limit:
        print("    ... {0} more".format(len(pd["differences"]) - limit))
    fd = pd["first_difference"]
    if fd:
        print("\n  first divergence: {0}[{1}]  (earliest point, usually closest "
              "to the bug)".format(fd["function"], fd["index"]))
    print("\n  >> The two runs do not analyze the same program: {0}."
          .format(pd["headline"]))
    print("     Invariant differences below are downstream of this. Fix the")
    print("     translation before reading them.")


def compare_files(old_crabir, new_crabir):
    return compare_programs(extract_program(old_crabir), extract_program(new_crabir))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("old", metavar="OLD.crabir")
    p.add_argument("new", metavar="NEW.crabir")
    p.add_argument("-o", "--output", metavar="PROGDIFF.json", default=None)
    args = p.parse_args(argv[1:])

    pd = compare_files(args.old, args.new)
    print_human(pd)
    if args.output:
        J.dump(pd, args.output)
        print("\nWrote program diff to {0}".format(args.output))
    return 0 if pd["clean"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass
