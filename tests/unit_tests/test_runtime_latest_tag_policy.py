"""Only the default-branch image workflow may move the runtime images users pull."""
from pathlib import Path
import re

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
RUNTIME_LATEST = re.compile(r"alphagsm-[a-z0-9-]+-runtime[^\s]*:latest|wine_latest|\$\{repo\}:latest")


def test_no_other_workflow_pushes_a_runtime_latest_tag():
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        if path.name == "build-runtime-family-images.yml":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#") or "export ALPHAGSM_WRAPPER_DOCKER_IMAGE" in line:
                continue
            if RUNTIME_LATEST.search(line) and "integration-test" not in line and "Building:" not in line:
                if path.name == "build-integration-image.yml" and 'echo "latest=${repo}:latest"' in line:
                    continue  # CI-only integration-test image, never pulled by users.
                offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert offenders == []


def test_default_branch_workflow_is_the_one_that_moves_latest():
    text = (WORKFLOWS / "build-runtime-family-images.yml").read_text(encoding="utf-8")
    assert "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)" in text
    assert "${{ steps.meta.outputs.latest }}" in text
