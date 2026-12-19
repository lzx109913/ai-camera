"""Startup: the browser must be opened only when the server can serve the page."""
import socket
import threading
import time

import app.config as config


def test_browser_waits_for_the_listening_port(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    import app.main as main

    opened = []
    monkeypatch.setattr(main.webbrowser, "open", lambda url: opened.append(url))

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    t = threading.Thread(target=main._open_browser_when_ready, args=(port,), daemon=True)
    t.start()
    time.sleep(0.4)
    assert opened == [], "the page was opened before the server was listening"

    srv.listen(4)
    stopping = threading.Event()

    def accept_loop():
        while not stopping.is_set():
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                return

    threading.Thread(target=accept_loop, daemon=True).start()
    t.join(timeout=5)
    stopping.set()
    srv.close()
    assert opened == [f"http://127.0.0.1:{port}/"]
