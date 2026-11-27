import threading
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from socketserver import ThreadingMixIn

import pytest

SERVICE_SECRET = "s" * 40


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def radicale_server(tmp_path, monkeypatch):
    """A real Radicale with the plugin, served over HTTP on a random port."""
    radicale = pytest.importorskip("radicale")
    from radicale import config

    from radicale_oauth_webview.store import Store

    db = str(tmp_path / "apppass.db")
    monkeypatch.setenv("RADICALE_APPPASS_DB", db)
    monkeypatch.setenv("RADICALE_APPPASS_SERVICE_SECRET", SERVICE_SECRET)
    configuration = config.load()
    configuration.update({
        "auth": {"type": "radicale_oauth_webview.auth", "delay": "0", "lc_username": "True"},
        "rights": {"type": "owner_only"},
        "storage": {"filesystem_folder": str(tmp_path / "collections")},
        "logging": {"level": "warning"},
    }, "test", privileged=True)
    app = radicale.Application(configuration)
    server = make_server("127.0.0.1", 0, app, server_class=_ThreadingServer,
                         handler_class=_QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"url": f"http://127.0.0.1:{server.server_port}", "db": db,
               "store": Store(db), "secret": SERVICE_SECRET}
    finally:
        server.shutdown()
        server.server_close()
