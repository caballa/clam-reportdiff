"""Causal claims and region-renaming noise."""

import crab_llm_json as J
import explain_regression as E


def _report(result, invariant, invariant_exit, voi, constraint="cmp14"):
    r = J.new_report("test", source="t.c")
    a = J.new_assertion(4, file="t.c", line=21, col=3, constraint=constraint,
                        result=result, block="for.end")
    a["invariant"] = invariant
    a["invariant_exit"] = invariant_exit
    a["variables_of_influence"] = list(voi)
    r["functions"]["main"] = {"declaration": "declare main()", "assertions": [a]}
    return J.enrich(r)


def _explain(old, new):
    _diff, exps = E.explain(old, new)
    assert len(exps) == 1
    return exps[0]


def test_acceptance_unrelated_lost_fact_is_not_called_the_cause():
    """Acceptance test: the verdict for id=4 must not claim
    that losing `_0 -> [0,5]` explains the failure -- `_0` belongs to a
    different, still-passing assertion."""
    old = _report("OK", "({}, {_0 -> [0,5]})", "({}, {_0 -> [0,5]})", ["_0"])
    new = _report("FAIL", "{true; -i.0 <= -10; i.0 <= 10}",
                  "{true; -i.0 <= -10; i.0 <= 10}", ["_0"])

    ex = _explain(old, new)

    assert ex["facts_lost"] == ["_0->[0,5]"]
    assert ex["facts_lost_over_operands"] == []
    assert ex["confidence"] == "low"
    assert "most likely direct reason" not in ex["verdict"]
    assert "likely upstream of this block" in ex["verdict"]


def test_lost_fact_over_the_constraint_operand_is_high_confidence():
    old = _report("OK", "{call13 -> [90,90]}", "{call13 -> [90,90]}",
                  ["call13"], constraint="call13 == 90")
    new = _report("FAIL", "{call13 -> [0,+oo]}", "{call13 -> [0,+oo]}",
                  ["call13"], constraint="call13 == 90")

    ex = _explain(old, new)

    assert "call13->[90,90]" in ex["facts_lost_over_operands"]
    assert ex["confidence"] == "high"
    assert "most likely direct reason" in ex["verdict"]


def test_operand_closure_is_transitive_through_the_invariant():
    """cmp14 -> call13: a fact about call13 counts because the invariant links
    the two, even though the constraint only names cmp14."""
    inv_new = "{cmp14 = call13; call13 -> [0,+oo]}"
    old = _report("OK", "{cmp14 = call13; call13 -> [90,90]}",
                  "{cmp14 = call13; call13 -> [90,90]}", ["cmp14", "call13"])
    new = _report("FAIL", inv_new, inv_new, ["cmp14", "call13"])

    ex = _explain(old, new)

    assert "call13" in ex["operand_closure"]
    assert ex["confidence"] == "high"


def test_region_renaming_is_not_reported_as_lost_facts():
    old = _report("OK", "{@V_9 -> [10,10]; @V_11 -> [20,20]}",
                  "{@V_9 -> [10,10]; @V_11 -> [20,20]}", ["@V_9", "@V_11"])
    new = _report("FAIL", "{@V_3 -> [10,10]; @V_5 -> [20,20]}",
                  "{@V_3 -> [10,10]; @V_5 -> [20,20]}", ["@V_3", "@V_5"])

    ex = _explain(old, new)

    assert ex["facts_lost"] == []
    assert ex["facts_gained"] == []
    assert len(ex["facts_renamed_only"]) == 2
    assert ex["region_renaming_consistent"] is True
    assert "region naming" in ex["verdict"]


def test_bottom_at_exit_after_fail_is_not_flagged_as_anomalous():
    """A failing assert makes its own assumed constraint contradictory, so
    bottom at block EXIT is the expected shape."""
    old = _report("OK", "{call14 -> [16,16]}", "{call14 -> [16,16]}", ["call14"])
    new = _report("FAIL", "{call14 -> [16,16]}", "_|_", ["call14"])

    ex = _explain(old, new)

    assert "unexpected precision loss" not in ex["verdict"]
    assert "expected after a failing assert" in ex["verdict"]


def test_bottom_at_entry_is_flagged():
    old = _report("OK", "{call14 -> [16,16]}", "{call14 -> [16,16]}", ["call14"])
    new = _report("FAIL", "_|_", "_|_", ["call14"])

    ex = _explain(old, new)

    assert "ENTRY state" in ex["verdict"]
    assert "unexpected precision loss" in ex["verdict"]
    assert ex["confidence"] == "high"


def test_bundle_carries_program_diff_and_hedged_reading_order():
    old = _report("OK", "{call13 -> [90,90]}", "{call13 -> [90,90]}", ["call13"])
    new = _report("FAIL", "{call13 -> [0,+oo]}", "{call13 -> [0,+oo]}", ["call13"])
    diff, exps = E.explain(old, new)

    pd = {"status": "constants_differ", "clean": False, "headline": "h"}
    bundle = E.build_bundle(diff, exps, program_diff=pd, producers_differ=True)

    assert bundle["program_diff"] is pd
    assert bundle["producers_differ"] is True
    assert bundle["how_to_read"].startswith("Read in this order. (1) program_diff")
    assert "correlate, not a proven cause" in bundle["how_to_read"]
    assert any("do not analyze the same program" in w for w in bundle["warnings"])
    assert any("unrepresentable" in w for w in bundle["warnings"])
