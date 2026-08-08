"""Producer selection (#2), lit RUN: extraction (#6), batch grouping (#5) and
per-invocation timeouts (P1)."""

import os
import time

import pytest

import clam_reportdiff as D


# --- #2: lowest common producer ---------------------------------------------

@pytest.fixture
def fake_probe(monkeypatch):
    support = {}

    def _supports(path):
        return support.get(path, False)

    monkeypatch.setattr(D, "supports_ojson_llm", _supports)
    return support


def test_auto_uses_native_when_both_sides_have_it(fake_probe):
    fake_probe.update({"old": True, "new": True})
    assert D.resolve_producers("auto", "old", "new")[:2] == ("ojson-llm", "ojson-llm")


def test_auto_falls_back_to_ocrab_on_both_sides(fake_probe):
    """The whole point of #2: never compare an --ocrab report against an
    --ojson-llm one, because their abstract-state syntaxes differ."""
    fake_probe.update({"old": False, "new": True})
    old_p, new_p, why = D.resolve_producers("auto", "old", "new")
    assert (old_p, new_p) == ("ocrab", "ocrab")
    assert "old clam has no --ojson-llm" in why


def test_forced_ocrab(fake_probe):
    fake_probe.update({"old": True, "new": True})
    assert D.resolve_producers("ocrab", "old", "new")[:2] == ("ocrab", "ocrab")


def test_forced_native_falls_back_per_side_and_mismatches(fake_probe):
    fake_probe.update({"old": False, "new": True})
    old_p, new_p, _ = D.resolve_producers("ojson-llm", "old", "new")
    assert (old_p, new_p) == ("ocrab", "ojson-llm")


def test_probe_is_memoized(monkeypatch):
    calls = []

    class _Res:
        stdout = b"--ojson-llm"

    def _run(*a, **k):
        calls.append(a)
        return _Res()

    monkeypatch.setattr(D.subprocess, "run", _run)
    D._PROBE_CACHE.clear()
    assert D.supports_ojson_llm("/some/clam.py") is True
    assert D.supports_ojson_llm("/some/clam.py") is True
    assert len(calls) == 1


# --- #6: lit RUN: lines ------------------------------------------------------

def test_parse_lit_run(tmp_path):
    test = tmp_path / "test-array-adaptive-5.c"
    test.write_text(
        '// RUN: %clam -O0 --crab-inter --lower-unsigned-icmp '
        '--crab-dom=int "%s" 2>&1 | OutputCheck %s\n'
        "int main() { return 0; }\n")

    args, raw = D.parse_lit_run(str(test))

    assert "--lower-unsigned-icmp" in args
    assert str(test) in args
    assert "%clam" not in args
    assert "OutputCheck" not in args
    assert "2>&1" not in args
    assert raw.startswith("%clam")


def test_parse_lit_run_without_run_line(tmp_path):
    test = tmp_path / "x.c"
    test.write_text("int main(){return 0;}\n")
    with pytest.raises(ValueError):
        D.parse_lit_run(str(test))


def test_missing_word_size_warns(capsys):
    D.warn_missing_word_size(["-O0", "--crab-inter"])
    assert "-m32" in capsys.readouterr().out
    D.warn_missing_word_size(["-m64", "-O0"])
    assert capsys.readouterr().out == ""


def test_managed_options_are_stripped():
    clean, dropped = D.strip_managed(
        ["-O0", "--ocrab=x.crabir", "--crab-print-voi=true", "t.c"])
    assert clean == ["-O0", "t.c"]
    assert "--ocrab=x.crabir" in dropped


# --- P1: per-invocation timeout ----------------------------------------------

def test_run_without_timeout_returns_the_exit_code(tmp_path):
    rc, timed_out = D._run(["sh", "-c", "exit 3"], str(tmp_path / "l.log"), None)
    assert (rc, timed_out) == (3, False)


