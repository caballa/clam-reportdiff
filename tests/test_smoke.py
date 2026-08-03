"""Smoke tests: every top-level script module imports cleanly."""

import importlib

import pytest

MODULES = [
    "crab_llm_json",
    "ocrab_to_json",
    "compare_results",
    "explain_regression",
    "crabir_program",
    "clam_reportdiff",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name):
    importlib.import_module(name)
