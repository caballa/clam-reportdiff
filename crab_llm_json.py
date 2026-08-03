#!/usr/bin/env python3
"""
Shared definitions and helpers for the LLM-friendly Clam JSON format.

This module is the single source of truth for the JSON schema produced by:
  * ocrab_to_json.py    -- converts a --ocrab (.crabir) text file into this JSON
                           (used for FROZEN clam versions, e.g. clam 14, that do
                            not have the native --ojson-llm option)
  * clam --ojson-llm    -- the native C++ writer (clam 15+) emits the same schema

Both producers MUST agree on this schema so that compare_results.py and
explain_regression.py can consume either one interchangeably.

--------------------------------------------------------------------------------
SCHEMA (version 1.x)
--------------------------------------------------------------------------------
{
  "schema_version": "1.0",
  "generator": "ocrab_to_json.py" | "clam --ojson-llm",
  "source": "<path to the .crabir or .c that was analyzed>",   # best effort
  "functions": {
    "<function name>": {
      "declaration": "<the 'declare' line as printed by Crab>",
      "assertions": [
        {
          "id": <int>,                 # crab debug_info id (the join key)
          "file": "<source file>",     # from loc(...)
          "line": <int>,               # -1 if unknown
          "col": <int>,                # -1 if unknown
          "kind": "assert"|"ref_assert"|"bool_assert"|"assert",
          "constraint": "<constraint text as printed>",
          "result": "OK"|"FAIL"|"UNKNOWN",
          "counts": {"safe": <int>, "error": <int>, "warning": <int>},
          "block": "<crab basic block that contains the assert>",
          "invariant": "<abstract state that holds at entry of that block>",
          "variables_of_influence": ["v1", "v2", ...],
          "invariant_sliced": "<invariant projected onto the voi, best effort>"
        },
        ...
      ]
    },
    ...
  }
}
--------------------------------------------------------------------------------
Matching across versions is done by 'id' (per the developer's choice). See
compare_results.py for how id drift is detected and reported.
"""

import json
import re

SCHEMA_VERSION = "1.0"

# Characters that are part of a Crab identifier (variables look like
# x.0, call1, @V_17.smashed, tmp42, i.0, inc6, ...).
_IDENT = "A-Za-z0-9_.@"


def split_clauses(text):
    """Split an abstract-state string into atomic clauses.

    Splits on ',' and ';' but only at bracket depth 0, so that intervals
    like '[1, +oo]' or nested products '({..},{..})' are kept intact.
    """
    clauses = []
    depth = 0
    cur = []
    for ch in text:
        if ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch in ",;" and depth == 0:
            c = "".join(cur).strip()
            if c:
                clauses.append(c)
            cur = []
        else:
            cur.append(ch)
    c = "".join(cur).strip()
    if c:
        clauses.append(c)
    return clauses


def mentions(clause, var):
    """True if `clause` references identifier `var` as a whole token."""
    pat = r"(?<![" + _IDENT + r"])" + re.escape(var) + r"(?![" + _IDENT + r"])"
    return re.search(pat, clause) is not None


def project_invariant(invariant, voi):
    """Best-effort projection of an abstract state onto variables of interest.

    Domain-agnostic: keeps exactly the atomic clauses that mention at least
    one variable of influence. Returns a string, or the original invariant
    for the trivial states (_|_ / empty / top). Never raises.
    """
    if invariant is None:
        return None
    inv = invariant.strip()
    # bottom (unreachable) is rendered as "_|_" or as a single false constraint
    if inv in ("_|_", "{false}", "false"):
        return "_|_ (bottom / unreachable)"
    if inv in ("top", "{}", "") or not voi:
        return inv
    # The '(){}' characters only encode the product-domain nesting
    # (e.g. "({bool env}, {num env})"); the facts themselves live between
    # them. Flatten those grouping brackets to spaces so clauses split
    # cleanly, but keep '[]' so intervals like "[1, +oo]" stay intact.
    flat = re.sub(r"[(){}]", " ", inv)
    kept = [c for c in split_clauses(flat) if any(mentions(c, v) for v in voi)]
    if not kept:
        return "top (no voi-relevant facts)"
    return ", ".join(kept)


