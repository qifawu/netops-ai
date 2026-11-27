"""真连设备（telnet）。跟 `ssh.py` 是同一个 `DeviceAdapter` 接口的另一种传输方式。

纯标准库 `socket`，不引入新依赖。**telnet 是明文协议**，生产环境里只应该出现在
console 线这类应急/带外场景，不是给 VTY 远程管理面的通用建议。
"""

from __future__ import annotations

import os
import re
import socket
import time

from .base import DeviceAdapter

_PAGING_COMMAND = {
    "cisco": "terminal length 0",
}
# `$`：Cumulus（Linux shell）普通用户提示符形如 `cumulus@cumulus:mgmt:~$`，所以字符类里要有 `@ ~`
_PROMPT_RE = re.compile(r"(?:^|\r?\n)(?:[A-Za-z0-9_.:/()@~-]+[>#$]|<[^>\r\n]+>|\[[^\]\r\n]+\])\s*$")
_MORE_RE = re.compile(r"-{2,}\s*More\s*-{2,}\s*")  # `---- More ----`（各家设备分页提示基本都是这个样子）
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # 翻页时设备用光标控制序列擦掉 More 那行
_LOGIN_PROMPT_RE =re.compile(r"(?:username|login|password)\s*:\s*$", re.IGNORECASE)


