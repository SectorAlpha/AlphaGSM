#!/usr/bin/env python3
"""Run a CI test command with every anonymous Workshop case required."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
WORKSHOP_FLAGS = (
    "ALPHAGSM_RUN_WORKSHOP",
    "ALPHAGSM_RUN_ARK_WORKSHOP",
    "ALPHAGSM_RUN_ASRDSERVER_WORKSHOP",
    "ALPHAGSM_RUN_BB2SERVER_WORKSHOP",
    "ALPHAGSM_RUN_DOISERVER_WORKSHOP",
    "ALPHAGSM_RUN_GMOD_WORKSHOP",
    "ALPHAGSM_RUN_INSSERVER_WORKSHOP",
    "ALPHAGSM_RUN_L4D2_WORKSHOP",
    "ALPHAGSM_RUN_NMRIHSERVER_WORKSHOP",
    "ALPHAGSM_RUN_NS2SERVER_WORKSHOP",
    "ALPHAGSM_RUN_SQUAD44_WORKSHOP",
    "ALPHAGSM_RUN_TF2_WORKSHOP",
)
WORKSHOP_TEST_FILES = frozenset(
    f"tests/integration_tests/test_{name}.py" for name in (
        "ark", "asrdserver", "avserver", "bb2server", "btserver", "conanexiles",
        "doiserver", "gmodserver", "insserver", "l4d2server", "nmrihserver",
        "ns2server", "projectzomboid", "seserver", "squadserver", "squad44server",
        "stationeersserver", "terraria_tmodloader", "tf2", "unturned", "wreckfestserver",
    )
)
WORKSHOP_SMOKE_FILES = frozenset(
    path.replace("tests/integration_tests/test_", "tests/smoke_tests/run_").replace(".py", ".sh")
    for path in WORKSHOP_TEST_FILES
)
PYTEST_PLUGIN = "tests.integration_tests.workshop_ci_plugin"
SMOKE_FIXTURES = {
    "ASRD": ("ITEM", "848331447"),
    "BB2": ("ITEM", "710060895"),
    "DOI": ("ITEM", "823752012"),
    "GMOD": ("COLLECTION", "2886432224"),
    "INS": ("ITEM", "498253639"),
    "NMRIH": ("ITEM", "3514998402"),
    "NS2": ("ITEM", "129599221"),
    "TF2": ("ITEM", "454299390"),
}


def _required_workshop_smoke(command):
    """Identify the invoked repository smoke without changing unrelated skips."""
    script = command[0]
    if Path(script).name in {"bash", "sh"}:
        if len(command) < 2:
            return None
        script = command[1]
    try:
        relative = Path(script).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return None
    return relative if relative in WORKSHOP_SMOKE_FILES else None


def _record_smoke_exit(script, child_exit):
    """Record the child status before the required-skip conversion, only for CI."""
    directory = os.environ.get("ALPHAGSM_CI_OBSERVATIONS")
    if (not directory or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("ALPHAGSM_CI_SCRIPT") != script):
        return
    try:
        path = Path(directory) / (hashlib.sha256(script.encode()).hexdigest() + ".workshop-exit")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="ascii") as target:
            target.write(f"{child_exit}\n")
    except (OSError, ValueError):
        # A missing observation disables recovery but must not change the wrapper exit.
        return


def _prepare_smoke_observation(command, environment):
    """A case can only inherit observations from this exact script invocation."""
    case, directory = environment.get("ALPHAGSM_CI_SCRIPT"), environment.get("ALPHAGSM_CI_OBSERVATIONS")
    if environment.get("GITHUB_ACTIONS") != "true" or not case or not directory:
        return
    script = command[1] if Path(command[0]).name in ("bash", "sh") and len(command) > 1 else command[0]
    if Path(script).resolve() != (REPO_ROOT / case).resolve() or not case.startswith("tests/smoke_tests/run_") or not case.endswith(".sh"):
        raise ValueError("smoke command does not match the selected logical script")
    key = hashlib.sha256(case.encode()).hexdigest()
    for suffix in (".smoke-failure", ".workshop-exit"):
        (Path(directory) / (key + suffix)).unlink(missing_ok=True)


def main(argv=None):
    """Execute trusted argv, preserving context and rejecting required smoke skips."""
    command = list(sys.argv[1:] if argv is None else argv)
    if not command:
        print("Usage: run_ci_workshop_tests.py COMMAND [ARG ...]", file=sys.stderr)
        return 2
    environment = os.environ.copy()
    environment.update({flag: "1" for flag in WORKSHOP_FLAGS})
    environment["ALPHAGSM_CI_WORKSHOP"] = "1"
    required_script = _required_workshop_smoke(command)
    if required_script:
        # These smoke runners accept explicit fixtures rather than opt-in flags.
        # A successful stock lifecycle must not stand in for their Workshop path.
        for prefix, (kind, identifier) in SMOKE_FIXTURES.items():
            if not any(environment.get(f"{prefix}_WORKSHOP_{key}") for key in ("ITEM", "COLLECTION")):
                environment[f"{prefix}_WORKSHOP_{kind}"] = identifier
    existing_options = environment.get("PYTEST_ADDOPTS", "").strip()
    environment["PYTEST_ADDOPTS"] = " ".join(
        part for part in (existing_options, f"-p {PYTEST_PLUGIN}") if part
    )
    try:
        _prepare_smoke_observation(command, environment)
        result = subprocess.run(command, env=environment, check=False)
    except (OSError, ValueError):
        print("Unable to execute CI Workshop command", file=sys.stderr)
        return 127
    if required_script:
        _record_smoke_exit(required_script, result.returncode)
    if result.returncode == 77 and required_script:
        print("Required anonymous Workshop smoke skipped; prerequisites must be satisfied in CI",
              file=sys.stderr)
        return 1
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
