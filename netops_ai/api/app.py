"""后端入口：Zabbix webhook、前端要的查询接口、对话，外加托管前端产物。

webhook 只收事件、立刻返回（Zabbix webhook 60s 硬超时），分析丢给 `BackgroundTasks`。
"""

from __future__ import annotations

from pathlib import Path

import json

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from . import dashboard
from .pipeline import _env, external_alert_context, process_alert
from .schemas import (
    BasicScheduleRequest,
    ChatRequest,
    GenericAlertPayload,
    InspectionConfigRequest,
    InspectionIgnoreRequest,
    PlaybookApproveRequest,
    PlaybookDraftRequest,
    PlaybookFileRequest,
    PlaybookFormToYamlRequest,
    PlaybookGraphRequest,
    PlaybookLintRequest,
    PlaybookProposeRequest,
    PlaybookValidateRequest,
    PlaybookRejectRequest,
    PlaybookReviewRequest,
    PlaybookRollbackRequest,
    TranslateRequest,
    ZabbixWebhookPayload,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="netops-ai webhook")


@app.on_event("startup")
def _start_schedule() -> None:
    from . import schedule

    schedule.start()


@app.on_event("startup")
def _warm_up() -> None:
    """后台预热：第一次打开「命令审计」要现 import 一整套 langchain（3 秒以上），「设备与拓扑」要现拉 NetBox。
    启动时在后台线程里先做掉，不拖慢启动，用户第一次点开页面就是热的。任何一步失败都不影响服务。"""
    import threading

    def work() -> None:
        for step in (
            lambda: __import__("netops_ai.graph.agent_loop"),
            lambda: __import__("netops_ai.graph.chat_agent"),
            lambda: dashboard.load_alerts(),
            lambda: __import__("netops_ai.topology", fromlist=["load_topology"]).load_topology(),
        ):
            try:
                step()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=work, name="warm-up", daemon=True).start()



# 对话里出的图存在这儿。**图必须回到对话里**——用 Grafana 接等于再多
# 一个服务、一个端口、一套登录，而要求是在一个系统里处理这些事。
from netops_ai.api.charts import CHART_DIR, render_chart_png  # noqa: E402

CHART_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/charts", StaticFiles(directory=str(CHART_DIR)), name="charts")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.post("/webhooks/zabbix")
def zabbix_webhook(payload: ZabbixWebhookPayload, background_tasks: BackgroundTasks) -> dict:
    background_tasks.add_task(process_alert, payload.model_dump())
    return {"status": "accepted", "eventid": payload.eventid}


@app.post("/webhooks/alerts")
def generic_alert(payload: GenericAlertPayload, background_tasks: BackgroundTasks, request: Request) -> dict:
    """中立告警入口（见 `GenericAlertPayload`）。配了 `ALERT_INGEST_TOKEN` 就要求请求头 `X-Alert-Token` 一致，
    没配不校验（跟 Zabbix webhook 一样，实验环境用；公网上必须放在带认证的反向代理后面）。"""
    import hmac

    token = _env().get("ALERT_INGEST_TOKEN", "")
    if token and not hmac.compare_digest(request.headers.get("X-Alert-Token", ""), token):
        return JSONResponse({"status": "unauthorized"}, status_code=401)
    norm = payload.model_dump()
    eventid = f"{norm['source']}-{norm['id']}"
    event = {"eventid": eventid, "name": norm["name"], "severity": norm["severity"], "clock": str(norm.get("time") or ""),
             "hostid": "", "host": norm["host"], "source": norm["source"]}
    # 上下文（要读拓扑，拓扑可能走 NetBox 网络请求）放到后台里算，接口本身立刻返回
    background_tasks.add_task(lambda: process_alert(event, context=external_alert_context(norm)))
    return {"status": "accepted", "eventid": eventid}



from netops_ai.api.topology_source import router as _topology_source_router  # noqa: E402

app.include_router(_topology_source_router)  # 拓扑数据中立导入/导出

