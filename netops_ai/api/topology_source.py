"""拓扑数据的中立导入/导出接口（跟 NetBox / yaml 并列的第三种进来的方式）。

- `GET  /api/topology/source`   当前拓扑，格式就是 topology.yaml 的数据部分（`{"devices": [...]}`），可原样再 PUT 回去
- `POST /api/topology/source/validate`  只校验不落盘：返回设备数/链路数/问题，格式不对 422 并说明哪一项
- `PUT  /api/topology/source`   落盘覆盖 topology.yaml（先把旧文件备份成 topology.yaml.bak-<时间>）。**必须配
  `TOPOLOGY_ADMIN_TOKEN` 且请求头 `X-Admin-Token` 一致才允许，没配就整个禁用**——这是写配置的口子，默认关。

NetBox 已启用时 NetBox 优先于 yaml（见 `topology.load_topology`），PUT 的结果会被盖掉，所以返回里会带明确的提示。
任何来源（LLDP 自动发现的结果、CMDB 导出、手写脚本）想把拓扑给我们，都是把数据转成这个格式后 POST/PUT。
"""
from __future__ import annotations

import hmac
import os
import time

import yaml
from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from netops_ai import topology as T

router = APIRouter()


def _admin_token() -> str:
    try:
        from netops_ai.api.pipeline import _env

        return _env().get("TOPOLOGY_ADMIN_TOKEN", "")
    except Exception:  # noqa: BLE001
        return os.environ.get("TOPOLOGY_ADMIN_TOKEN", "")


def _to_data(topo: dict[str, T.TopologyDevice]) -> dict:
    out = []
    for d in topo.values():
        item: dict = {"name": d.name, "host": d.host}
        if d.aliases:
            item["aliases"] = list(d.aliases)
        if d.role:
            item["role"] = d.role
        if d.vendor:
            item["vendor"] = d.vendor
        if d.links:
            item["links"] = [{"local_interface": k.local_interface, "peer": k.peer, "peer_interface": k.peer_interface}
                             for k in d.links]
        out.append(item)
    return {"devices": out}


def _summary(topo: dict[str, T.TopologyDevice]) -> dict:
    names = set(topo)
    dangling = sorted({f"{d.name}.{k.local_interface} -> {k.peer}" for d in topo.values() for k in d.links
                       if k.peer not in names and T.resolve_device(topo, k.peer) is None})
    return {"devices": len(topo), "links": sum(len(d.links) for d in topo.values()),
            "warnings": [f"链路指向拓扑里没有的设备：{x}" for x in dangling]}


@router.get("/api/topology/source")
def get_source() -> JSONResponse:
    return JSONResponse({"source": T.LAST_SOURCE, "data": _to_data(T.load_topology())})


@router.post("/api/topology/source/validate")
def validate_source(data: dict) -> JSONResponse:
    try:
        topo = T.parse_topology_data(data)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
    return JSONResponse({"ok": True, **_summary(topo)})


@router.put("/api/topology/source")
def put_source(data: dict, x_admin_token: str = Header(default="")) -> JSONResponse:
    token = _admin_token()
    if not token:
        return JSONResponse({"ok": False, "error": "导入已禁用：没有配置 TOPOLOGY_ADMIN_TOKEN"}, status_code=403)
    if not hmac.compare_digest(x_admin_token, token):
        return JSONResponse({"ok": False, "error": "X-Admin-Token 不对"}, status_code=401)
    try:
        topo = T.parse_topology_data(data)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
    path = T.TOPOLOGY_PATH
    backup = ""
    if path.exists():
        backup = f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        (path.parent / backup).write_bytes(path.read_bytes())  # 先备份，写坏了能回滚
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(_to_data(topo), allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)
    T.invalidate_cache()
    res = {"ok": True, "backup": backup, **_summary(topo)}
    if T.LAST_SOURCE == "netbox":
        res["warnings"] = res["warnings"] + ["NetBox 已启用，它优先于 topology.yaml：这次写入的内容在 NetBox 关掉之前不会生效"]
    return JSONResponse(res)
