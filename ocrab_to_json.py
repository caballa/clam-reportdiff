#!/usr/bin/env python3
"""
Convert a Clam --ocrab (.crabir) text file into the LLM-friendly JSON format
defined in crab_llm_json.py.

This exists so that a FROZEN clam version (e.g. clam 14, which will never get the
native --ojson-llm C++ option) can still be compared against a newer one: run
clam 14 with --ocrab and convert its output here; run clam 15 with --ojson-llm
directly. Both then speak the same JSON schema.

Recommended clam invocation to produce a .crabir with everything this needs
(debug info, invariants and variables-of-influence):

  clam.py -g prog.c --crab-inter --crab-check=assert \\
          --crab-print-invariants=true --crab-print-voi=true \\
          --ocrab=prog.crabir MORE_OPTS

Usage:
  ocrab_to_json.py prog.crabir [-o prog.json]
"""

import sys
import os
import re
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crab_llm_json as J


# --- regexes over the .crabir text ------------------------------------------

# Function declaration line, e.g.
#   "@V_1:int32 declare main()"
#   "(add5:int32,@V_17:arr(int)) declare compute1(@V_2:arr(int),...)"
RE_DECLARE = re.compile(r"\bdeclare\s+([^\s(]+)\s*\(")

# A basic-block label line, e.g. "entry:", "while.cond:", "__@bb_5:"
RE_LABEL = re.compile(r"^([^\s/(][^\s:]*):\s*$")

# The Result comment that precedes an assert, e.g.
#   "// loc(file=demo1.c line=20 col=3) id=1 Result:  OK"
#   "// loc(file=none line=-1 col=-1) id=4 Result:  FAIL -- num of warnings=1 "
RE_RESULT = re.compile(
    r"//\s*loc\(file=(?P<file>.*?)\s+line=(?P<line>-?\d+)\s+col=(?P<col>-?\d+)\)\s+"
    r"id=(?P<id>\d+)\s+Result:\s+(?P<res>OK|FAIL)(?P<detail>.*)$")

# The assert statement itself, e.g.
#   "assert(cmp7)   /* loc(file=demo1.c line=20 col=3) id=1 */;"
RE_ASSERT = re.compile(
    r"^\s*(?P<kind>assert|bool_assert|ref_assert|assert_ref)\((?P<cst>.*)\)\s*"
    r"/\*\s*loc\(file=(?P<file>.*?)\s+line=(?P<line>-?\d+)\s+col=(?P<col>-?\d+)\)\s+"
    r"id=(?P<id>\d+)\s*\*/\s*;")

# One line inside a VARIABLES-OF-INFLUENCE section, e.g.
#   "assert(cmp9) loc(file=demo1.c line=21 col=3) id=2 {call1; x.0; y.0}"
RE_VOI = re.compile(
    r"assert\((?P<cst>.*?)\)\s+loc\(file=(?P<file>.*?)\s+line=(?P<line>-?\d+)\s+"
    r"col=(?P<col>-?\d+)\)\s+id=(?P<id>\d+)\s+\{(?P<voi>.*?)\}")

# "num of safe=1 num of errors=0 num of warnings=1"
RE_COUNTS = re.compile(r"num of (safe|errors|warnings)=(\d+)")


def parse_voi_set(s):
    s = s.strip()
    if not s:
        return []
    return [v.strip() for v in s.split(";") if v.strip()]


def parse_counts(detail, result):
    counts = {"safe": 0, "error": 0, "warning": 0}
    for kind, n in RE_COUNTS.findall(detail or ""):
        counts[{"safe": "safe", "errors": "error", "warnings": "warning"}[kind]] += int(n)
    if result == "OK" and counts == {"safe": 0, "error": 0, "warning": 0}:
        counts["safe"] = 1
    return counts