from netops_ai.api.kb import router as _kb_router  # noqa: E402

app.include_router(_kb_router)  # 知识库页面：只读概览 + 检索试验台

from netops_ai.api.settings import router as _settings_router  # noqa: E402

app.include_router(_settings_router)  # 系统设置页：连接配置 + 运行参数，读写 .env

from netops_ai.api.plans import router as _plans_router  # noqa: E402

app.include_router(_plans_router)  # 巡检计划：对话制定 / 保存 / 启停 / 立即运行 / 历史 / 趋势

from netops_ai.api.traffic_reports import router as _traffic_reports_router  # noqa: E402

app.include_router(_traffic_reports_router)  # 链路流量日报 / 周报 / 月报 PDF（现生成现下载）

from netops_ai.api.traffic_reports import reports_router as _reports_router  # noqa: E402

app.include_router(_reports_router)  # CVE 报告 / 拓扑发现（HTML，按需生成）

from netops_ai.api.outbox import router as _outbox_router  # noqa: E402

app.include_router(_outbox_router)  # 对外发送草稿箱：列出 / 确认发送 / 丢弃


@app.get("/api")
def api_index() -> dict:
    """导航。`/` 给了前端页面。"""
    return {"name": "netops-ai", "docs": "/docs", "health": "/healthz"}


@app.get("/api/records")
def api_list_records() -> list[dict]:
    return dashboard.list_records()


@app.get("/api/records/{eventid}")
def api_get_record(eventid: str) -> JSONResponse:
    record = dashboard.load_record(eventid)
    if record is None:
        return JSONResponse({"error": f"找不到 eventid={eventid} 的记录"}, status_code=404)
    return JSONResponse(record)


@app.get("/api/records/{eventid}/report.md")
def api_export_report(eventid: str) -> PlainTextResponse:
    record = dashboard.load_record(eventid)
    if record is None:
        return PlainTextResponse(f"找不到 eventid={eventid} 的记录", status_code=404)
    return PlainTextResponse(
        dashboard.render_markdown_report(record),
        media_type="text/markdown",
        # 页面上点「导出报告」是要一个文件，不是在浏览器里打开一页纯文本
        headers={"Content-Disposition": f'attachment; filename="alert-{eventid}.md"'},
    )


@app.post("/api/translate")
def api_translate(body: TranslateRequest) -> JSONResponse:
    """界面切到英文时，AI 生成的自由文本（结论/理由/回答）按需翻译，磁盘缓存复用。
    只应传模型自己写的解读性文本，绝不能传设备/日志的逐字证据——见 translate.py 顶部说明。"""
    from .translate import TranslateError, translate_text

    try:
        return JSONResponse({"translated": translate_text(body.text, body.lang)})
    except TranslateError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


@app.get("/api/audit")
def api_audit() -> dict:
    return dashboard.build_audit_view(dashboard.load_alerts())


@app.get("/api/overview")
def api_overview() -> dict:
    """前端总览页。卡片和最近故障都来自 `records/` 里的真实记录。"""
    alerts = dashboard.load_alerts()
    return dashboard.build_overview(alerts, dashboard.build_incidents(alerts))


@app.get("/api/incidents")
def api_incidents() -> list:
    """一次故障一行，不是一条告警一行。含角色、证据、工具轨迹。"""
    return dashboard.build_incidents(dashboard.load_alerts())


# 历史告警（筛选 + 同类折叠 + 分页）和单条详情。上面的 /api/incidents 原样保留给总览和旧调用方；
# 列表页不再一次拉几 MB 的全量，只拉一页摘要，点哪条再按 ID 拉详情。**这两条要排在 /api/incidents/{id} 之前声明**。
@app.get("/api/incidents/list")
def api_incidents_list(range: str = "all", device: str = "", type: str = "", confidence: str = "",
                       unresolved: int = 0, page: int = 1, page_size: int = 30) -> dict:
    from . import incident_history as _ih

    return _ih.query_incidents(_ih.cached_incidents(), range_=range, device=device, fault_type=type,
                               confidence=confidence, unresolved=bool(unresolved), page=page, page_size=page_size)


