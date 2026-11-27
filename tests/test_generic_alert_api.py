"""中立告警入口 POST /webhooks/alerts：校验、鉴权、落到 process_alert 的形状。"""
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from netops_ai.api import app as app_mod
from netops_ai.api import pipeline as P

OK = {"source": "alertmanager", "id": "fp-123", "name": "BGP neighbor down", "host": "V1", "severity": "high", "time": 1795749000,
      "details": {"labels": {"job": "snmp"}}}


@pytest.fixture
def client():
    return TestClient(app_mod.app)


def test_accepts_and_dispatches(client):
    with mock.patch.object(app_mod, "process_alert") as pa, mock.patch.object(app_mod, "external_alert_context", return_value=("t", "ext:alertmanager:V1", 1, "", {})):
        r = client.post("/webhooks/alerts", json=OK)
    assert r.status_code == 200 and r.json() == {"status": "accepted", "eventid": "alertmanager-fp-123"}
    ev = pa.call_args.args[0]
    assert ev["eventid"] == "alertmanager-fp-123" and ev["host"] == "V1" and ev["source"] == "alertmanager"
    assert pa.call_args.kwargs["context"][1] == "ext:alertmanager:V1"


@pytest.mark.parametrize("bad", [
    {**OK, "id": "../../etc/passwd"},
    {**OK, "id": "a b"},
    {**OK, "source": "x/y"},
    {**OK, "host": ""},
    {k: v for k, v in OK.items() if k != "name"},
])
def test_rejects_unsafe_or_incomplete(client, bad):
    assert client.post("/webhooks/alerts", json=bad).status_code == 422


def test_token_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_env", lambda: {"ALERT_INGEST_TOKEN": "s3"})
    with mock.patch.object(app_mod, "process_alert"):
        assert client.post("/webhooks/alerts", json=OK).status_code == 401
        assert client.post("/webhooks/alerts", json=OK, headers={"X-Alert-Token": "wrong"}).status_code == 401
        assert client.post("/webhooks/alerts", json=OK, headers={"X-Alert-Token": "s3"}).status_code == 200


def test_external_context_shape(monkeypatch):
    from netops_ai import topology as T

    dev = mock.Mock(host="192.0.2.50")
    monkeypatch.setattr(T, "load_topology", lambda: {})
    monkeypatch.setattr(T, "resolve_device", lambda topo, name: dev)
    text, hostid, clock, err, meta = P.external_alert_context({**OK})
    assert hostid == "ext:alertmanager:V1" and clock == 1795749000 and err == ""
    assert "BGP neighbor down" in text and "192.0.2.50" in text and "fp-123" not in hostid
    assert meta["device_host"] == "192.0.2.50" and meta["tags"] == []


def test_process_alert_uses_supplied_context(monkeypatch):
    called = {}
    monkeypatch.setattr(P, "fetch_zabbix_context", lambda e: called.setdefault("zbx", True) and ("", "", 0, "x", {}))
    monkeypatch.setattr(P, "_write_pending_stub", lambda a: None)
    monkeypatch.setattr(P, "_register_in_window", lambda *a, **k: None, raising=False)
    ctx = ("正文", "ext:s:H", 1795749000, "", {"triggerid": "", "tags": [], "interfaces": [], "name": "n", "device_host": ""})
    try:
        P.process_alert({"eventid": "s-1", "name": "n"}, context=ctx)
    except Exception:  # noqa: BLE001 - 窗口/分析后半段不在这个测试范围，只验证没去 Zabbix 取
        pass
    assert "zbx" not in called