class TelnetDeviceAdapter(DeviceAdapter):
    """配置字段名照 `env.example`：`DEVICE_HOST`/`DEVICE_TELNET_PORT`/
    `DEVICE_USERNAME`/`DEVICE_PASSWORD`/`DEVICE_VENDOR`。跟 `SSHDeviceAdapter`
    一样，这个账号必须是设备侧的只读账号——闸门是 `DeviceAdapter.run()` 里的
    白名单，这个类不做也做不到验证"对方账号是不是真的只读"。
    """

    def __init__(
        self,
        vendor: str | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 10.0,
        allow_active_tests: bool = False,
    ) -> None:
        super().__init__(vendor or os.environ.get("DEVICE_VENDOR", ""), allow_active_tests=allow_active_tests)
        self.host = host or os.environ.get("DEVICE_HOST", "")
        self.port = int(port if port is not None else os.environ.get("DEVICE_TELNET_PORT", "23"))
        self.username = username or os.environ.get("DEVICE_USERNAME", "")
        self.password = password or os.environ.get("DEVICE_PASSWORD", "")
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._logged_in = False

    def _read_until_quiet(self, wait: float = 1.5) -> str:
        deadline = time.monotonic() + self.timeout
        data = b""
        old_timeout = self._sock.gettimeout() if hasattr(self._sock, "gettimeout") else self.timeout
        self._sock.settimeout(min(0.2, self.timeout))
        last_data = time.monotonic()
        try:
            while time.monotonic() < deadline:
                try:
                    chunk = self._sock.recv(8192)
                except socket.timeout:
                    # 已有数据但还没见到提示符：慢命令（设备在算，比如 `display current-configuration | include`）
                    # 会先回显命令、静默好几秒才出结果。以前这里一静默 0.2 秒就返回，慢命令只拿到回显、输出是空的。
                    # 现在要静默满 `wait` 秒才算读完；见到提示符的情况在下面照旧立即返回。
                    if data and time.monotonic() - last_data >= wait:
                        return data.decode(errors="replace")
                    continue
                if not chunk:
                    break
                data += chunk
                last_data = time.monotonic()
                text = data.decode(errors="replace")
                if self._looks_complete(text):
                    return text
        finally:
            self._sock.settimeout(old_timeout)
        return data.decode(errors="replace")

    def _read_extra(self, wait: float) -> str:
        """最多再等 `wait` 秒，看有没有后续数据；没有返回空串。"""
        if not hasattr(self._sock, "gettimeout"):  # 测试里的假 socket：排好的数据没有「迟到的后续」，一次 recv 吃掉边界标记就行
            try:
                chunk = self._sock.recv(8192)
            except socket.timeout:
                return ""
            return chunk.decode(errors="replace") if chunk else ""
        old = self._sock.gettimeout()
        self._sock.settimeout(wait)
        try:
            data = self._sock.recv(8192)
        except socket.timeout:
            return ""
        finally:
            self._sock.settimeout(old)
        return data.decode(errors="replace") if data else ""

    @staticmethod
    def _looks_complete(text: str) -> bool:
        tail = text[-200:]
        return bool(_PROMPT_RE.search(tail) or _LOGIN_PROMPT_RE.search(tail))

    def _ensure_connected(self) -> None:
        if self._logged_in:
            return
        if not self.host:
            raise RuntimeError("没配 DEVICE_HOST，读一下 env.example 该填什么")

        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._sock.settimeout(self.timeout)
        banner = self._read_until_quiet(1.0)  # 欢迎 banner / Username: 提示

        if self.username:
            # 控制台口连上后常常静默（只有 telnet 协商字节），要先回车才会吐出 Username: 提示（真机实测如此）；
            # 没等到提示就直接发用户名，会被当成一条「认证失败」并被设备锁几秒
            if not _LOGIN_PROMPT_RE.search(banner[-200:]):
                self._sock.sendall(b"\r\n")
                self._read_until_quiet(1.5)
            self._sock.sendall((self.username + "\r\n").encode())
            self._read_until_quiet(1.0)  # Password: 提示
            self._sock.sendall((self.password + "\r\n").encode())
            out = self._read_until_quiet(1.5)
        else:  # 空用户名 = 这个口不要求登录（比如实验环境里没配 AAA 的控制台），回车拿提示符
            self._sock.sendall(b"\r\n")
            out = self._read_until_quiet(1.5)

        if ">" not in out and "#" not in out and "$" not in out:
            self.close()
            raise RuntimeError(f"telnet 登录失败，没拿到期望的提示符：{out[-200:]!r}")

        self._logged_in = True

        paging_cmd = _PAGING_COMMAND.get(self.vendor)
        if paging_cmd:
            self._drain(1.0)  # 登录后设备常接着吐告警/提示，先等它吐完再敲，免得关分页命令被吃掉
            self._sock.sendall((paging_cmd + "\r\n").encode())
            self._read_until_quiet(1.0)

    def _drain(self, quiet: float = 0.4) -> None:
        """发命令前先把上一条命令没读完的尾巴（慢设备的输出、迟到的提示符）清掉，否则会串进这一条的回显里，
        表现为「这条命令输出为空、下一条输出里带着上一条的命令」（真机实测如此）。"""
        if not hasattr(self._sock, "gettimeout"):  # 测试里的假 socket：数据是预先排好的，没有"迟到的尾巴"可清
            return
        old = self._sock.gettimeout()
        self._sock.settimeout(quiet)
        try:
            while True:
                try:
                    if not self._sock.recv(8192):
                        break
                except socket.timeout:
                    break
        finally:
            self._sock.settimeout(old)

    def _execute_one(self, command: str) -> str:
        self._ensure_connected()
        self._drain()
        self._sock.sendall((command + "\r\n").encode())
        raw = self._read_until_quiet(2.5)
        # 「看起来像提示符」不等于读完了：有的设备配置第一行是方括号版本号（形如 `[V300R022C00SPC100]`），跟方括号形式的系统视图提示符长得一样，
        # 设备还在往外吐配置。像提示符时再多等 0.4 秒看有没有后续数据，有就接着读（真提示符之后不会再有数据，只多花 0.4 秒）。
        for _ in range(2000):
            if not self._looks_complete(raw):
                break
            more = self._read_extra(0.4)
            if not more:
                break
            raw += more
            if not self._looks_complete(raw):
                raw += self._read_until_quiet(2.5)
        # 分页兜底：关分页命令偶尔被登录后的提示/告警吃掉（真机实测），输出会停在 `---- More ----`。
        # 这种情况每遇到一次发一个空格翻页，直到出现真正的提示符；上限防止死循环。
        for _ in range(300):
            if not _MORE_RE.search(raw[-120:]):
                break
            self._sock.sendall(b" ")
            raw += self._read_until_quiet(2.5)
        raw = _MORE_RE.sub("", _ANSI_RE.sub("", raw))
        return self._strip_echo_and_prompt(raw, command)

    @staticmethod
    def _strip_echo_and_prompt(raw: str, command: str) -> str:
        """telnet 是真终端会回显敲的内容，输出形如：
        `<命令回显>\\n<设备真正的输出...>\\n<提示符>\\n<提示符>`——
        去掉首行的命令回显和结尾重复的空提示符行，只留设备真正的输出。
        """
        lines = raw.splitlines()
        if lines and command in lines[0]:
            lines = lines[1:]
        while lines and (not lines[-1].strip() or TelnetDeviceAdapter._is_prompt_line(lines[-1].strip())):
            if len(lines[-1].strip()) > 40:
                # 太长不像是单纯的提示符行，保留（避免误删真实输出）
                break
            lines.pop()
        return "\n".join(lines).strip("\n")

    @staticmethod
    def _is_prompt_line(line: str) -> bool:
        return bool(re.fullmatch(r"(?:[A-Za-z0-9_.:/()@~-]+[>#$]|<[^>\r\n]+>|\[[^\]\r\n]+\])", line))

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._logged_in = False