@app.get("/api/incidents/{incident_id}")
def api_incident_detail(incident_id: str) -> JSONResponse:
    from . import incident_history as _ih

    inc = _ih.incident_detail(incident_id, _ih.cached_incidents())
    if inc is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(inc)


@app.get("/api/devices/{name}/history")
def api_device_history(name: str) -> dict:
    """一台设备的排查历史：过去的事件 + 基础 / 自定义巡检发现，倒序；巡检连续出现的同一条只算一条。"""
    from . import incident_history as _ih

    return _ih.build_device_history(name, _ih.cached_incidents())


@app.get("/api/status")
def api_status() -> JSONResponse:
    return JSONResponse(dashboard.build_status())


@app.get("/api/topology")
def api_topology(refresh: int = 0) -> JSONResponse:
    """`refresh=1`：作废缓存、现去 NetBox 取一次（页面上的「重新读取」按钮）。平时读缓存。"""
    if refresh:
        from netops_ai import topology as _topology

        _topology.invalidate_cache()
    alerts = dashboard.load_alerts()
    return JSONResponse(dashboard.build_topology_view(dashboard.build_incidents(alerts)))


def netbox_signature_ok(secret: str, body: bytes, header: str) -> bool:
    """NetBox webhook 的签名：`X-Hub-Signature: sha512=<hex(HMAC-SHA512(secret, body))>`。没配 secret 就不校验（实验环境）。"""
    import hmac

    if not secret:
        return True
    digest = hmac.new(secret.encode("utf-8"), body, "sha512").hexdigest()
    got = (header or "").split("=", 1)[-1].strip()
    return hmac.compare_digest(digest, got)


@app.post("/webhooks/netbox")
async def netbox_webhook(request: Request) -> JSONResponse:
    """NetBox 里设备/接口/线缆有增删改时（Event Rule → Webhook）通知我们：作废拓扑缓存，下次读取重新去 NetBox 取。"""
    from netops_ai import topology as _topology

    body = await request.body()
    if not netbox_signature_ok(_env().get("NETBOX_WEBHOOK_SECRET", ""), body, request.headers.get("X-Hub-Signature", "")):
        return JSONResponse({"status": "bad_signature"}, status_code=403)
    _topology.invalidate_cache()
    model = ""
    try:
        model = str(json.loads(body or b"{}").get("model") or "")
    except ValueError:
        pass
    return JSONResponse({"status": "cache_invalidated", "model": model})


@app.get("/api/inspection")
def api_get_inspection() -> JSONResponse:
    latest = dashboard.load_latest_inspection()
    if latest is None:
        return JSONResponse({"error": "还没跑过巡检，先 POST /api/inspection/run"}, status_code=404)
    # **返回前端要的形状，不是原始 payload。** 原来直接端 `latest` 出去，
    # 里面没有 `groups`，巡检页拿到就白屏——细节见 `build_inspection_view` 的注释。
    return JSONResponse(dashboard.build_inspection_view(latest))


# ---- 巡检配置（inspection.yaml）：阈值 / 范围 / 忽略清单 ----
# 只读写仓库根那一个 inspection.yaml，请求里没有任何路径参数。改完用 POST /api/inspection/run 重跑。

from netops_ai.inspection import config as _insp_config  # noqa: E402


@app.exception_handler(_insp_config.ConfigError)
async def _inspection_config_error_handler(request: Request, exc: _insp_config.ConfigError) -> JSONResponse:
    return JSONResponse({"message": str(exc)}, status_code=400)


def _inspection_config_view() -> dict:
    try:
        return {**_insp_config.describe(_insp_config.load_config()), "ignore_list": _insp_config.load_config().ignore}
    except _insp_config.ConfigError as exc:
        return {**_insp_config.describe(error=str(exc)), "ignore_list": []}


