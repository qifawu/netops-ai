"""通用通知通道（基于 Apprise）：配置解析、标签筛选、错误不泄露地址、真实走一遍本地 webhook。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from netops_ai import outbox as OB

apprise = pytest.importorskip("apprise")


class _Hook(BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Hook.got.append(json.loads(self.rfile.read(n) or b"{}"))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def hook():
    _Hook.got = []
    srv = HTTPServer(("127.0.0.1", 0), _Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_parse_targets_and_tags():
    env = {"NOTIFY_URLS": "ops|json://a.example/x, mgmt|json://b.example/y\njson://c.example/z"}
    assert OB.notify_targets(env) == [("ops", "json://a.example/x"), ("mgmt", "json://b.example/y"), ("", "json://c.example/z")]
    assert OB.notify_tags(env) == ["mgmt", "ops"]


def test_not_configured_is_an_error(tmp_path):
    rec = OB.create(channel="notify", kind="t", subject="s", body="b", root=tmp_path)
    out = OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender({})}, root=tmp_path)
    assert out["status"] == "failed" and "not configured" in out["error"]


def test_real_webhook_roundtrip_and_tag_filter(tmp_path, hook):
    env = {"NOTIFY_URLS": f"ops|json://127.0.0.1:{hook}/a\nmgmt|json://127.0.0.1:{hook}/b"}
    rec = OB.create(channel="notify", kind="t", subject="标题", body="内容", to=["ops"], root=tmp_path)
    out = OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender(env)}, root=tmp_path)
    assert out["status"] == "sent", out
    assert len(_Hook.got) == 1 and _Hook.got[0]["title"] == "标题" and _Hook.got[0]["message"].startswith("内容")


def test_empty_to_sends_to_all(tmp_path, hook):
    env = {"NOTIFY_URLS": f"ops|json://127.0.0.1:{hook}/a\nmgmt|json://127.0.0.1:{hook}/b"}
    rec = OB.create(channel="notify", kind="t", subject="s", body="b", root=tmp_path)
    OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender(env)}, root=tmp_path)
    assert len(_Hook.got) == 2


def test_unknown_tag_rejected(tmp_path):
    env = {"NOTIFY_URLS": "ops|json://127.0.0.1:9/a"}
    rec = OB.create(channel="notify", kind="t", subject="s", body="b", to=["nope"], root=tmp_path)
    out = OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender(env)}, root=tmp_path)
    assert out["status"] == "failed" and "unknown notify tag" in out["error"]


def test_errors_never_leak_target_url(tmp_path):
    marker = "SUPERSECRETTOKEN123"
    env = {"NOTIFY_URLS": f"ops|json://127.0.0.1:1/{marker}"}  # 端口 1 连不上，发送必失败
    rec = OB.create(channel="notify", kind="t", subject="s", body="b", root=tmp_path)
    out = OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender(env)}, root=tmp_path)
    assert out["status"] == "failed" and marker not in json.dumps(out, ensure_ascii=False)


def test_invalid_url_error_has_no_url(tmp_path):
    env = {"NOTIFY_URLS": "notaschema://tok3n-xyz"}
    rec = OB.create(channel="notify", kind="t", subject="s", body="b", root=tmp_path)
    out = OB.approve_and_send(rec["id"], "me", {"notify": OB.notify_sender(env)}, root=tmp_path)
    assert out["status"] == "failed" and "tok3n-xyz" not in out["error"]
