import http.client
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "change_webhook_receiver.py"
spec = importlib.util.spec_from_file_location("change_webhook_receiver", SCRIPT)
assert spec and spec.loader
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


@pytest.fixture
def rclone():
    """Stands in for ``rclone rc``; ``fail`` answers that many 500s."""
    calls: list = []
    state = {"fail": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status = 200
            if state["fail"]:
                state["fail"] -= 1
                status = 500
            else:
                calls.append((self.path, body))
            data = json.dumps({"result": {body.get("dir", ""): "OK"}}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", calls, state
    server.shutdown()
    server.server_close()


def test_only_the_changed_folders_are_refreshed(rclone):
    url, calls, _ = rclone
    hook.Receiver(url).handle({"folders": ["/default", "/default/Films/A"]})
    assert calls == [
        ("/vfs/refresh", {"dir": "default"}),
        ("/vfs/refresh", {"dir": "default/Films/A"}),
    ]


def test_a_full_change_walks_the_mount(rclone):
    url, calls, _ = rclone
    hook.Receiver(url).handle({"full": True, "folders": []})
    assert calls == [("/vfs/refresh", {"recursive": "true"})]


def test_a_mount_below_the_root(rclone):
    url, calls, _ = rclone
    hook.Receiver(url, strip="/default").handle(
        {"folders": ["/default", "/default/Films", "/defaults/x", "/other"]}
    )
    assert [body for _, body in calls] == [{}, {"dir": "Films"}]


def test_rclone_is_asked_again(rclone, monkeypatch):
    monkeypatch.setattr(hook, "RETRY_SECONDS", 0)
    url, calls, state = rclone
    state["fail"] = 2
    hook.Receiver(url).handle({"folders": ["/a"]})
    assert len(calls) == 1


def test_the_command_gets_the_call(rclone, tmp_path):
    url, _, _ = rclone
    out = tmp_path / "out"
    code = f"import sys;open({str(out)!r},'w').write(sys.stdin.read())"
    call = {"folders": ["/a"]}
    hook.Receiver(url, command=f'{sys.executable} -c "{code}"').handle(call)
    assert json.loads(out.read_text()) == call


def test_calls_need_the_token(rclone):
    url, calls, _ = rclone
    receiver = hook.Receiver(url)
    server = hook.make_server("127.0.0.1", 0, "secret", receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=receiver.work, daemon=True).start()

    def post(token, body=b'{"folders": ["/a"]}'):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
        conn.request("POST", "/", body, {"Authorization": f"Bearer {token}"})
        return conn.getresponse().status

    try:
        assert post("wrong") == 401
        assert post("secret", b"nonsense") == 400
        assert post("secret") == 202
        receiver.calls.join()
        assert calls == [("/vfs/refresh", {"dir": "a"})]
    finally:
        server.shutdown()
        server.server_close()
