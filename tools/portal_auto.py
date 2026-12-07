#!/usr/bin/env python3
"""常驻监听链路，目标网段出现地址的瞬间拉起隧道。

适用于自己手动切换网络的情形：脚本不碰无线开关，只监视接口地址变化，
地址落入指定网段后立刻建立 SSH 动态转发并验证。

用法:
  python3 portal_auto.py --vps 1.2.3.4 --user root --only-cidr 10.143.0.0/16
  python3 portal_auto.py --vps 1.2.3.4 --user root --only-cidr 10.143.0.0/16 --daemon
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import socket
import struct
import subprocess
import sys
import time


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.path.join(BASE_DIR, "sangfor_reports")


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


def allowed(ip: str, nets: list) -> bool:
    if not nets:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in nets)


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


def trigger(args, ip: str):
    print(f"[{stamp()}] ======== 进入目标网段 {ip} ========")
    if args.beep:
        subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if args.on_hit:
        print(f"  执行: {args.on_hit}")
        subprocess.Popen(args.on_hit, shell=True)
    if args.probe:
        host, _, port_text = args.probe.rpartition(":")
        try:
            sock = socket.create_connection((host, int(port_text)), timeout=1.5)
            sock.close()
            print(f"  窗口探测 {args.probe}: 通")
        except Exception:
            print(f"  窗口探测 {args.probe}: 不通")

    if args.no_tunnel:
        return None

    if not args.vps:
        return None

    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", args.vps):
        print(f"  服务器地址 {args.vps} 不是 IPv4，先替换成真实地址")
        return None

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
    print(f"  拉起隧道: ssh -N -D {args.socks} {args.user}@{args.vps}")
    proc = subprocess.Popen(cmd)
    time.sleep(2.5)
    if proc.poll() is not None:
        print("  隧道进程已退出，检查服务器地址与密钥")
        return None
    if socks_check(args.socks, "1.1.1.1:443"):
        print(f"  隧道可用: socks5://127.0.0.1:{args.socks}")
    else:
        print("  SOCKS 验证失败，连接可能未保住")
    return proc


def daemonize(log_path: str, pid_path: str) -> None:
    pid = os.fork()
    if pid > 0:
        print(f"后台运行，PID {pid}")
        print(f"日志 {log_path}")
        print(f"停止: kill $(cat {pid_path})")
        os._exit(0)
    os.setsid()
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, sys.stdout.fileno())
    os.dup2(fd, sys.stderr.fileno())
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, sys.stdin.fileno())
    with open(pid_path, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="监听链路并在目标网段出现时拉起隧道")
    parser.add_argument("--vps", default="", help="服务器 IPv4，需要自动建隧道时填写")
    parser.add_argument("--user", default="root")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--socks", type=int, default=1080)
    parser.add_argument("--iface", default="", help="无线接口，默认自动识别")
    parser.add_argument("--only-cidr", default="", help="仅在这些网段触发，逗号分隔")
    parser.add_argument("--interval", type=float, default=0.3, help="地址轮询间隔")
    parser.add_argument("--daemon", action="store_true", help="转到后台运行")
    parser.add_argument("--log", default=os.path.join(REPORT_DIR, "portal.log"))
    parser.add_argument("--pid", default=os.path.join(REPORT_DIR, "portal.pid"))
    parser.add_argument("--probe", default="", help="触发时额外探测的 host:port")
    parser.add_argument("--no-tunnel", action="store_true", help="只报告触发，不建隧道")
    parser.add_argument("--on-hit", default="", help="进入目标网段时执行的命令")
    parser.add_argument("--beep", action="store_true", help="触发时播放提示音")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass

    nets = []
    for part in args.only_cidr.split(","):
        part = part.strip()
        if part:
            nets.append(ipaddress.ip_network(part, strict=False))

    if not args.vps and not args.no_tunnel and not args.on_hit:
        print("需要 --vps 自动建隧道，或用 --no-tunnel 只监听，或用 --on-hit 自定义动作")
        return 2

    if args.daemon:
        daemonize(args.log, args.pid)

    iface = args.iface or wifi_iface()
    scope = ", ".join(str(n) for n in nets) or "任意地址"
    print(f"[{stamp()}] 监听 {iface}，触发条件 {scope}")
    print(f"[{stamp()}] 当前 {current_ssid(iface) or '(未关联)'} {iface_ip(iface) or '(无地址)'}")

    last_ip = ""
    tunnel = None
    try:
        while True:
            ip = iface_ip(iface)
            if ip != last_ip:
                if ip:
                    ssid = current_ssid(iface)
                    print(f"[{stamp()}] 地址 {ip}  网络 {ssid or '(未知)'}")
                else:
                    print(f"[{stamp()}] 地址消失")
            if ip and ip != last_ip and allowed(ip, nets):
                if tunnel and tunnel.poll() is None:
                    print(f"  隧道仍在运行，跳过")
                else:
                    tunnel = trigger(args, ip)
            last_ip = ip
            if tunnel and tunnel.poll() is not None:
                print(f"[{stamp()}] 隧道已退出")
                tunnel = None
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\n[{stamp()}] 收到中断")
        if tunnel and tunnel.poll() is None:
            tunnel.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
