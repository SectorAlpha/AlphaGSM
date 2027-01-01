"""Fail required anonymous Workshop CI files when any case skips."""

import os
from pathlib import Path

import pytest

from scripts.run_ci_workshop_tests import REPO_ROOT, WORKSHOP_TEST_FILES


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    """Retain normal reports except skips inside the explicit Workshop CI set."""
    del call
    outcome = yield
    report = outcome.get_result()
    if os.environ.get("ALPHAGSM_CI_WORKSHOP") != "1" or not report.skipped:
        return
    try:
        relative = Path(item.path).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return
    if relative not in WORKSHOP_TEST_FILES:
        return
    report.sections.append(("Original Workshop skip", str(report.longrepr)))
    report.required_workshop_skip = True
    report.outcome = "failed"
    report.longrepr = (
        f"Required anonymous Workshop CI case skipped during {report.when}: {report.nodeid}. "
        "A skip cannot satisfy the required native Workshop lifecycle."
    )
    if hasattr(report, "wasxfail"):
        del report.wasxfail


def pytest_runtest_logreport(report):
    """Capture the actual pytest phase, after required Workshop skip conversion."""
    directory = os.environ.get("ALPHAGSM_CI_OBSERVATIONS")
    if directory and os.environ.get("GITHUB_ACTIONS") == "true":
        from scripts.ci_execution_ledger import observe_phase
        observe_phase(Path(directory), report.nodeid, report.when, report.outcome,
                      getattr(report, "required_workshop_skip", False))
