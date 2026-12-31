#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ADB 网络试验台 / android-netctl

通过 adb 在真实安卓设备上调节"网络强度"（延迟、抖动、丢包、带宽），
并一键放行 / 阻断外网、开关 Wi-Fi、移动数据、飞行模式。

实现方式：
  * 有 root  —— `tc` + `netem`/`htb` 精确整形出口流量，`iptables` 精确阻断公网（保留局域网）
  * 无 root  —— 自动降级为本地限速 / 黑洞代理（adb reverse + 全局 http_proxy）

零第三方依赖（仅 Python 3 标准库）。用法：
    python3 netctl.py            # 启动后浏览器打开 http://127.0.0.1:8770
    可选参数：--port --proxy-port --host --adb --no-open
"""

import argparse
import json
import os
import random
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"

# ---------------------------------------------------------------- 基础设施

LOG = deque(maxlen=400)
LOG_LOCK = threading.Lock()

# 每台设备最近一次生效的整形配置
APPLIED = {}
APPLIED_LOCK = threading.Lock()

_CACHE = {}
_CACHE_LOCK = threading.Lock()


def log_event(serial, cmd, rc, out=""):
    item = {
        "t": time.strftime("%H:%M:%S"),
        "serial": serial,
        "cmd": cmd,
        "rc": rc,
        "out": (out or "").strip()[:1000],
    }
    with LOG_LOCK:
        LOG.append(item)
    return item


def cached(key, ttl, fn):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _CACHE_LOCK:
        _CACHE[key] = (now, value)
    return value


class AdbError(RuntimeError):
    """adb 相关错误，直接透传给前端展示。"""


class Adb:
    def __init__(self, exe=None):
        self.exe = exe or os.environ.get("ADB") or shutil.which("adb") or "adb"

    def run(self, args, timeout=30):
        try:
            p = subprocess.run(
                [self.exe, *args], capture_output=True, text=True, timeout=timeout
            )
        except FileNotFoundError:
            raise AdbError(
                "未找到 adb：请安装 Android Platform Tools 并加入 PATH，"
                "或用 ADB=/path/to/adb 指定"
            )
        except subprocess.TimeoutExpired:
            return 124, "命令执行超时"
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def version(self):
        rc, out = self.run(["version"], timeout=10)
        first = out.strip().splitlines()[0] if out.strip() else ""
        return first


ADB = Adb()


# ---------------------------------------------------------------- 设备抽象


class Device:
    def __init__(self, adb, serial):
        self.adb = adb
        self.serial = serial
        self._root = None

    # --- 基础执行 -------------------------------------------------------
    def raw(self, cmd, timeout=30):
        return self.adb.run(["-s", self.serial, "shell", cmd], timeout=timeout)

    def prop(self, name):
        rc, out = self.raw(f"getprop {name}", timeout=15)
        return rc, out.strip()

    def rsh(self, cmd, timeout=30):
        """以 root 身份执行（自动适配 adbd 本身是 root / 需要 su 的机型）。"""
        mode = self.root_mode()
        if mode == "shell":
            return self.raw(cmd, timeout)
        if mode == "su":
            return self.raw(f"su -c {shlex.quote(cmd)}", timeout)
        raise AdbError("设备未 root，无法执行需要 root 的命令")

    # --- 能力探测 -------------------------------------------------------
    def root_mode(self, refresh=False):
        if self._root and not refresh:
            return self._root
        rc, out = self.raw("id -u", timeout=15)
        if rc == 0 and out.strip().splitlines() and out.strip().splitlines()[0].strip() == "0":
            self._root = "shell"
            return self._root
        rc, out = self.raw("su -c 'id -u'", timeout=15)
        if rc == 0 and "0" in out.split():
            self._root = "su"
            return self._root
        self._root = "none"
        return self._root

    def ifaces(self):
        """返回正在承载默认路由的网络接口（wlan0 / rmnet_data0 ...）。"""
        found = []
        rc, out = self.raw("ip -o -4 route show default", timeout=15)
        for line in out.splitlines():
            m = re.search(r"\bdev\s+(\S+)", line)
            if m and m.group(1) not in found:
                found.append(m.group(1))
        if not found:
            rc, out = self.raw("ip -o link show up", timeout=15)
            for line in out.splitlines():
                m = re.match(r"\s*\d+:\s+([^:@\s]+)", line)
                if m and re.match(r"^(wlan|rmnet|eth|ccmni|radio|usb)", m.group(1)):
                    found.append(m.group(1))
        return found

    def gateway(self):
        rc, out = self.raw("ip -o -4 route show default", timeout=15)
        m = re.search(r"via\s+([\d.]+)", out)
        return m.group(1) if m else ""

    def info(self):
        rc, model = self.prop("ro.product.model")
        rc, brand = self.prop("ro.product.brand")
        rc, release = self.prop("ro.build.version.release")
        rc, sdk = self.prop("ro.build.version.sdk")
        return {
            "model": model or "未知机型",
            "brand": brand,
            "android": release,
            "sdk": sdk,
        }

    # --- tc 整形 --------------------------------------------------------
    def tc_show(self):
        rows = []
        for dev in self.ifaces():
            rc, out = self.rsh(f"tc qdisc show dev {dev}", timeout=15)
            rows.append({"dev": dev, "text": out.strip() if rc == 0 else "", "rc": rc})
        return rows


def tc_plan(dev, delay, jitter, loss, kbps):
    """把参数翻译成 tc 命令序列：htb 限带宽 + netem 加损伤。"""
    cmds = [f"tc qdisc del dev {dev} root"]
    limited = bool(kbps) and kbps < 200000
    shaping = bool(delay or jitter or loss)

    if limited:
        cmds.append(f"tc qdisc add dev {dev} root handle 1: htb default 10")
        cmds.append(
            f"tc class add dev {dev} parent 1: classid 1:10 htb "
            f"rate {kbps}kbit ceil {kbps}kbit burst 96k cburst 96k"
        )

    if shaping:
        parts = ["netem"]
        if delay or jitter:
            parts += [f"delay {delay}ms", f"{jitter}ms"]
        if loss:
            parts.append(f"loss {loss:g}%")
        netem = " ".join(parts)
        if limited:
            cmds.append(f"tc qdisc add dev {dev} parent 1:10 handle 20: {netem}")
        else:
            cmds.append(f"tc qdisc add dev {dev} root handle 20: {netem}")
    return cmds


# 保留局域网 / 回环 / 链路本地，其余全部丢弃
LAN_ALLOW = [
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "224.0.0.0/4",
]
LAN_ALLOW6 = ["::1/128", "fe80::/10", "fc00::/7", "ff00::/8"]


def block_plan():
    cmds = [
        "iptables -N NETCTL_BLOCK",
        "iptables -F NETCTL_BLOCK",
    ]
    cmds += [f"iptables -A NETCTL_BLOCK -d {net} -j RETURN" for net in LAN_ALLOW]
    cmds += [
        "iptables -A NETCTL_BLOCK -j DROP",
        "iptables -C OUTPUT -j NETCTL_BLOCK || iptables -I OUTPUT 1 -j NETCTL_BLOCK",
        "ip6tables -N NETCTL_BLOCK",
        "ip6tables -F NETCTL_BLOCK",
    ]
    cmds += [f"ip6tables -A NETCTL_BLOCK -d {net} -j RETURN" for net in LAN_ALLOW6]
    cmds += [
        "ip6tables -A NETCTL_BLOCK -j DROP",
        "ip6tables -C OUTPUT -j NETCTL_BLOCK || ip6tables -I OUTPUT 1 -j NETCTL_BLOCK",
    ]
    return cmds


def unblock_plan():
    return [
        "iptables -D OUTPUT -j NETCTL_BLOCK",
        "iptables -F NETCTL_BLOCK",
        "iptables -X NETCTL_BLOCK",
        "ip6tables -D OUTPUT -j NETCTL_BLOCK",
        "ip6tables -F NETCTL_BLOCK",
        "ip6tables -X NETCTL_BLOCK",
    ]


SOFT_ERRORS = (
    "no chain",
    "does not exist",
    "already exists",
    "bad rule",
    "no such file",
    "no such device",
    "cannot find device",
    "not exist",
)


def soften(rc, out):
    """链 / 规则本来就不存在这类报错视为成功，避免界面一片红。"""
    if rc == 0:
        return 0
    text = (out or "").lower()
    return 0 if any(hint in text for hint in SOFT_ERRORS) else rc


# ---------------------------------------------------------------- 无 root 降级代理


class _ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ThrottleProxy:
    """本地限速 / 黑洞 HTTP 代理；通过 adb reverse + 全局 http_proxy 作用到设备。"""

    def __init__(self, port=8899):
        self.port = port
        self.cfg = {"delay": 0, "jitter": 0, "loss": 0, "kbps": 0, "blackhole": False}
        self.server = None
        self.thread = None

    @property
    def running(self):
        return self.server is not None

    def configure(self, **kw):
        for k, v in kw.items():
            if v is not None and k in self.cfg:
                self.cfg[k] = v

    def start(self):
        if self.server:
            return
        candidates = [self.port] + [self.port + i for i in range(1, 10)] + [0]
        last = None
        for port in candidates:
            try:
                srv = _ProxyServer(("127.0.0.1", port), _ProxyHandler)
            except OSError as exc:
                last = exc
                continue
            self.port = srv.server_address[1]
            srv.cfg = self.cfg
            self.server = srv
            self.thread = threading.Thread(target=srv.serve_forever, daemon=True)
            self.thread.start()
            return
        raise AdbError(
            "本地代理端口不可用（%s），请用 --proxy-port 指定其它端口后重启"
            % (last.strerror if last else "未知错误")
        )

    def stop(self):
        srv, self.server = self.server, None
        if srv:
            srv.shutdown()
            srv.server_close()


PROXY = ThrottleProxy()


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        cfg = self.server.cfg
        sock = self.request
        sock.settimeout(30)
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                data += chunk
                if len(data) > 262144:
                    return
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) < 3:
                return
            method, target = parts[0], parts[1]
            headers = []
            for line in lines[1:]:
                key, _, val = line.partition(":")
                headers.append((key, val.strip()))

            if cfg["blackhole"]:
                if method.upper() == "CONNECT":
                    return  # 直接断链，模拟"外网不可达"
                sock.sendall(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return

            if cfg["loss"] and random.random() * 100 < cfg["loss"]:
                return  # 模拟丢包：连接被重置

            delay = (cfg["delay"] + random.uniform(0, cfg["jitter"])) / 1000.0
            if delay > 0:
                time.sleep(delay)

            if method.upper() == "CONNECT":
                host, _, port = target.partition(":")
                upstream = socket.create_connection((host, int(port or 443)), timeout=20)
                sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
                self._tunnel(sock, upstream, cfg)
                upstream.close()
            else:
                u = urllib.parse.urlsplit(target)
                if u.scheme != "http" or not u.hostname:
                    sock.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return
                path = u.path or "/"
                if u.query:
                    path += "?" + u.query
                upstream = socket.create_connection((u.hostname, u.port or 80), timeout=20)
                keep = [
                    (k, v)
                    for k, v in headers
                    if k.lower() not in ("proxy-connection", "connection")
                ]
                if not any(k.lower() == "host" for k, _ in keep):
                    keep.append(("Host", u.netloc))
                keep.append(("Connection", "close"))
                req = f"{method} {path} HTTP/1.1\r\n" + "".join(
                    f"{k}: {v}\r\n" for k, v in keep
                ) + "\r\n"
                upstream.sendall(req.encode("latin-1") + rest)
                self._tunnel(sock, upstream, cfg)
                upstream.close()
        except Exception:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _tunnel(a, b, cfg):
        rate = cfg["kbps"] * 1024 / 8 if 0 < cfg["kbps"] < 200000 else 0

        def pump(src, dst):
            try:
                while True:
                    chunk = src.recv(16384)
                    if not chunk:
                        break
                    dst.sendall(chunk)
                    if rate:
                        time.sleep(len(chunk) / rate)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(b, a), daemon=True)
        t.start()
        pump(a, b)
        t.join(timeout=120)


# ---------------------------------------------------------------- 设备操作编排


def list_devices(adb=None):
    adb = adb or ADB
    rc, out = adb.run(["devices", "-l"], timeout=15)
    devices = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        extra = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                extra[k] = v
        devices.append(
            {
                "serial": serial,
                "state": state,
                "model": extra.get("model", "").replace("_", " "),
            }
        )
    return devices


def require_device(serial):
    devices = list_devices()
    online = [d for d in devices if d["state"] == "device"]
    if not online:
        hint = ""
        others = [d for d in devices if d["state"] != "device"]
        if others:
            hint = "（" + "；".join(f"{d['serial']} 状态 {d['state']}" for d in others) + "）"
        raise AdbError(
            "没有在线设备。请用 USB 连接手机并打开「USB 调试」后点刷新" + hint
        )
    if not serial:
        serial = online[0]["serial"]
    if serial not in [d["serial"] for d in online]:
        raise AdbError(f"设备 {serial} 当前不在线")
    return Device(ADB, serial)


def read_radio(dev):
    def flag(cmd):
        rc, out = dev.raw(cmd, timeout=15)
        val = out.strip().splitlines()[0].strip() if out.strip() else ""
        if val == "1":
            return True
        if val == "0":
            return False
        return None

    return {
        "wifi": flag("settings get global wifi_on"),
        "data": flag("settings get global mobile_data"),
        "airplane": flag("settings get global airplane_mode_on"),
    }


def read_block(dev, mode):
    result = {"root_blocked": False, "proxy": "", "proxy_blocked": False}
    if mode in ("shell", "su"):
        rc, out = dev.rsh("iptables -S OUTPUT", timeout=15)
        result["root_blocked"] = rc == 0 and "NETCTL_BLOCK" in out
    rc, out = dev.raw("settings get global http_proxy", timeout=15)
    proxy = out.strip().splitlines()[0].strip() if out.strip() else ""
    result["proxy"] = "" if proxy in ("null", ":0") else proxy
    result["proxy_blocked"] = bool(result["proxy"]) and PROXY.running and PROXY.cfg["blackhole"]
    return result


def status_payload(serial=None):
    try:
        devices = list_devices()
    except AdbError as exc:
        return {"ok": False, "error": str(exc), "devices": [], "log": list(LOG)[-40:]}

    online = [d for d in devices if d["state"] == "device"]
    sel = serial or (online[0]["serial"] if online else None)
    payload = {
        "ok": True,
        "adb": ADB.exe,
        "devices": devices,
        "selected": sel,
        "log": list(LOG)[-40:],
        "proxy_running": PROXY.running,
        "proxy_port": PROXY.port,
        "error": "",
    }
    if not sel:
        payload["error"] = "没有在线设备，请连接手机后刷新"
        return payload

    dev = Device(ADB, sel)
    try:
        info = cached((sel, "info"), 60, dev.info)
        mode = cached((sel, "root"), 60, dev.root_mode)
        ifaces = dev.ifaces()
        tc_rows = []
        if mode in ("shell", "su"):
            tc_rows = dev.tc_show()
        payload.update(
            {
                "info": info,
                "root_mode": mode,
                "rooted": mode in ("shell", "su"),
                "ifaces": ifaces,
                "tc": tc_rows,
                "radio": read_radio(dev),
                "block": read_block(dev, mode),
            }
        )
    except AdbError as exc:
        payload["error"] = str(exc)
    with APPLIED_LOCK:
        payload["applied"] = APPLIED.get(sel)
    return payload


def apply_strength(serial, delay, jitter, loss, kbps):
    dev = require_device(serial)
    mode = dev.root_mode(refresh=True)
    logs = []
    if mode in ("shell", "su"):
        ifaces = dev.ifaces()
        if not ifaces:
            raise AdbError("未找到承载默认路由的网络接口，请确认设备已联网")
        for iface in ifaces:
            for cmd in tc_plan(iface, delay, jitter, loss, kbps):
                rc, out = dev.rsh(cmd)
                # 首次删除不存在的 qdisc 属正常现象，不当作失败
                if cmd.startswith("tc qdisc del"):
                    logs.append(log_event(serial, cmd, 0, out))
                else:
                    logs.append(log_event(serial, cmd, rc, out))
        for row in dev.tc_show():
            logs.append(log_event(serial, f"tc qdisc show dev {row['dev']}", 0, row["text"]))
        real_mode = "root"
    else:
        PROXY.configure(delay=delay, jitter=jitter, loss=loss, kbps=kbps)
        try:
            logs += device_proxy(dev, serial, True)
        except AdbError:
            if not PROXY.cfg["blackhole"]:
                PROXY.stop()
            raise
        real_mode = "proxy"

    with APPLIED_LOCK:
        APPLIED[serial] = {
            "mode": real_mode,
            "delay": delay,
            "jitter": jitter,
            "loss": loss,
            "kbps": kbps,
        }
    return {"ok": True, "mode": real_mode, "log": logs}


def device_proxy(dev, serial, turn_on):
    """无 root 时把本地代理挂到 / 摘离设备（adb reverse + 全局 http_proxy）。"""
    logs = []
    if turn_on:
        PROXY.start()
        target = f"127.0.0.1:{PROXY.port}"
        rc, out = ADB.run(
            ["-s", serial, "reverse", f"tcp:{PROXY.port}", f"tcp:{PROXY.port}"], timeout=15
        )
        logs.append(log_event(serial, f"adb reverse tcp:{PROXY.port}", rc, out))
        if rc != 0:
            raise AdbError("adb reverse 失败，无法把限速代理映射到设备：" + out.strip())
        rc, out = dev.raw(f"settings put global http_proxy {target}", timeout=15)
        logs.append(log_event(serial, f"settings put global http_proxy {target}", rc, out))
    else:
        rc, out = dev.raw("settings put global http_proxy :0", timeout=15)
        logs.append(log_event(serial, "settings put global http_proxy :0", rc, out))
        rc, out = ADB.run(["-s", serial, "reverse", "--remove", f"tcp:{PROXY.port}"], timeout=15)
        logs.append(log_event(serial, f"adb reverse --remove tcp:{PROXY.port}", rc, out))
        PROXY.stop()
    return logs


def proxy_required(serial):
    """只要还有整形套餐或黑洞阻断，就需要保留代理。"""
    with APPLIED_LOCK:
        shaped = bool(APPLIED.get(serial))
    return shaped or bool(PROXY.cfg["blackhole"])


def reset_strength(serial):
    dev = require_device(serial)
    mode = dev.root_mode()
    logs = []
    if mode in ("shell", "su"):
        for iface in dev.ifaces():
            cmd = f"tc qdisc del dev {iface} root"
            rc, out = dev.rsh(cmd)
            logs.append(log_event(serial, cmd, 0, out))
    else:
        with APPLIED_LOCK:
            APPLIED.pop(serial, None)
        PROXY.configure(delay=0, jitter=0, loss=0, kbps=0)
        if PROXY.cfg["blackhole"]:
            logs += device_proxy(dev, serial, True)  # 仍处于阻断状态，代理继续挂着
        else:
            logs += device_proxy(dev, serial, False)
    with APPLIED_LOCK:
        APPLIED.pop(serial, None)
    return {"ok": True, "log": logs}


def set_external(serial, blocked):
    dev = require_device(serial)
    mode = dev.root_mode(refresh=True)
    logs = []
    if mode in ("shell", "su"):
        for cmd in block_plan() if blocked else unblock_plan():
            rc, out = dev.rsh(cmd)
            logs.append(log_event(serial, cmd, soften(rc, out), out))
        real_mode = "root"
    else:
        PROXY.configure(blackhole=blocked)
        logs += device_proxy(dev, serial, proxy_required(serial))
        real_mode = "proxy"
    return {"ok": True, "mode": real_mode, "log": logs, "note": (
        "" if real_mode == "root"
        else "无 root：仅对走系统代理的 HTTP/HTTPS 流量生效，绕过代理的 App 仍需 root 才能阻断"
    )}


def set_radio(serial, wifi=None, data=None, airplane=None):
    dev = require_device(serial)
    logs = []
    if airplane is not None:
        flag = 1 if airplane else 0
        cmds = [
            f"settings put global airplane_mode_on {flag}",
            "am broadcast -a android.intent.action.AIRPLANE_MODE --ez state "
            + ("true" if airplane else "false"),
        ]
        for cmd in cmds:
            rc, out = dev.raw(cmd, timeout=20)
            logs.append(log_event(serial, cmd, rc, out))
    if wifi is not None:
        cmd = f"svc wifi {'enable' if wifi else 'disable'}"
        rc, out = dev.raw(cmd, timeout=20)
        logs.append(log_event(serial, cmd, rc, out))
    if data is not None:
        cmd = f"svc data {'enable' if data else 'disable'}"
        rc, out = dev.raw(cmd, timeout=20)
        logs.append(log_event(serial, cmd, rc, out))
    return {"ok": True, "log": logs}


def probe(serial):
    dev = require_device(serial)
    gw = dev.gateway()
    targets = [("gateway", gw), ("public", "223.5.5.5")]
    results = []
    for name, host in targets:
        if not host:
            results.append({"name": name, "host": "", "ok": False, "rtt": None, "text": "无目标"})
            continue
        rc, out = dev.raw(f"ping -c 3 -W 2 -i 0.3 {host}", timeout=25)
        loss = None
        m = re.search(r"(\d+(?:\.\d+)?)% packet loss", out)
        if m:
            loss = float(m.group(1))
        ok = "bytes from" in out or (loss is not None and loss < 100)
        rtt = None
        m = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)", out)
        if m:
            rtt = float(m.group(2))
        results.append(
            {
                "name": name,
                "host": host,
                "ok": bool(ok),
                "rtt": rtt,
                "loss": loss,
                "text": out.strip()[-300:],
            }
        )
    return {"ok": True, "results": results, "log": [log_event(serial, "ping 探测", 0, "")]}


def reset_all(serial):
    dev = require_device(serial)
    logs = []
    mode = dev.root_mode(refresh=True)
    if mode in ("shell", "su"):
        for iface in dev.ifaces():
            cmd = f"tc qdisc del dev {iface} root"
            rc, out = dev.rsh(cmd)
            logs.append(log_event(serial, cmd, 0, out))
        for cmd in unblock_plan():
            rc, out = dev.rsh(cmd)
            logs.append(log_event(serial, cmd, 0, out))
    rc, out = dev.raw("settings put global http_proxy :0", timeout=15)
    logs.append(log_event(serial, "settings put global http_proxy :0", rc, out))
    rc, out = ADB.run(["-s", serial, "reverse", "--remove", f"tcp:{PROXY.port}"], timeout=15)
    logs.append(log_event(serial, f"adb reverse --remove tcp:{PROXY.port}", rc, out))
    PROXY.configure(delay=0, jitter=0, loss=0, kbps=0, blackhole=False)
    PROXY.stop()
    with APPLIED_LOCK:
        APPLIED.pop(serial, None)
    return {"ok": True, "log": logs}


# ---------------------------------------------------------------- HTTP 服务


def read_json(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    if not length:
        return {}
    try:
        return json.loads(handler.rfile.read(length).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}


class Api(BaseHTTPRequestHandler):
    server_version = "AndroidNetCtl/1.0"

    def log_message(self, fmt, *args):  # 静默 HTTP 访问日志
        pass

    def _send(self, payload, code=200, ctype="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(
            payload, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            index = WEB_DIR / "index.html"
            if not index.exists():
                return self._send({"ok": False, "error": "缺少 web/index.html"}, 500)
            return self._send(index.read_bytes(), 200, "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(status_payload())
        if path == "/api/log":
            return self._send({"ok": True, "log": list(LOG)[-100:]})
        self._send({"ok": False, "error": "未知接口"}, 404)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = read_json(self)
        try:
            if path == "/api/strength":
                res = apply_strength(
                    body.get("serial"),
                    int(body.get("delay") or 0),
                    int(body.get("jitter") or 0),
                    float(body.get("loss") or 0),
                    int(body.get("kbps") or 0),
                )
            elif path == "/api/strength/reset":
                res = reset_strength(body.get("serial"))
            elif path == "/api/external":
                res = set_external(body.get("serial"), bool(body.get("blocked")))
            elif path == "/api/radio":
                res = set_radio(
                    body.get("serial"),
                    body.get("wifi"),
                    body.get("data"),
                    body.get("airplane"),
                )
            elif path == "/api/probe":
                res = probe(body.get("serial"))
            elif path == "/api/reset-all":
                res = reset_all(body.get("serial"))
            else:
                return self._send({"ok": False, "error": "未知接口"}, 404)
        except AdbError as exc:
            log_event(body.get("serial") or "-", "错误", 1, str(exc))
            return self._send({"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 兜底，避免界面白屏
            log_event(body.get("serial") or "-", "异常", 1, repr(exc))
            return self._send({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        res["status"] = status_payload(body.get("serial"))
        self._send(res)


# ---------------------------------------------------------------- 入口


def main():
    global PROXY
    ap = argparse.ArgumentParser(description="ADB 网络试验台")
    ap.add_argument("--host", default="127.0.0.1", help="Web 监听地址，默认仅本机")
    ap.add_argument("--port", type=int, default=8770, help="Web 端口，默认 8770")
    ap.add_argument("--proxy-port", type=int, default=8899, help="无 root 时的限速代理端口")
    ap.add_argument("--adb", default=None, help="adb 可执行文件路径")
    ap.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    args = ap.parse_args()

    if args.adb:
        ADB.exe = args.adb
    PROXY = ThrottleProxy(args.proxy_port)

    url = f"http://{args.host}:{args.port}"
    print("ADB 网络试验台已启动：", url)
    try:
        print("adb：", ADB.version() or ADB.exe)
        for d in list_devices():
            print(f"  设备 {d['serial']}  状态={d['state']}  {d['model']}")
    except AdbError as exc:
        print("  ! " + str(exc))

    srv = ThreadingHTTPServer((args.host, args.port), Api)
    srv.daemon_threads = True
    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出，清理代理…")
    finally:
        PROXY.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
