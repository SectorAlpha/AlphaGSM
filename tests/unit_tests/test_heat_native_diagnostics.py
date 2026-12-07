"""Focused coverage for the bounded, observational Steam login records."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

MODULE = Path(__file__).parents[1] / "integration_tests" / "heat_native_observation.py"
SPEC = spec_from_file_location("heat_native_observation", MODULE)
observation = module_from_spec(SPEC)
SPEC.loader.exec_module(observation)


def test_heat_settings_and_native_results_omit_private_values_and_paths(tmp_path):
    (tmp_path / "Configuration").mkdir()
    (tmp_path / "Configuration/ServerSettings.cfg").write_text(
        "portNumber = '14999'\nsteamAuthPort = '18200'\nisPrivate = 'False'\n"
        "password = 'PRIVATE_MARKER'\nserverName = 'PRIVATE_MARKER'\n"
    )
    (tmp_path / "Logs").mkdir()
    (tmp_path / "Logs/Console-launch.txt").write_text(
        "SteamServerConnectFailure_t: m_eResult = 3 (NoConnection) PRIVATE_MARKER\n"
        "Could not login anonymously. from PRIVATE_MARKER\n"
        "AccountID=PRIVATE_MARKER\n"
    )
    proof = observation.installed_facts(tmp_path)
    assert proof["settings"] == {"portNumber": "14999", "steamAuthPort": "18200", "isPrivate": "False"}
    assert "SteamServerConnectFailure_t" in str(proof["steam_events"])
    assert "NoConnection" in str(proof["steam_events"])
    assert "PRIVATE_MARKER" not in str(proof)
    assert str(tmp_path) not in str(proof)


def test_heat_observation_ignores_files_reached_through_directory_symlinks(tmp_path):
    owned = tmp_path / "install"
    owned.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ServerSettings.cfg").write_text("portNumber = '65000'\n")
    (owned / "Configuration").symlink_to(outside, target_is_directory=True)
    assert observation.installed_facts(owned)["settings"] == {}


def test_three_launches_keep_original_failure_and_report_each_outcome():
    import pytest

    stages = []

    def launch(name):
        stages.append(name)
        if name != "masked":
            pytest.fail("Steam did not respond")

    with pytest.raises(pytest.fail.Exception, match="Steam did not respond"):
        observation.run_comparison(launch)
    assert stages == ["baseline-before", "masked", "baseline-after"]


def test_untouched_container_rootfs_and_only_the_sha_mask_differ():
    import copy
    import pytest

    image = {"RootFS": {"Layers": ["game-runtime"]}, "Config": {"Env": ["TERM=screen"], "Entrypoint": ["wine"]}}
    masked = copy.deepcopy(image)
    masked["Config"]["Image"] = "different-parent-digest"
    masked["Config"]["Env"].append("OPENSSL_ia32cap=:~0x20000000")
    observation.verify_image_comparison(image, masked)
    modified = copy.deepcopy(masked)
    modified["Config"]["Entrypoint"] = ["different"]
    with pytest.raises(AssertionError):
        observation.verify_image_comparison(image, modified)
    identical = copy.deepcopy(image)
    with pytest.raises(AssertionError):
        observation.verify_image_comparison(image, identical)