def test_run_reports_a_timeout_and_says_so_in_the_log(tmp_path):
    log = tmp_path / "l.log"
    _rc, timed_out = D._run(["sleep", "30"], str(log), None, timeout=0.5)
    assert timed_out is True
    assert "--timeout" in log.read_text()


def test_timeout_kills_the_whole_process_group(tmp_path):
    """clam.py spawns clang/opt/clam; killing only the wrapper would leave the
    expensive child holding the CPU for the rest of the batch."""
    pidfile = tmp_path / "pid"
    _rc, timed_out = D._run(
        ["sh", "-c", 'sleep 30 & echo $! > "{0}"; wait'.format(pidfile)],
        str(tmp_path / "l.log"), None, timeout=1.0)
    assert timed_out is True

    grandchild = int(pidfile.read_text().strip())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(grandchild, 0)
        except OSError:
            return
        time.sleep(0.05)
    pytest.fail("grandchild {0} survived the timeout".format(grandchild))


def test_get_report_reports_a_timeout_as_its_own_status(tmp_path, monkeypatch, capsys):
    """A timeout is not a failure: it says nothing about the program, whereas a
    failure usually means clam rejected the command line."""
    monkeypatch.setattr(D, "_run", lambda *a, **k: (-9, True))

    report, crabir, status = D.get_report(
        "old", "clam.py", ["t.c"], str(tmp_path), False, timeout=1)

    assert (report, crabir, status) == (None, None, "timeout")
    assert "exceeded --timeout" in capsys.readouterr().out


def test_exit_code_distinguishes_timeout_from_failure():
    assert D._exit_for(["timed_out"]) == D.EXIT_TIMEOUT
    assert D._exit_for(["failed"]) == D.EXIT_TOOL_ERROR
    # a rejected command line needs fixing; a timeout only needs a bigger budget
    assert D._exit_for(["timed_out", "failed"]) == D.EXIT_TOOL_ERROR


# --- #5: grouping ------------------------------------------------------------

def _result(source, old_stmt, new_stmt, lost, n=1):
    return {
        "source": source,
        "outdir": "/tmp/" + source,
        "n_regressed": n,
        "explanations": [{"constraint": "cmp14", "facts_lost": lost,
                          "confidence": "low", "verdict": "v"}],
        "program_diff": {
            "status": "constants_differ",
            "headline": "h",
            "differences": [{"old": old_stmt, "new": new_stmt}],
            "first_difference": {"old": old_stmt, "new": new_stmt},
        },
    }


def test_same_shape_different_constants_group_together():
    """Four tests, one bug: the constants and region ids differ per test but
    the shape of the divergence is identical."""
    results = [
        _result("a.c", "array_store(@V_5,12,20,sz=4);", "array_store(@V_5,8,2,sz=4);",
                ["@V_9->[10,10]"]),
        _result("b.c", "array_store(@V_7,44,60,sz=4);", "array_store(@V_7,24,4,sz=4);",
                ["@V_11->[20,20]"]),
    ]
    groups = D.group_results(results)
    assert len(groups) == 1
    assert len(groups[0]) == 2


def test_structurally_different_failures_do_not_group():
    results = [
        _result("a.c", "array_store(@V_5,12,20,sz=4);", "array_store(@V_5,8,2,sz=4);",
                ["@V_9->[10,10]"]),
        _result("b.c", "gep_ref(t,12);", "gep_ref(t,8);", ["x.0->[0,5]"]),
    ]
    assert len(D.group_results(results)) == 2


def test_rollup_reports_distinct_root_causes():
    results = [
        _result("a.c", "array_store(@V_5,12,20,sz=4);", "array_store(@V_5,8,2,sz=4);",
                ["@V_9->[10,10]"]),
        _result("b.c", "array_store(@V_7,44,60,sz=4);", "array_store(@V_7,24,4,sz=4);",
                ["@V_11->[20,20]"]),
    ]
    rollup = D.build_rollup(results, D.group_results(results))
    assert len(rollup["groups"]) == 1
    assert rollup["groups"][0]["tests"] == ["a.c", "b.c"]
    assert len(rollup["tests"]) == 2