@app.get("/api/inspection/config")
def api_get_inspection_config() -> dict:
    return _inspection_config_view()


@app.put("/api/inspection/config")
def api_put_inspection_config(body: InspectionConfigRequest) -> dict:
    """整体替换 detectors 和 scope（没写的参数回到默认值），忽略清单不动。非法值 400 + 人话说明。"""
    _insp_config.save_config(body.detectors, body.scope)
    return _inspection_config_view()


@app.post("/api/inspection/ignore")
def api_add_inspection_ignore(body: InspectionIgnoreRequest) -> dict:
    _insp_config.add_ignore(body.host, body.item_key, body.reason)
    return _inspection_config_view()


@app.delete("/api/inspection/ignore")
def api_delete_inspection_ignore(host: str, item_key: str) -> dict:
    _cfg, removed = _insp_config.remove_ignore(host, item_key)
    if not removed:
        return JSONResponse({"message": "忽略清单里没有这一条"}, status_code=404)
    return _inspection_config_view()


@app.post("/api/inspection/run")
def api_run_inspection(background_tasks: BackgroundTasks) -> dict:
    # 扫 2000+ 监控项要跑几秒到几十秒，丢后台，不卡这次 HTTP 请求。趋势（读 Zabbix）和状态（登设备只读）一起跑。
    background_tasks.add_task(dashboard.run_full_inspection)
    return {"status": "started"}


