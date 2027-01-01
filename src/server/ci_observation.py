"""Opt-in, identity-only CI launch observations. Never log launch arguments."""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess


def _image_id(container):
    result = subprocess.run(
        ["docker", "inspect", "--type", "container", "--format", "{{.Image}}", container],
        check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
    )
    value = result.stdout.strip()
    return value if re.fullmatch(r"sha256:[a-f0-9]{64}", value) else None


def observe_launch(*, process_backend=None, container=None, family=None):
    """Record only observed adapter or Docker config identity after a real launch."""
    directory = os.environ.get("ALPHAGSM_CI_OBSERVATIONS")
    if not directory or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    case = os.environ.get("ALPHAGSM_CI_SCRIPT") or os.environ.get("PYTEST_CURRENT_TEST", "").rsplit(" (", 1)[0]
    if not case:
        return
    try:
        if process_backend is None:
            adapter = None
            image = _image_id(container)
        else:
            adapter = {"ScreenBackend": "screen", "TmuxBackend": "tmux",
                       "ManagedSubprocessBackend": "subprocess"}.get(type(process_backend()).__name__)
            image = "inapplicable"
        key = hashlib.sha256(case.encode()).hexdigest()
        path = Path(directory) / (key + ".launch")
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"effective_backend": "docker" if process_backend is None else "process",
                  "family": family, "game_image_id": image, "process_adapter": adapter,
                  "os": platform.system(), "architecture": platform.machine(),
                  "python_version": platform.python_version()}
        with path.open("a", encoding="utf-8") as target:
            target.write(json.dumps(record) + "\n")
    except Exception:  # pylint: disable=broad-exception-caught
        # Observations cannot change the CLI result, including on an inaccessible daemon.
        return
