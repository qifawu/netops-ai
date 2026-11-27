"""用 claude -p 实测工具时发现的三个问题的回归测试。"""
from netops_ai.devices.base import DeviceAdapter, _device_refusal
from netops_ai.devices.whitelist import CommandWhitelist


class _Fake(DeviceAdapter):
    def __init__(self, out):
        super().__init__("cisco")
        self.out = out

    def _execute_one(self, command):
        return self.out


def test_device_side_refusal_is_not_ok():
    r = _Fake('Line has invalid autocommand "show archive log config all"').run("show version")
    assert r.allowed and not r.ok and "设备拒绝执行" in r.error


def test_invalid_input_marker_is_refusal():
    assert _device_refusal("          ^\n% Invalid input detected at '^' marker.\n")
    assert _device_refusal("% Ambiguous command:  \"show i\"")


def test_normal_output_is_not_refusal():
    assert _device_refusal("*Nov 27 11:07:21: %BGP-5-ADJCHANGE: neighbor 10.0.0.2 Down") == ""
    assert _device_refusal("") == ""
    assert _device_refusal("x" * 1000) == ""
    assert _Fake("Cisco IOS Software, Version 15.9").run("show version").ok


def test_pipe_regex_alternation_with_last_word_allowed():
    w = CommandWhitelist("cisco")
    assert w.check("show ip bgp neighbors 10.0.0.2 | include BGP state|Last reset|Last read").allowed


def test_pipe_real_second_clause_still_denied():
    w = CommandWhitelist("cisco")
    for cmd in ("show version | include a | include b", "show version | include a|redirect flash:x",
                "show version | include a | last 5", "show logging | include x|tee flash:y"):
        assert not w.check(cmd).allowed, cmd


def test_zbx_relative_time_never_before_alert_clock():
    """监控服务器时钟比本机快（告警时刻在「未来」）时，-1h 的窗口必须落在告警之前一小时，而不是整个早于告警 8 小时。"""
    import time

    from netops_ai.zabbix import cli

    future = int(time.time()) + 8 * 3600
    tok = cli._NOW_FLOOR.set(future)
    try:
        assert cli.parse_time("-1h") == future - 3600
    finally:
        cli._NOW_FLOOR.reset(tok)
    # 没设下限时行为不变
    assert abs(cli.parse_time("-1h") - (int(time.time()) - 3600)) <= 2


def test_zbx_floor_ignored_when_alert_is_in_the_past():
    import time

    from netops_ai.zabbix import cli

    tok = cli._NOW_FLOOR.set(int(time.time()) - 86400)
    try:
        assert abs(cli.parse_time("-1h") - (int(time.time()) - 3600)) <= 2
    finally:
        cli._NOW_FLOOR.reset(tok)


def test_syslog_has_exclude_param():
    from netops_ai.zabbix import cli

    spec = next(c for c in cli.COMMANDS if c.name == "syslog")
    assert "exclude" in [p.name for p in spec.params]


def test_syslog_dedup_distinguishes_exclude():
    from netops_ai.graph.agent_loop import ChatRunTrace, AgentLoopBudget, ToolCallRecord

    b = AgentLoopBudget.unbounded(max_tokens=0)
    tr = ChatRunTrace(trace_id="t", question="q", session_id="s", budget=b.__dict__.copy(), plan="", sop=None)
    a1 = {"host": "V1", "since": "1000000", "until": "1003600", "include": "", "exclude": ""}
    tr.record_tool_call(ToolCallRecord(tool="zbx_syslog", args=a1, ok=True), b)
    assert tr.find_history_duplicate("zbx_syslog", a1) is not None
    assert tr.find_history_duplicate("zbx_syslog", {**a1, "exclude": "PDU INFO"}) is None