# Crab region identifiers: @V_9, @V_17.smashed, ...
RE_REGION = re.compile(r"@V_\d+")

# A Crab identifier token. Used to approximate the operand closure of a
# constraint; numbers and domain keywords are filtered out by _IDENT_STOP.
RE_IDENT_TOKEN = re.compile(r"[A-Za-z_@][" + _IDENT + r"]*")

_IDENT_STOP = frozenset(("true", "false", "top", "bot", "oo", "sz", "and", "or",
                         "not", "int", "bool", "ref", "arr", "region"))


def idents(text):
    """Identifier tokens in `text`, in first-appearance order, deduplicated."""
    out = []
    for m in RE_IDENT_TOKEN.finditer(text or ""):
        tok = m.group(0)
        if tok.lower() in _IDENT_STOP or tok in out:
            continue
        out.append(tok)
    return out


def region_blind(text):
    """`text` with every region id replaced by a placeholder.

    Two facts that differ only in region numbering share a region-blind form,
    which is what lets detect_region_renaming() tell renaming from a real delta.
    """
    return RE_REGION.sub("@V_?", text or "")


def canonicalize_regions(text, mapping):
    """Rewrite region ids in `text` through `mapping` (see build_region_map)."""
    return RE_REGION.sub(lambda m: mapping.get(m.group(0), m.group(0)), text or "")


def build_region_map(texts, prefix="@R_"):
    """Map each region id to a positional name, by order of first appearance.

    Region numbering is not stable across Clam versions:
    the same region can be @V_9 in one run and @V_3 in another, shifting every
    later id. Relabelling by structural position -- the order regions are first
    mentioned, which follows the function signature and allocation sites --
    makes the two runs comparable.
    """
    mapping, n = {}, 0
    for t in texts:
        for m in RE_REGION.finditer(t or ""):
            if m.group(0) not in mapping:
                n += 1
                mapping[m.group(0)] = "{0}{1}".format(prefix, n)
    return mapping


def detect_region_renaming(lost, gained):
    """Split a lost/gained fact delta into pure renamings and real changes.

    Pairs a lost fact with a gained fact when the two are identical except for
    region ids. Returns (pairs, real_lost, real_gained, consistent) where
    `pairs` is a list of (lost_fact, gained_fact) and `consistent` is True when
    the pairing induces a genuine bijection on region ids -- i.e. the delta
    really is nothing but a renaming, rather than a coincidence of shape.
    """
    buckets = {}
    for g in gained:
        buckets.setdefault(region_blind(g), []).append(g)

    pairs, real_lost = [], []
    for fact in lost:
        cands = buckets.get(region_blind(fact))
        if cands:
            pairs.append((fact, cands.pop(0)))
        else:
            real_lost.append(fact)
    real_gained = [g for bucket in buckets.values() for g in bucket]

    forward, backward, consistent = {}, {}, True
    for old_fact, g in pairs:
        lr, gr = RE_REGION.findall(old_fact), RE_REGION.findall(g)
        if len(lr) != len(gr):
            consistent = False
            continue
        for a, b in zip(lr, gr):
            if forward.setdefault(a, b) != b or backward.setdefault(b, a) != a:
                consistent = False
    return pairs, real_lost, real_gained, consistent


def operand_closure(constraint, invariant, max_rounds=8):
    """Variables the constraint plausibly depends on, from the report alone.

    Seeds with the identifiers in `constraint` and repeatedly pulls in
    identifiers that share an invariant clause with something already in the
    set, to fixpoint. The JSON report carries no def-use chains, so this is an
    approximation of the real operand closure (cmp15 -> call14 -> ...); it
    over-approximates, which is the safe direction when the closure is used to
    *withhold* a causal claim.
    """
    closure = set(idents(constraint))
    if not closure or not invariant:
        return closure
    flat = re.sub(r"[(){}]", " ", invariant)
    clauses = [(c, set(idents(c))) for c in split_clauses(flat)]
    for _ in range(max_rounds):
        grown = False
        for _c, vs in clauses:
            if vs & closure and not vs <= closure:
                closure |= vs
                grown = True
        if not grown:
            break
    return closure


