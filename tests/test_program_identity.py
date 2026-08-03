"""Phase-0 program identity and region canonicalization."""

import crabir_program as P

# The case study, reduced: identical statements, two array_store constants
# changed, and every region renumbered between the two versions.
OLD_CRABIR = """\
@V_1:int32 declare main()
entry:
  /** INVARIANTS: {top} **/
  array_store(@V_9,8,3,sz=4);
  array_store(@V_5,12,20,sz=4);
  array_store(@V_7,44,60,sz=4);
  // loc(file=t.c line=21 col=3) id=4 Result:  OK
  assert(cmp14)   /* loc(file=t.c line=21 col=3) id=4 */;
  /** INVARIANTS: {call13 -> [90,90]} **/
"""

NEW_CRABIR = """\
@V_1:int32 declare main()
entry:
  /** INVARIANTS: {top} **/
  array_store(@V_3,8,3,sz=4);
  array_store(@V_11,8,2,sz=4);
  array_store(@V_13,24,4,sz=4);
  // loc(file=t.c line=21 col=3) id=4 Result:  FAIL
  assert(cmp14)   /* loc(file=t.c line=21 col=3) id=4 */;
  /** INVARIANTS: {true; -i.0 <= -10} **/
"""

# Same program as OLD, only the region ids renumbered.
RENAMED_CRABIR = OLD_CRABIR.replace("@V_9", "@V_33").replace(
    "@V_5", "@V_35").replace("@V_7", "@V_37")


def _prog(text):
    return P.extract_program(text.splitlines(True))


def test_annotations_and_comments_are_stripped():
    prog = _prog(OLD_CRABIR)
    assert list(prog) == ["main"]
    # block labels are kept: gaining or losing a basic block is a real
    # structural difference and must show up in the diff
    assert prog["main"] == [
        "entry:",
        "array_store(@V_9,8,3,sz=4);",
        "array_store(@V_5,12,20,sz=4);",
        "array_store(@V_7,44,60,sz=4);",
        "assert(cmp14);",
    ]


def test_acceptance_reports_exactly_the_two_array_stores():
    """Acceptance test: exactly the two differing array_store lines, and the
    region renumbering must NOT be reported."""
    pd = P.compare_programs(_prog(OLD_CRABIR), _prog(NEW_CRABIR))

    assert pd["status"] == "constants_differ"
    assert pd["clean"] is False
    assert pd["old_statements"] == pd["new_statements"] == 5
    assert len(pd["differences"]) == 2
    assert all("array_store" in d["old"] for d in pd["differences"])
    # the renumbered-but-unchanged first store is not among the differences
    assert not any("8,3" in d["old"] for d in pd["differences"])


def test_first_difference_is_earliest_in_program_order():
    pd = P.compare_programs(_prog(OLD_CRABIR), _prog(NEW_CRABIR))
    assert pd["first_difference"]["index"] == 2  # after "entry:" and the first store
    assert "12,20" in pd["first_difference"]["old"]
    assert "8,2" in pd["first_difference"]["new"]


def test_pure_renaming_is_clean():
    pd = P.compare_programs(_prog(OLD_CRABIR), _prog(RENAMED_CRABIR))
    assert pd["status"] == "renaming_only"
    assert pd["clean"] is True
    assert pd["differences"] == []


def test_identical_programs_are_clean():
    pd = P.compare_programs(_prog(OLD_CRABIR), _prog(OLD_CRABIR))
    assert pd["status"] == "identical"
    assert pd["clean"] is True


def test_statement_count_difference_is_classified():
    short = OLD_CRABIR.replace("  array_store(@V_7,44,60,sz=4);\n", "")
    pd = P.compare_programs(_prog(OLD_CRABIR), _prog(short))
    assert pd["status"] == "statement_count_differs"
    assert pd["clean"] is False


def test_region_operand_difference_is_classified():
    # same constants, but one store targets a structurally different region
    other = NEW_CRABIR.replace("array_store(@V_11,8,2,sz=4);",
                               "array_store(@V_3,8,2,sz=4);")
    pd = P.compare_programs(_prog(NEW_CRABIR), _prog(other))
    assert pd["status"] == "region_operands_differ"
