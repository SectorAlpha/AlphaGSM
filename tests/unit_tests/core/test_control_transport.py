"""Real Unix transport boundaries; verification runs in GitHub Actions."""
import json
import socket
import threading
import pytest


def test_public_socket_never_infers_owner_from_same_uid(tmp_path):
    from core.control.store import Store
    from core.control.service import Broker
    from core.control.transport import ControlServer
    store = Store(tmp_path / 'private' / 'state.db')
    broker = Broker(store, object())
    server = ControlServer(str(tmp_path / 'client.sock'), broker, owner=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(server.server_address)
            client.sendall(b'{"operation":"client.create","params":{"name":"same uid"}}\n')
            result = json.loads(client.makefile('rb').readline())
        assert result['ok'] is False
        assert not store.effective_access('owner')['resources']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        broker.close()


def test_non_socket_path_is_never_unlinked(tmp_path):
    from core.control.transport import ControlServer
    path = tmp_path / 'do-not-remove'
    path.write_text('keep')
    with pytest.raises(Exception):
        ControlServer(str(path), object(), owner=False)
    assert path.read_text() == 'keep'