def new_report(generator, source=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "generator": generator,
        "source": source,
        "functions": {},
    }


def new_assertion(id_, file="none", line=-1, col=-1, kind="assert",
                  constraint="", result="UNKNOWN", block=""):
    return {
        "id": id_,
        "file": file,
        "line": line,
        "col": col,
        "kind": kind,
        "constraint": constraint,
        "result": result,
        "counts": {"safe": 0, "error": 0, "warning": 0},
        "block": block,
        "invariant": None,       # abstract state at ENTRY of the assert's block
        "invariant_exit": None,  # abstract state at EXIT of the assert's block
        "variables_of_influence": [],
        "invariant_sliced": None,  # invariant projected onto the voi (see enrich)
    }


def iter_assertions(report):
    """Yield (function_name, assertion_dict) over the whole report."""
    for fname, fbody in report.get("functions", {}).items():
        for a in fbody.get("assertions", []):
            yield fname, a


def index_by_id(report):
    """Return {id: (function_name, assertion_dict)}.

    If the same id appears more than once (e.g. an assert re-checked under
    several calling contexts), the *worst* result wins (FAIL > UNKNOWN > OK)
    and the counts are summed, mirroring read_results.py semantics.
    """
    rank = {"FAIL": 2, "UNKNOWN": 1, "OK": 0}
    out = {}
    for fname, a in iter_assertions(report):
        aid = a["id"]
        if aid not in out:
            out[aid] = (fname, json.loads(json.dumps(a)))  # deep copy
            continue
        _, prev = out[aid]
        for k in ("safe", "error", "warning"):
            prev["counts"][k] += a["counts"].get(k, 0)
        if rank.get(a["result"], 1) > rank.get(prev["result"], 1):
            prev["result"] = a["result"]
            # keep the invariant/voi from the failing context: more useful
            prev["invariant"] = a["invariant"]
            prev["variables_of_influence"] = a["variables_of_influence"]
            prev["invariant_sliced"] = a["invariant_sliced"]
            prev["block"] = a["block"]
    return out


def enrich(report):
    """(Re)compute derived fields so every producer yields identical output.

    Currently: fill each assertion's 'invariant_sliced' by projecting its
    'invariant' onto its 'variables_of_influence'. This is done here, in one
    place, so that the --ocrab converter and the native C++ --ojson-llm writer
    do NOT each reimplement the projection (they only emit raw invariant + voi).
    Idempotent and safe to call on any report.
    """
    for _fname, a in iter_assertions(report):
        a.setdefault("invariant", None)
        a.setdefault("invariant_exit", None)
        a.setdefault("variables_of_influence", [])
        voi = a.get("variables_of_influence") or []
        # An assertion usually sits at the END of its block, so the EXIT
        # invariant is where its operands (the voi) are constrained. Project
        # onto the exit state first; fall back to the entry state if the exit
        # projection carries no voi-relevant facts.
        sliced_exit = project_invariant(a.get("invariant_exit"), voi)
        sliced_entry = project_invariant(a.get("invariant"), voi)
        a["invariant_sliced"] = sliced_exit if _has_facts(sliced_exit) else sliced_entry
    return report


def _has_facts(sliced):
    if sliced is None:
        return False
    s = sliced.strip()
    return (s not in ("_|_", "top", "{}", "") and
            not s.startswith("top (") and not s.startswith("_|_"))


def load(path):
    with open(path, "r") as fd:
        report = json.load(fd)
    return enrich(report)


def dump(report, path):
    with open(path, "w") as fd:
        json.dump(report, fd, indent=2, sort_keys=False)
        fd.write("\n")
