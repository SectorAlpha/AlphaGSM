"""One corrupt server definition must not stop port checks for the healthy ones."""

import logging
import warnings

import server.port_manager as port_manager
import server.server as server_module


def test_corrupt_sibling_does_not_block_healthy_server(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    healthy = server_module.Server("a", "minecraft.vanilla")
    healthy.data["port"] = 25570
    (tmp_path / "b.json").write_text('{"module": "minecraft.vanilla", "port": "abc"}')

    with warnings.catch_warnings(record=True) as caught, caplog.at_level(logging.WARNING):
        warnings.simplefilter("always")
        conflicts = port_manager.detect_conflicts(healthy, include_live=False)

    assert conflicts == []
    messages = [str(w.message) for w in caught] + [r.getMessage() for r in caplog.records]
    assert any("b" in message.split() or "'b'" in message for message in messages), messages


def test_unreadable_sibling_is_skipped_with_a_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    healthy = server_module.Server("a", "minecraft.vanilla")
    healthy.data["port"] = 25570
    (tmp_path / "b.json").write_text("{")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert port_manager.detect_conflicts(healthy, include_live=False) == []
    assert any("'b'" in str(w.message) for w in caught)
