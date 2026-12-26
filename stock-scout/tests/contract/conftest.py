import threading
from http.server import HTTPServer

import pytest

from scout.collector import kite_cli
from scout.collector.kite_cli import KiteCli
from tests.contract.imitation import BINARY, Api


@pytest.fixture
def kite(tmp_path, monkeypatch):
    Api.seen, Api.orders, Api.status, Api.error, Api.hang = [], [], 200, None, 0.0
    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}"
    for key, value in {
        "KITE_API_ROOT": root, "KITE_API_KEY": "invented", "KITE_ACCESS_TOKEN": "invented",
        "KITE_TICKER_URL": "ws://127.0.0.1:1", "KITE_CONFIG": str(tmp_path / "config.json"),
        "XDG_CACHE_HOME": str(tmp_path), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
    }.items():  # fmt: skip
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(kite_cli.time, "sleep", lambda _: None)
    yield KiteCli(BINARY, retries=1)
    server.shutdown()
