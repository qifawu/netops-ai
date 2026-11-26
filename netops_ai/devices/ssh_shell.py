"""SSH 交互式 shell 适配器：给「SSH 服务端不支持 exec 通道」的网络设备用。

背景：`SSHDeviceAdapter` 每条命令走一次 `ssh host command`（exec 通道），Cisco IOS / Linux 都支持。
但有些厂商的 SSH 服务端会直接断开 exec 通道（日志里是 `The connection is closed by SSH Server`），认证本身是通过的，
只能开交互式 shell 再敲命令。这个适配器就是这条路：用 paramiko 开一个 shell 通道，认证由 SSH 完成，之后的提示符识别、
关分页、分页兜底、慢命令等待、串输出清理全部复用 `TelnetDeviceAdapter`（paramiko 的 Channel 提供跟 socket 一样的
recv / sendall / settimeout / gettimeout，所以那一套读写逻辑原样能用）。

闸门不变：命令一律先过 `DeviceAdapter.run()` 里的白名单，这个类只是换了「怎么把命令送到设备」。
配置：`DEVICE_TRANSPORT=ssh-shell`，字段沿用 `DEVICE_HOST / DEVICE_PORT / DEVICE_USERNAME / DEVICE_PASSWORD / DEVICE_VENDOR`。
"""
from __future__ import annotations

import os
import time

from .telnet import TelnetDeviceAdapter


class SSHShellDeviceAdapter(TelnetDeviceAdapter):
    def __init__(self, vendor: str | None = None, *, host: str | None = None, port: int | None = None,
                 username: str | None = None, password: str | None = None, timeout: float = 20.0,
                 allow_active_tests: bool = False) -> None:
        super().__init__(vendor, host=host, port=int(port if port is not None else os.environ.get("DEVICE_PORT", "22")),
                         username=username, password=password, timeout=timeout, allow_active_tests=allow_active_tests)
        self._client = None

    def _ensure_connected(self) -> None:
        if self._logged_in:
            return
        if not (self.host and self.username and self.password):
            raise RuntimeError("没配 DEVICE_HOST / DEVICE_USERNAME / DEVICE_PASSWORD，读一下 env.example 该填什么")
        import paramiko

        client = paramiko.SSHClient()
        # 实验网/内网设备首次连接没有已知主机指纹；不写 known_hosts（不碰 ~/.ssh），所以这里只在内存里接受。
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.load_system_host_keys = lambda *a, **k: None  # 不读用户已有的 known_hosts
        client.connect(self.host, port=self.port, username=self.username, password=self.password, timeout=self.timeout,
                       banner_timeout=self.timeout, auth_timeout=self.timeout, allow_agent=False, look_for_keys=False)
        chan = client.invoke_shell(width=250, height=1000)
        self._client, self._sock = client, chan
        chan.settimeout(self.timeout)
        # 登录后设备会先吐一屏欢迎信息再给提示符；先等到提示符出现
        banner = self._read_until_quiet(1.5)
        if not self._looks_complete(banner):
            chan.sendall(b"\r\n")
            banner += self._read_until_quiet(1.5)
        if not self._looks_complete(banner) and ">" not in banner and "#" not in banner and "$" not in banner:
            self.close()
            raise RuntimeError(f"ssh shell 没拿到提示符：{banner[-200:]!r}")
        self._logged_in = True
        from .telnet import _PAGING_COMMAND

        paging_cmd = _PAGING_COMMAND.get(self.vendor)
        if paging_cmd:
            self._drain(1.0)
            chan.sendall((paging_cmd + "\r\n").encode())
            self._read_until_quiet(1.0)
        time.sleep(0.1)

    def close(self) -> None:
        super().close()
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None
