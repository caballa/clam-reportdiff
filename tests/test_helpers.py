"""Shared helpers: region canonicalization and operand closure."""

import crab_llm_json as J


def test_region_blind_collapses_numbering():
    assert J.region_blind("@V_9 -> [3,3]") == J.region_blind("@V_31 -> [3,3]")
    assert J.region_blind("@V_9 -> [3,3]") != J.region_blind("@V_9 -> [4,4]")


def test_build_region_map_is_positional():
    m = J.build_region_map(["store(@V_9)", "store(@V_5)", "store(@V_9)"])
    assert m == {"@V_9": "@R_1", "@V_5": "@R_2"}


def test_canonicalize_regions_leaves_other_names_alone():
    m = J.build_region_map(["@V_9 -> call13"])
    assert J.canonicalize_regions("@V_9 -> call13", m) == "@R_1 -> call13"


def test_detect_region_renaming_pairs_shifted_facts():
    pairs, lost, gained, consistent = J.detect_region_renaming(
        ["@V_9->[10,10]", "@V_11->[20,20]"], ["@V_3->[10,10]", "@V_5->[20,20]"])
    assert len(pairs) == 2
    assert lost == [] and gained == []
    assert consistent is True


def test_detect_region_renaming_keeps_real_deltas():
    pairs, lost, gained, _ = J.detect_region_renaming(
        ["@V_9->[10,10]", "x.0->[0,5]"], ["@V_3->[10,10]"])
    assert len(pairs) == 1
    assert lost == ["x.0->[0,5]"]
    assert gained == []


def test_detect_region_renaming_flags_inconsistent_mapping():
    # @V_9 would have to map to both @V_3 and @V_4: not a bijection
    pairs, _lost, _gained, consistent = J.detect_region_renaming(
        ["@V_9->[10,10]", "@V_9->[20,20]"], ["@V_3->[10,10]", "@V_4->[20,20]"])
    assert len(pairs) == 2
    assert consistent is False


def test_idents_filters_numbers_and_keywords():
    assert J.idents("{true; -i.0 <= -10; call13 -> [90,90]}") == ["i.0", "call13"]


def test_operand_closure_direct():
    assert J.operand_closure("call13 == 90", "{call13 -> [90,90]}") == {"call13"}


def test_operand_closure_transitive():
    closure = J.operand_closure("cmp14", "{cmp14 = call13; call13 = add7; z -> [0,1]}")
    assert {"cmp14", "call13", "add7"} <= closure
    assert "z" not in closure


def test_operand_closure_does_not_grow_without_links():
    assert J.operand_closure("cmp14", "{true; -i.0 <= -10}") == {"cmp14"}
