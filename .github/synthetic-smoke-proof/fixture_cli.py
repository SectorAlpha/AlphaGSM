"""Controlled CLI seam; run only by the isolated GitHub workflow."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from screen.managed_subprocess import ManagedSubprocessBackend
from server.ci_observation import observe_launch


def main():
    if sys.argv[1:] != ["synthetic", "start"]:
        raise ValueError("unexpected synthetic CLI command")
    if os.environ.get("ALPHAGSM_CI_WORKSHOP") != "1" or os.environ.get("ALPHAGSM_RUN_WORKSHOP") != "1":
        raise ValueError("real Workshop wrapper flags were not supplied")
    root = Path("proof-evidence/runtime").resolve()
    root.mkdir(parents=True, exist_ok=True)
    backend = ManagedSubprocessBackend("synthetic-", str(root / "logs"), 1)
    name = "tiny-child"
    command = [sys.executable, "-u", "-c", "import sys; print('synthetic-child-ready', flush=True); sys.stdin.readline()"]
    started = False
    try:
        backend.start(name, command, cwd=str(root))
        started = True
        if not backend.is_running(name):
            raise ValueError("actual subprocess fixture did not remain running")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if "synthetic-child-ready" in Path(backend.logpath(name)).read_text():
                break
            time.sleep(0.02)
        else:
            raise ValueError("actual subprocess fixture did not become ready")
        # Observe only after the actual production backend launched a live child.
        observe_launch(process_backend=lambda: backend)
        endpoint = json.loads((backend._session_path(name) / "endpoint.json").read_text())
        proof = {"synthetic": True, "backend_class": type(backend).__name__,
                 "child_pid": endpoint["pid"], "observed_running": True,
                 "python_executable_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                 "selected_exit": int(os.environ["SYNTHETIC_COMMAND_EXIT"]),
                 "wrapper_flags_observed": True, "game_launched": False, "image_claim": "inapplicable"}
        (root / "runtime-proof.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
    finally:
        if started:
            backend.kill(name)
    if backend.is_running(name):
        raise ValueError("synthetic child was not stopped")
    proof["observed_stopped"] = True
    log = Path(backend.logpath(name))
    proof["child_log_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
    (root / "runtime-proof.json").write_text(json.dumps(proof, sort_keys=True) + "\n")
    return proof["selected_exit"]


if __name__ == "__main__":
    raise SystemExit(main())