def convert(infile):
    report = J.new_report("ocrab_to_json.py", source=infile)
    funcs = report["functions"]

    cur_fname = None
    cur_block = None
    # A block prints an INVARIANTS annotation right after its label (entry state)
    # and another at the end of the block (exit state). We keep both: an assert
    # usually sits at the end of its block, so the exit state is the one that
    # constrains its operands.
    block_invariant = {}          # (fname, block) -> entry invariant string
    block_exit_invariant = {}     # (fname, block) -> exit invariant string
    block_after_label = None      # block whose annotation we are still expecting
    # (block, id) -> voi list ; also id -> loc/constraint seen in a voi section
    voi_by_block = {}             # (fname, block, id) -> [vars]
    # collected asserts, in order, tagged with their containing block
    pending = []                  # list of dicts (raw assert records)

    with open(infile, "r") as fd:
        lines = fd.readlines()

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        m = RE_DECLARE.search(line)
        if m and "declare" in line and not stripped.startswith(("assert", "//")):
            cur_fname = m.group(1)
            funcs.setdefault(cur_fname, {"declaration": stripped, "assertions": []})
            cur_block = None
            i += 1
            continue

        m = RE_LABEL.match(line)
        if m and cur_fname is not None:
            cur_block = m.group(1)
            block_after_label = cur_block
            i += 1
            continue

        # A block-level /** ... **/ annotation (may span multiple lines).
        if stripped.startswith("/**"):
            block_lines = []
            # accumulate until we see the closing **/
            while i < n:
                block_lines.append(lines[i])
                if "**/" in lines[i]:
                    break
                i += 1
            i += 1
            ann = "".join(block_lines)
            _process_block_annotation(ann, cur_fname, block_after_label,
                                      block_invariant, block_exit_invariant,
                                      voi_by_block)
            continue

        # A Result comment: the next assert line belongs to it.
        m = RE_RESULT.search(line)
        if m and cur_fname is not None:
            rec = {
                "fname": cur_fname, "block": cur_block, "id": int(m.group("id")),
                "file": m.group("file"), "line": int(m.group("line")),
                "col": int(m.group("col")), "result": m.group("res"),
                "counts": parse_counts(m.group("detail"), m.group("res")),
                "constraint": "", "kind": "assert",
            }
            # look ahead for the matching assert statement (constraint + kind)
            j = i + 1
            while j < n and j <= i + 3:
                am = RE_ASSERT.match(lines[j])
                if am and int(am.group("id")) == rec["id"]:
                    rec["constraint"] = am.group("cst").strip()
                    rec["kind"] = am.group("kind")
                    break
                j += 1
            pending.append(rec)
            i += 1
            continue

        i += 1

    # Materialise assertion records, joining with invariants and voi.
    for rec in pending:
        fname = rec["fname"]
        a = J.new_assertion(rec["id"], file=rec["file"], line=rec["line"],
                            col=rec["col"], kind=rec["kind"],
                            constraint=rec["constraint"], result=rec["result"],
                            block=rec["block"] or "")
        a["counts"] = rec["counts"]
        inv = block_invariant.get((fname, rec["block"]))
        a["invariant"] = inv
        a["invariant_exit"] = block_exit_invariant.get((fname, rec["block"]))
        voi = voi_by_block.get((fname, rec["block"], rec["id"]))
        if voi is None:
            # fall back: any block's voi for this id (voi is a dataflow fact and
            # is often identical across blocks); prefer the containing block.
            for (f, _b, vid), vs in voi_by_block.items():
                if f == fname and vid == rec["id"]:
                    voi = vs
                    break
        a["variables_of_influence"] = voi or []
        funcs[fname]["assertions"].append(a)

    # stable order for clean diffs
    for fbody in funcs.values():
        fbody["assertions"].sort(key=lambda a: a["id"])
    # fill invariant_sliced (and any other derived fields) in one shared place
    J.enrich(report)
    return report


def _process_block_annotation(ann, fname, block, block_invariant,
                              block_exit_invariant, voi_by_block):
    if fname is None or block is None:
        return
    # INVARIANTS: <state up to a VARIABLES-OF-INFLUENCE marker or **/ >
    m = re.search(r"INVARIANTS:\s*(.*?)(?:\n\s*VARIABLES-OF-INFLUENCE:|\s*\*\*/)",
                  ann, re.DOTALL)
    if m:
        inv = m.group(1).strip()
        # First annotation of a block is the entry state; the last one is the
        # exit state (a block may print only one, in which case they coincide).
        block_invariant.setdefault((fname, block), inv)
        block_exit_invariant[(fname, block)] = inv
    for vm in RE_VOI.finditer(ann):
        key = (fname, block, int(vm.group("id")))
        voi_by_block[key] = parse_voi_set(vm.group("voi"))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("infile", metavar="FILE.crabir", help="a --ocrab output file")
    p.add_argument("-o", "--output", metavar="FILE.json", default=None,
                   help="output JSON (default: <infile>.json)")
    args = p.parse_args(argv[1:])

    report = convert(args.infile)
    out = args.output
    if out is None:
        root, _ = os.path.splitext(args.infile)
        out = root + ".json"
    J.dump(report, out)

    nass = sum(len(f["assertions"]) for f in report["functions"].values())
    nfail = sum(1 for _, a in J.iter_assertions(report) if a["result"] == "FAIL")
    sys.stderr.write("Wrote {0}: {1} function(s), {2} assertion(s), {3} failing\n"
                     .format(out, len(report["functions"]), nass, nfail))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        pass
