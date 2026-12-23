import threading
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from socketserver import ThreadingMixIn

import pytest

SERVICE_SECRET = "s" * 40
RIGHTS = "radicale_oauth_webview.rights"  # as in config/radicale/config


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def _serve_radicale(tmp_path, monkeypatch, rights, sections=None):
    """Serve a real Radicale with the plugin and the given rights type; yield its details.
    ``sections`` adds further config sections."""
    radicale = pytest.importorskip("radicale")
    from radicale import config

    from radicale_oauth_webview.store import Store

    db = str(tmp_path / "apppass.db")
    monkeypatch.setenv("RADICALE_APPPASS_DB", db)
    monkeypatch.setenv("RADICALE_APPPASS_SERVICE_SECRET", SERVICE_SECRET)
    # Radicale syncs each write to disk while it holds its storage lock, so requests at
    # the same time wait for each other, for seconds on a busy disk. This data is thrown
    # away. Before Radicale 3.9.3 the option's name starts with a "_".
    fsync = "filesystem_fsync"
    if fsync not in config.DEFAULT_CONFIG_SCHEMA["storage"]:
        fsync = "_filesystem_fsync"
    configuration = config.load()
    configuration.update({
        "auth": {"type": "radicale_oauth_webview.auth", "delay": "0", "lc_username": "True"},
        "rights": {"type": rights},
        "storage": {"filesystem_folder": str(tmp_path / "collections"), fsync: "False"},
        "logging": {"level": "warning"},
        **(sections or {}),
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


@pytest.fixture
def groups_support():
    """Skip on a Radicale without read-only app passwords (before 3.9)."""
    auth = pytest.importorskip("radicale.auth")
    if not hasattr(auth.BaseAuth, "_login_ext_with_groups"):
        pytest.skip("this Radicale can't mark a login as read-only")


@pytest.fixture
def radicale_server(tmp_path, monkeypatch):
    """A real Radicale with the plugin, served over HTTP on a random port."""
    yield from _serve_radicale(tmp_path, monkeypatch, RIGHTS)


@pytest.fixture
def serve_radicale(tmp_path, monkeypatch):
    """Call for a Radicale like radicale_server with another rights type or further config
    sections. All of them, radicale_server too, share one database and storage folder."""
    running = []

    def serve(rights=RIGHTS, sections=None):
        running.append(_serve_radicale(tmp_path, monkeypatch, rights, sections))
        return next(running[-1])

    yield serve
    for server in running:
        server.close()


@pytest.fixture
def small_item_radicale_server(tmp_path, monkeypatch):
    """Like radicale_server, but Radicale refuses an item over 5000 bytes."""
    config = pytest.importorskip("radicale.config")
    if "max_resource_size" not in config.DEFAULT_CONFIG_SCHEMA["server"]:
        pytest.skip("this Radicale has no max_resource_size")
    yield from _serve_radicale(tmp_path, monkeypatch, RIGHTS,
                               {"server": {"max_resource_size": "5000"}})


@pytest.fixture
def open_radicale_server(tmp_path, monkeypatch):
    """Like radicale_server, but every signed-in user may read and write everything.

    For tests that must show the web app keeps users apart on its own, without
    owner_only's help.
    """
    yield from _serve_radicale(tmp_path, monkeypatch, "authenticated")
