# Integration API: alerts in, topology in

You do not need Zabbix or NetBox to feed the system. Both entry points are plain HTTP + JSON.
(中文版：[INTEGRATION-API.zh-CN.md](INTEGRATION-API.zh-CN.md))

## 1. Alert entry: `POST /webhooks/alerts`

Any monitoring or alerting system (Prometheus Alertmanager, Grafana, LibreNMS, your own script) can POST these fields:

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

| Field | Required | Notes |
|---|---|---|
| `source` | yes | Source name, letters/digits/`_-`, up to 32 chars |
| `id` | yes | The source's own event id, letters/digits/`_.-`, up to 64 chars. The stored event id is `<source>-<id>`, so equal ids from different sources never collide |
| `name` | yes | Alert name |
| `host` | yes | Device name; it should match the topology (name or alias). If it does not, the analysis uses only what the alert itself carries |
| `severity` | no | Passed into the analysis context as-is |
| `time` | no | When it happened, Unix seconds; defaults to the time received |
| `details` | no | The source's raw fields, passed into the analysis context as-is |

Returns `{"status":"accepted","eventid":"alertmanager-fp-123"}`; the analysis runs in the background. Consecutive alerts for the same device are merged into one incident.

**Auth.** If the environment variable `ALERT_INGEST_TOKEN` is set, requests must carry the header `X-Alert-Token`; a mismatch returns 401. If it is not set, nothing is checked (lab use only; put the service behind an authenticating reverse proxy on any real network). The Zabbix webhook `/webhooks/zabbix` is unchanged.

Evidence gathering over device commands works as usual. The `zbx_*` monitoring tools return data only if the host is also in Zabbix; otherwise the agent falls back to device commands.

## 2. Topology entry: `/api/topology/source`

The data format is the data part of `topology.yaml`:

```json
{"devices": [
  {"name": "R1", "host": "10.0.0.1", "role": "core", "aliases": ["r1-lab"],
   "links": [{"local_interface": "Gi0/1", "peer": "R2", "peer_interface": "Gi0/1"}]},
  {"name": "R2", "host": "10.0.0.2",
   "links": [{"local_interface": "Gi0/1", "peer": "R1", "peer_interface": "Gi0/1"}]}
]}
```

- `GET /api/topology/source`: the current topology in the same format; it can be imported back as is.
- `POST /api/topology/source/validate`: validate only, nothing is written. Returns device count, link count and warnings (for example a link pointing at a device that is not in the topology); a malformed document returns 422 and says which item is wrong.
- `PUT /api/topology/source`: overwrites `topology.yaml` after backing the old file up as `topology.yaml.bak-<timestamp>`. **Disabled by default**: set `TOPOLOGY_ADMIN_TOKEN` and send the header `X-Admin-Token`, otherwise 403 / 401.

LLDP discovery results, a CMDB export or your own script all work the same way: convert to the format above, then POST / PUT.