@app.get("/api/inspection/export")
def api_export_inspection(format: str = "md") -> Response:
    """导出当前巡检报告：`md` 或自包含 `html`。内容就是页面那份数据，不另算。"""
    from netops_ai.inspection import export as _export

    latest = dashboard.load_latest_inspection()
    if latest is None:
        return JSONResponse({"error": "还没跑过巡检，先 POST /api/inspection/run"}, status_code=404)
    view = dashboard.build_inspection_view(latest)
    if format == "html":
        return Response(_export.render_html(view), media_type="text/html; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="inspection-report.html"'})
    if format == "md":
        return Response(_export.render_markdown(view), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="inspection-report.md"'})
    return JSONResponse({"error": "format 只支持 md / html"}, status_code=400)


@app.get("/api/inspection/builtin")
def api_builtin_inspections() -> dict:
    """两类内置（预设）巡检的概况，给巡检计划列表顶部的两行「预设」用：趋势巡检（读 Zabbix 历史）和
    状态巡检（登设备做固定四项只读检查）。它们由全局周期 `SCHEDULE_INTERVAL_MINUTES` 一起驱动，
    跟对话创建的计划是两套东西；周期改 `.env`（系统设置页）且要重启进程才生效，所以这里只读。"""
    from . import schedule

    env = dashboard._env()
    minutes = schedule.interval_minutes(env)
    state = schedule.load_state() or {}
    nxt = schedule.next_basic_run(env, state=state)
    next_at = nxt.isoformat(timespec="seconds") if nxt else None
    latest = dashboard.load_latest_inspection()
    view = dashboard.build_inspection_view(latest) if latest else {}
    status = view.get("status") or {}
    jobs = state.get("jobs") or {}
    return {
        "interval_minutes": minutes,
        "enabled": bool(minutes),
        "next_run_at": next_at,
        "rows": [
            {"key": "trend", "ok": (jobs.get("inspection") or {}).get("ok"),
             # 老记录没有 scanned_at：退到运行历史里最近一次趋势巡检的时间
             "last_run_at": view.get("scanned_at") or next((h.get("at") for h in view.get("history") or [] if h.get("kind") == "trend"), None),
             "summary": {k: view.get(k, 0) for k in ("finding_count", "scanned_hosts", "scanned_items")}},
            {"key": "status", "last_run_at": status.get("checked_at"), "ok": (jobs.get("inspection") or {}).get("ok"),
             "summary": status.get("summary") or {}},
        ],
    }


# ---- 基础巡检：说明（检查什么、规则、命令、阈值）+ 周期（读写 SCHEDULE_INTERVAL_MINUTES）----


def _basic_schedule_view() -> dict:
    from netops_ai.inspection.basic_spec import SCHEDULE_OPTIONS

    from . import schedule

    env = dashboard._env()
    minutes = schedule.interval_minutes(env)
    last = schedule.last_basic_run_at()
    nxt = schedule.next_basic_run(env)
    # 值是真实进程环境变量给的，写 .env 盖不住它：如实告诉页面（只看这一个键，不碰别的）
    import os

    from_process_env = "SCHEDULE_INTERVAL_MINUTES" in os.environ
    return {"interval_minutes": minutes, "options": list(SCHEDULE_OPTIONS),
            "last_run_at": last.isoformat(timespec="seconds") if last else None,
            "next_run_at": nxt.isoformat(timespec="seconds") if nxt else None,
            "overridden_by_process_env": from_process_env}


@app.get("/api/inspection/basic/spec")
def api_basic_spec(lang: str = "zh") -> dict:
    """基础巡检页顶部「这套基础巡检检查什么」：状态巡检每项的命令（现读 status.COMMANDS）/ 规则 / 范围，
    趋势检测器和当前阈值（现读 inspection.yaml），外加当前周期、上次和下次运行时间。只读。"""
    from netops_ai.inspection.basic_spec import build_spec

    return {**build_spec("en" if lang == "en" else "zh"), "schedule": _basic_schedule_view()}


@app.put("/api/inspection/basic/schedule")
def api_basic_schedule(body: BasicScheduleRequest) -> JSONResponse:
    """改基础巡检周期：写回 `.env` 的 SCHEDULE_INTERVAL_MINUTES（走设置页同一个原子写函数，只改这一个键）。
    0 = 关闭。只接受页面下拉里的几个值。定时线程每轮现读，下一轮就按新周期走。"""
    from netops_ai.inspection.basic_spec import SCHEDULE_OPTIONS

    from .settings import write_dotenv_updates

    if body.minutes not in SCHEDULE_OPTIONS:
        return JSONResponse({"message": f"minutes must be one of {', '.join(map(str, SCHEDULE_OPTIONS))} (0 = off)"}, status_code=400)
    write_dotenv_updates({"SCHEDULE_INTERVAL_MINUTES": str(body.minutes)})
    return JSONResponse(_basic_schedule_view())


@app.post("/api/schedule/run")
def api_schedule_run(background_tasks: BackgroundTasks) -> dict:
    """手动触发一轮定时任务，不等下一个周期。"""
    from . import schedule

    background_tasks.add_task(schedule.run_once)
    return {"status": "started"}


@app.post("/api/inspection/advise")
def api_advise_inspection(background_tasks: BackgroundTasks) -> JSONResponse:
    """给最近一次巡检出处置建议。**单独一个入口，不跟着页面加载跑**——
    这是巡检侧唯一一次模型调用，要花钱花时间（实测 59 秒），
    挂在 `GET /api/inspection` 上会变成"每刷一次页面烧一次钱"。
    """
    latest = dashboard.load_latest_inspection()
    if latest is None:
        return JSONResponse({"error": "还没跑过巡检，先 POST /api/inspection/run"}, status_code=404)
    def _run() -> None:
        from netops_ai.inspection import advise as _advise

        try:
            kept, _ignored = dashboard.split_ignored(latest, _insp_config.load_config())
        except _insp_config.ConfigError:
            kept = latest.get("findings") or []  # 配置文件坏了就别因此不出建议，按全部发现来
        _advise.save(_advise.advise({**latest, "findings": kept}, status=dashboard.load_latest_status()))

    background_tasks.add_task(_run)
    return JSONResponse({"status": "started"})


# 前端产物由这个进程托管。**必须挂在文件最后**：`StaticFiles` 挂在 `/` 会吃掉后面所有路径。
# 没 build 就不挂，接口照常能用。

_WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
if _WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(_WEB_DIST), html=True), name="web")
