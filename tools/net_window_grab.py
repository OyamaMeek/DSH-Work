#!/usr/bin/env python3
"""抢占 Portal 认证生效前的短暂放行窗口。

WiFi 关联完成到 AC 建立用户表项之间有几秒流量直通，期间到公网的连接可以建立。
已建立的 TCP 会话通常继续留在 AC 的会话表里，认证生效后仍可收发。

用法:
  python3 net_window_grab.py --probe 1.1.1.1:443
  python3 net_window_grab.py --probe VPS:22 --on-window "ssh -o ServerAliveInterval=5 -o ServerAliveCountMax=6 -D 1080 -N user@VPS"
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import socket
import subprocess
import sys
import time


def stamp() -> str:
    return time.strftime("%H:%M:%S")


def default_iface() -> str:
    r = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True)
    m = re.search(r"interface:\s*(\S+)", r.stdout)
    return m.group(1) if m else ""


def iface_ip(iface: str) -> str:
    if not iface:
        return ""
    r = subprocess.run(["ifconfig", iface], capture_output=True, text=True)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", r.stdout)
    return m.group(1) if m else ""


def primary_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("223.5.5.5", 53))
        return sock.getsockname()[0]
    except Exception:
        return ""
    finally:
        sock.close()


def tcp_open(host: str, port: int, timeout: float) -> bool:
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        sock.close()


def burst(host: str, ports: list, count: int, timeout: float) -> dict:
    hit = {}

    def one(port):
        return port, tcp_open(host, port, timeout)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(8, count * len(ports))) as pool:
        jobs = [pool.submit(one, port) for port in ports for _ in range(count)]
        for future in concurrent.futures.as_completed(jobs):
            port, okay = future.result()
            if okay:
                hit[port] = hit.get(port, 0) + 1
    return hit


def measure(host: str, port: int, limit: float, step: float = 0.4) -> dict:
    start = time.time()
    last_ok = start if tcp_open(host, port, 1.0) else 0.0
    first_ok = last_ok
    samples = 1 if last_ok else 0
    while time.time() - start < limit:
        time.sleep(step)
        if tcp_open(host, port, 0.6):
            last_ok = time.time()
            samples += 1
            if not first_ok:
                first_ok = last_ok
        elif last_ok and time.time() - last_ok > 1.2:
            break
    return {
        "open": bool(last_ok),
        "elapsed": round(time.time() - start, 2),
        "open_for": round(last_ok - first_ok, 2) if last_ok and first_ok else 0.0,
        "samples": samples,
    }


def on_edge(iface: str, ip: str, args) -> dict:
    started = time.time()
    print(f"[{stamp()}] 链路就绪 {iface} {ip}")
    record = {"time": stamp(), "iface": iface, "ip": ip}

    if args.probe:
        host, _, port_text = args.probe.rpartition(":")
        port = int(port_text)
        record["measure"] = measure(host, port, args.window)
        print(f"  窗口测量: 连通 {record['measure']['open_for']}s / 观测 {record['measure']['elapsed']}s")

    if args.target:
        host, _, port_text = args.target.rpartition(":")
        ports = [int(p) for p in port_text.split(",") if p.strip()]
        hit = burst(host, ports, args.count, 1.0)
        record["burst"] = hit
        print(f"  并发抢占: {', '.join(f'{p}:{n}条' for p, n in sorted(hit.items())) or '无成功连接'}")

    if args.on_window:
        print(f"  执行: {args.on_window}")
        proc = subprocess.Popen(args.on_window, shell=True)
        record["pid"] = proc.pid

    record["cost"] = round(time.time() - started, 2)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="抢占 Portal 认证前的放行窗口")
    parser.add_argument("--probe", help="测量窗口的目标，格式 host:port")
    parser.add_argument("--target", help="并发建立连接的 host:port1,port2")
    parser.add_argument("--count", type=int, default=6, help="每个端口并发连接数")
    parser.add_argument("--window", type=float, default=12.0, help="窗口观测上限秒数")
    parser.add_argument("--interval", type=float, default=0.3, help="链路轮询间隔")
    parser.add_argument("--on-window", default="", help="窗口触发时立即执行的命令")
    parser.add_argument("--once", action="store_true", help="只检测一次，不进入循环")
    parser.add_argument("--log", default="", help="窗口记录写入的文件")
    args = parser.parse_args(argv)

    if not args.probe and not args.target and not args.on_window:
        parser.print_help()
        return 2

    records = []
    if args.once:
        iface = default_iface()
        ip = iface_ip(iface) or primary_ip()
        if not ip:
            print(f"链路未就绪")
            return 1
        records.append(on_edge(iface, ip, args))
    else:
        print(f"[{stamp()}] 监视链路，等待 WiFi 关联或重连后触发")
        previous = None
        try:
            while True:
                iface = default_iface()
                ip = iface_ip(iface) or primary_ip()
                state = (iface, ip)
                if state != previous:
                    if ip:
                        records.append(on_edge(iface, ip, args))
                    else:
                        print(f"[{stamp()}] 链路断开")
                previous = state
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print(f"\n[{stamp()}] 结束，共触发 {len(records)} 次")

    if args.log and records:
        with open(args.log, "w", encoding="utf-8") as fh:
            json.dump(records, fh, ensure_ascii=False, indent=2)
        print(f"记录写入 {args.log}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
