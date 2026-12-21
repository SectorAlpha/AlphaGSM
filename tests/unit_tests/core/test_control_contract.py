"""Public contract for scoped container operations; executed in GitHub Actions."""
import importlib.util


def test_delegated_control_service_is_available():
    assert importlib.util.find_spec("core.control") is not None, "Delegated control is not implemented"
