"""One corrupt server definition must not stop port checks for the healthy ones."""

import server.port_manager as port_manager
import server.server as server_module


def _healthy(monkeypatch, tmp_path):
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    healthy = server_module.Server("a", "minecraft.vanilla")
    healthy.data["port"] = 25570
    return healthy


def test_corrupt_sibling_does_not_block_healthy_server(monkeypatch, tmp_path, capsys):
    healthy = _healthy(monkeypatch, tmp_path)
    (tmp_path / "b.json").write_text('{"module": "minecraft.vanilla", "port": "abc"}')

    assert port_manager.detect_conflicts(healthy, include_live=False) == []

    err = capsys.readouterr().err
    assert err.startswith("Warning: Skipping server 'b': ")
    assert "abc" in err
    assert "port_manager.py" not in err and "RuntimeWarning" not in err


def test_unreadable_sibling_is_skipped_with_a_warning(monkeypatch, tmp_path, capsys):
    healthy = _healthy(monkeypatch, tmp_path)
    (tmp_path / "b.json").write_text("{")

    assert port_manager.detect_conflicts(healthy, include_live=False) == []
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("Warning: Skipping server 'b': ")
