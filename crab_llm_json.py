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
