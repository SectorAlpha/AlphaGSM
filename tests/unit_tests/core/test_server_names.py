"""Local server names cannot carry options or control characters into commands."""
import pytest

from core.server_names import valid_local_name


@pytest.mark.parametrize("name", ["-rf", "a\nb", "a\rb", "a\tb", "tab\x7f", "nul\x00"])
def test_names_reject_option_like_and_control_characters(name):
    assert not valid_local_name(name)


@pytest.mark.parametrize("name", ["mc-1", "tf2.server", "my server", "Valheim_2"])
def test_existing_style_names_stay_valid(name):
    assert valid_local_name(name)
