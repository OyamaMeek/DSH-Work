#!/usr/bin/env python3
"""一条命令完成重连与窗口抢占。

先生成脚本再启动流程：关闭无线、重新打开、等 IP 出现、立刻拉起 SSH 动态转发、
再通过 SOCKS 验证隧道是否真的可用。

必须在本地终端执行，不能在 SSH 会话里执行，因为关闭无线会断开当前连接。

用法:
  python3 portal_auto.py --vps 1.2.3.4 --user root
  python3 portal_auto.py --vps 1.2.3.4 --user root --cycle
"""
from __future__ import annotations

import argparse
import re
import socket
import struct
import subprocess
import sys
import time


def stamp() -> str:
    return time.strftime("%H:%M:%S")


def wifi_iface() -> str:
    out = subprocess.run(["networksetup", "-listallhardwareports"],
                         capture_output=True, text=True).stdout
    for block in out.split("Hardware Port: "):
        head = block.split("\n")[0].strip().lower()
        if head in ("wi-fi", "airport"):
            m = re.search(r"Device:\s*(\S+)", block)
            if m:
                return m.group(1)
    return "en0"


def iface_ip(iface: str) -> str:
    r = subprocess.run(["ifconfig", iface], capture_output=True, text=True)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", r.stdout)
    return m.group(1) if m else ""


def current_ssid(iface: str) -> str:
    r = subprocess.run(["networksetup", "-getairportnetwork", iface],
                       capture_output=True, text=True)
    m = re.search(r"Current Wi-Fi Network:\s*(.+)", r.stdout)
    return m.group(1).strip() if m else ""


def cycle_wifi(iface: str) -> None:
    for state in ("off", "on"):
        subprocess.run(["networksetup", "-setairportpower", iface, state],
                       capture_output=True, text=True)
        if state == "off":
            time.sleep(2)


def wait_ip(iface: str, limit: float) -> str:
    start = time.time()
    while time.time() - start < limit:
        ip = iface_ip(iface)
        if ip:
            return ip
        time.sleep(0.15)
    return ""


def socks_check(port: int, target: str, timeout: float = 8.0) -> bool:
    host, _, port_text = target.rpartition(":")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except Exception:
        return False
    try:
        sock.sendall(b"\x05\x01\x00")
        if sock.recv(2) != b"\x05\x00":
            return False
        name = host.encode()
        req = b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack(">H", int(port_text))
        sock.sendall(req)
        reply = sock.recv(10)
        return len(reply) >= 2 and reply[1] == 0
    except Exception:
        return False
    finally:
        sock.close()


def start_tunnel(args) -> subprocess.Popen:
    cmd = [
        "ssh", "-N", "-D", str(args.socks),
        "-p", str(args.ssh_port),
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=6",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=4",
        f"{args.user}@{args.vps}",
    ]
    print(f"  拉起隧道: {' '.join(cmd)}")
    return subprocess.Popen(cmd)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="重连并抢占 Portal 认证前的放行窗口")
    parser.add_argument("--vps", required=True, help="服务器 IP，直连避免 DNS 等待")
    parser.add_argument("--user", default="root")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--socks", type=int, default=1080)
    parser.add_argument("--iface", default="", help="无线接口，默认自动识别")
    parser.add_argument("--cycle", action="store_true", help="脚本自己关闭再打开无线")
    parser.add_argument("--wait", type=float, default=30.0, help="等待无线回来的上限秒数")
    parser.add_argument("--probe", default="", help="额外测量窗口的 host:port")
    parser.add_argument("--no-tunnel", action="store_true", help="只测量窗口，不起隧道")
    args = parser.parse_args(argv)

    iface = args.iface or wifi_iface()
    print(f"[{stamp()}] 无线接口 {iface}，当前网络 {current_ssid(iface) or '(未关联)'}")

    if args.cycle:
        print(f"[{stamp()}] 关闭无线，2 秒后重新打开")
        cycle_wifi(iface)
        print(f"[{stamp()}] 等待关联与获取地址")

    start = time.time()
    ip = wait_ip(iface, args.wait)
    if not ip:
        print("  等待超时，未拿到地址")
        return 1
    cost = time.time() - start
    print(f"[{stamp()}] 地址就绪 {ip}，耗时 {cost:.2f}s")

    if args.probe:
        host, _, port_text = args.probe.rpartition(":")
        ok = False
        try:
            sock = socket.create_connection((host, int(port_text)), timeout=1.5)
            ok = True
            sock.close()
        except Exception:
            ok = False
        print(f"  窗口探测 {args.probe}: {'通' if ok else '不通'}")

    if args.no_tunnel:
        return 0

    tunnel = start_tunnel(args)
    time.sleep(2.5)

    if tunnel.poll() is not None:
        print("  隧道进程已退出，检查服务器地址与密钥")
        return 1

    if socks_check(args.socks, f"1.1.1.1:443"):
        print(f"  隧道可用: socks5://127.0.0.1:{args.socks}")
        print(f"  测试: curl --socks5-hostname 127.0.0.1:{args.socks} https://ipinfo.io/ip")
        print("  保持心跳中，按 Ctrl+C 结束")
        try:
            while tunnel.poll() is None:
                time.sleep(1)
        except KeyboardInterrupt:
            tunnel.terminate()
        print(f"\n[{stamp()}] 已结束")
        return 0

    print("  SOCKS 验证失败，认证可能已生效，连接未保住")
    tunnel.terminate()
    return 1


if __name__ == "__main__":
    sys.exit(main())
