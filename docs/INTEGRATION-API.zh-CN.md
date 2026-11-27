# 对接接口：告警进来、拓扑进来

（English: [INTEGRATION-API.md](INTEGRATION-API.md)）

不用先是 Zabbix / NetBox 也能接进来。两个入口都是普通 HTTP + JSON。

## 1. 告警入口 `POST /webhooks/alerts`

任何监控或告警系统（Prometheus Alertmanager、Grafana、LibreNMS、自写脚本）把下面这几个字段 POST 过来即可：

```json
{
  "source": "alertmanager",
  "id": "fp-123",
  "name": "BGP neighbor down",
  "host": "V1",
  "severity": "high",
  "time": 1795749000,
  "details": {"labels": {"job": "snmp"}}
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `source` | 是 | 来源名，字母数字和 `_-`，最长 32 |
| `id` | 是 | 来源自己的事件号，字母数字和 `_.-`，最长 64；落盘事件号是 `<source>-<id>`，不同来源的相同 id 不会撞 |
| `name` | 是 | 告警名 |
| `host` | 是 | 设备名，要能在拓扑里对上（名字或别名），对不上就只用告警自带的信息分析 |
| `severity` | 否 | 级别，原样进分析上下文 |
| `time` | 否 | 事件发生时刻，Unix 秒；不填用收到的时刻 |
| `details` | 否 | 来源的原始字段，原样进分析上下文 |

返回 `{"status":"accepted","eventid":"alertmanager-fp-123"}`，分析在后台跑。同一台设备连着来的告警会被合并成一个事件。

**鉴权**：配了环境变量 `ALERT_INGEST_TOKEN` 就必须带请求头 `X-Alert-Token`，不匹配返回 401；没配不校验（只适合实验环境，
公网上要放在带认证的反向代理后面）。Zabbix 自己的 `/webhooks/zabbix` 保持不变。路径放在 `/webhooks/` 下是因为它跟 Zabbix / NetBox 的 webhook 一样是机器对机器的入口，多用户版里不要求登录会话（靠上面的 token 保护）。

分析时设备命令取证照常；`zbx_*` 监控工具只有当这台主机也在 Zabbix 里才查得到数据，查不到时 agent 会改用设备命令。

## 2. 拓扑入口 `/api/topology/source`

拓扑数据的格式就是 `topology.yaml` 的数据部分：

```json
{"devices": [
  {"name": "R1", "host": "10.0.0.1", "role": "core", "aliases": ["r1-lab"],
   "links": [{"local_interface": "Gi0/1", "peer": "R2", "peer_interface": "Gi0/1"}]},
  {"name": "R2", "host": "10.0.0.2",
   "links": [{"local_interface": "Gi0/1", "peer": "R1", "peer_interface": "Gi0/1"}]}
]}
```

- `GET /api/topology/source`：当前拓扑，格式同上，可以原样再导入。
- `POST /api/topology/source/validate`：只校验不落盘，返回设备数、链路数和警告（比如链路指向拓扑里没有的设备）；格式不对返回 422 并说明哪一项。
- `PUT /api/topology/source`：覆盖 `topology.yaml`，先把旧文件备份成 `topology.yaml.bak-<时间>`。**默认禁用**：必须配
  `TOPOLOGY_ADMIN_TOKEN`，并带请求头 `X-Admin-Token`，否则 403 / 401。

NetBox 已启用时 NetBox 优先于 `topology.yaml`，PUT 的结果在 NetBox 关掉之前不会生效，返回里会明确提示。
LLDP 自动发现的结果、CMDB 导出、自写脚本，都是把数据转成上面的格式再 POST / PUT。
