"""拓扑中立导入/导出接口：校验、鉴权默认关、备份、往返一致。"""
import pytest
import yaml
from fastapi.testclient import TestClient

from netops_ai import topology as T
from netops_ai.api import app as app_mod
from netops_ai.api import topology_source as TS

GOOD = {"devices": [
    {"name": "R1", "host": "10.0.0.1", "role": "core", "aliases": ["r1-lab"],
     "links": [{"local_interface": "Gi0/1", "peer": "R2", "peer_interface": "Gi0/1"}]},
    {"name": "R2", "host": "10.0.0.2", "links": [{"local_interface": "Gi0/1", "peer": "R1", "peer_interface": "Gi0/1"}]},
]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "topology.yaml"
    path.write_text(yaml.safe_dump({"devices": [{"name": "OLD", "host": "1.1.1.1"}]}), encoding="utf-8")
    monkeypatch.setattr(T, "TOPOLOGY_PATH", path)
    monkeypatch.setattr(T, "load_topology", lambda p=path: T._load_topology_file(p))
    monkeypatch.setattr(TS, "_admin_token", lambda: "tok")
    return path, TestClient(app_mod.app)


def test_validate_ok_and_counts(env):
    _, c = env
    r = c.post("/api/topology/source/validate", json=GOOD)
    assert r.status_code == 200 and r.json()["devices"] == 2 and r.json()["links"] == 2 and r.json()["warnings"] == []


def test_validate_reports_dangling_peer(env):
    _, c = env
    bad = {"devices": [{"name": "R1", "host": "h", "links": [{"local_interface": "a", "peer": "GHOST", "peer_interface": "b"}]}]}
    r = c.post("/api/topology/source/validate", json=bad)
    assert r.status_code == 200 and any("GHOST" in w for w in r.json()["warnings"])


@pytest.mark.parametrize("bad", [{}, {"devices": "x"}, {"devices": [{"name": "A"}]},
                                 {"devices": [{"name": "A", "host": "h", "links": [{"peer": "B"}]}]}])
def test_validate_rejects_malformed(env, bad):
    _, c = env
    r = c.post("/api/topology/source/validate", json=bad)
    assert r.status_code == 422 and r.json()["ok"] is False


def test_put_disabled_without_token_config(env, monkeypatch):
    _, c = env
    monkeypatch.setattr(TS, "_admin_token", lambda: "")
    assert c.put("/api/topology/source", json=GOOD, headers={"X-Admin-Token": "x"}).status_code == 403


def test_put_requires_matching_token(env):
    _, c = env
    assert c.put("/api/topology/source", json=GOOD).status_code == 401
    assert c.put("/api/topology/source", json=GOOD, headers={"X-Admin-Token": "bad"}).status_code == 401


def test_put_writes_backs_up_and_round_trips(env):
    path, c = env
    r = c.put("/api/topology/source", json=GOOD, headers={"X-Admin-Token": "tok"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["backup"].startswith("topology.yaml.bak-")
    assert (path.parent / r.json()["backup"]).exists()
    assert set(T._load_topology_file(path)) == {"R1", "R2"}
    got = c.get("/api/topology/source").json()["data"]
    assert {d["name"] for d in got["devices"]} == {"R1", "R2"}
    assert c.post("/api/topology/source/validate", json=got).status_code == 200


def test_put_invalid_leaves_file_untouched(env):
    path, c = env
    before = path.read_text(encoding="utf-8")
    assert c.put("/api/topology/source", json={"devices": [{"name": "A"}]}, headers={"X-Admin-Token": "tok"}).status_code == 422
    assert path.read_text(encoding="utf-8") == before


def test_vendor_field_round_trips(env):
    path, c = env
    data = {"devices": [{"name": "X1", "host": "10.9.9.9", "vendor": "Cisco"}]}
    assert c.put("/api/topology/source", json=data, headers={"X-Admin-Token": "tok"}).status_code == 200
    topo = T._load_topology_file(path)
    assert topo["X1"].vendor == "cisco"
    assert c.get("/api/topology/source").json()["data"]["devices"][0]["vendor"] == "cisco"
