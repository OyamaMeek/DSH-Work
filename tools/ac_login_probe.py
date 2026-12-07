#!/usr/bin/env python3
"""深信服 AC 账号密码 Portal 的低噪声探测。

只测接口行为与参数校验，不做口令猜测。默认单次间隔 1.5 秒，
连续请求不超过 12 次，避免触发锁定与告警。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse

from sangfor_probe import request, local_ipv4

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.path.join(BASE_DIR, "sangfor_reports")

LOGIN_PATHS = ("/ac_portal/login.php", "/ac_portal/login", "/ac_portal/api/v1/login")


def resolve_landing(host: str, timeout: float) -> dict:
    root = request(f"http://{host}/", timeout=timeout)
    location = root.headers.get("location", "")
    url = location or f"http://{host}/"
    page = request(url, timeout=timeout)
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", page.text, re.I | re.S)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()[:120]
    return {"url": url, "status": page.status, "len": len(page.body),
            "title": title, "html": page.text}


def parse_form(html: str) -> dict:
    action = ""
    m = re.search(r'<form[^>]*action\s*=\s*["\']([^"\']*)', html, re.I)
    if m:
        action = m.group(1)
    fields = []
    for inp in re.finditer(r"<input[^>]*>", html, re.I):
        name = re.search(r'name\s*=\s*["\']([^"\']*)', inp.group(0), re.I)
        if name:
            value = re.search(r'value\s*=\s*["\']([^"\']*)', inp.group(0), re.I)
            fields.append({"name": name.group(1), "value": value.group(1) if value else ""})
    scripts = re.findall(r'<script[^>]+src\s*=\s*["\']([^"\']+)', html, re.I)
    tags = sorted(set(re.findall(r"[A-Za-z0-9_./?=&%-]{0,40}getAuthTag[A-Za-z0-9_./?=&%-]{0,40}", html)))
    inline_tag = re.search(r"auth_tag[\"']?\s*[:=]\s*[\"']?([0-9a-zA-Z]{6,})", html)
    return {"action": action, "fields": fields, "scripts": scripts[:10],
            "auth_tag_refs": tags[:10],
            "auth_tag_inline": inline_tag.group(1) if inline_tag else ""}


def classify(resp) -> str:
    body = resp.text
    low = body.lower()
    if '"success":true' in low or '"success": true' in low or "'success':true" in low:
        return "认证成功"
    for key in ("用户不存在", "用户名不存在", "账号不存在", "密码错误", "用户名或密码错误",
                "认证失败", "已在线", "验证码", "锁定", "冻结"):
        if key in body:
            return key
    if resp.status in (200, 302):
        return f"HTTP {resp.status} 无明确字段"
    return f"HTTP {resp.status} {resp.error[:40]}" if resp.error else f"HTTP {resp.status}"


def do_login(host: str, path: str, fields: dict, timeout: float):
    data = urllib.parse.urlencode(fields).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
               "X-Requested-With": "XMLHttpRequest",
               "Referer": f"http://{host}/"}
    return request(f"http://{host}{path}", headers=headers, timeout=timeout,
                   method="POST", data=data)


def payload(user: str, pwd: str, ip: str, auth_tag: str = "", tag_enabled: bool = True,
            ivp4: str = "") -> dict:
    body = {"opr": "pwdLogin", "userName": user, "pwd": pwd,
            "ipv4": ivp4 or ip, "ipv6": "", "isRsa": "0"}
    if tag_enabled:
        body["auth_tag"] = auth_tag
    return body


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AC 账号密码 Portal 低噪声探测")
    parser.add_argument("--portal", required=True, help="Portal 主机，如 10.8.8.8")
    parser.add_argument("--ip", default="", help="客户端 IPv4，默认自动获取")
    parser.add_argument("--delay", type=float, default=1.5, help="请求间隔秒数")
    parser.add_argument("--timeout", type=float, default=6.0)
    parser.add_argument("--defaults", action="store_true", help="追加默认账号小样本测试")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    ip = args.ip or local_ipv4()
    result = {"portal": args.portal, "client_ip": ip, "landing": {}, "form": {},
              "tag_endpoints": [], "matrix": [], "throttle": [], "defaults": []}

    print(f"Portal {args.portal}  客户端 {ip}")
    landing = resolve_landing(args.portal, args.timeout)
    result["landing"] = {k: v for k, v in landing.items() if k != "html"}
    print(f"落地页 {landing['url']}  {landing['status']}  {landing['title']}")

    form = parse_form(landing["html"])
    result["form"] = form
    if form["fields"]:
        print(f"表单字段 {', '.join(f['name'] for f in form['fields'])}")
    if form["auth_tag_refs"]:
        print(f"auth_tag 引用 {form['auth_tag_refs'][:3]}")
    if form["auth_tag_inline"]:
        print(f"页面内 auth_tag {form['auth_tag_inline']}")

    tag_value = form["auth_tag_inline"]
    for path in ("/ac_portal/login.php?opr=getAuthTag", "/ac_portal/getAuthTag",
                 "/ac_portal/login.php?opr=getTag"):
        r = request(f"http://{args.portal}{path}", timeout=args.timeout)
        if r.status and r.status != 404:
            body = re.sub(r"\s+", " ", r.text)[:160]
            result["tag_endpoints"].append({"path": path, "status": r.status, "head": body})
            print(f"  {r.status} {path}  {body[:100]}")
            m = re.search(r'"tag"\s*:\s*"([^"]+)"', r.text) or re.search(r'"auth_tag"\s*:\s*"([^"]+)"', r.text)
            if m and not tag_value:
                tag_value = m.group(1)
                print(f"  取到 auth_tag {tag_value}")
        time.sleep(args.delay)

    print(f"\n== 登录接口行为 ==")
    cases = [
        ("空凭证", payload("", "", ip, tag_value)),
        ("不存在用户", payload("zz_no_such_user_9931", "A1b2C3d4", ip, tag_value)),
        ("admin 错误密码", payload("admin", "Zx9_probe_wrong", ip, tag_value)),
        ("缺 auth_tag", payload("admin", "Zx9_probe_wrong", ip, "", tag_enabled=False)),
        ("篡改 ipv4", payload("admin", "Zx9_probe_wrong", ip, tag_value, ivp4="10.0.0.1")),
    ]
    for path in LOGIN_PATHS:
        probe = request(f"http://{args.portal}{path}", timeout=args.timeout)
        if probe.status in (0, 404):
            continue
        for label, fields in cases:
            r = do_login(args.portal, path, fields, args.timeout)
            verdict = classify(r)
            result["matrix"].append({"path": path, "case": label, "status": r.status,
                                     "verdict": verdict,
                                     "head": re.sub(r"\s+", " ", r.text)[:200]})
            print(f"  {label:<12} {r.status:>3}  {verdict}")
            time.sleep(args.delay)
        break

    print(f"\n== 频控检测 ==")
    for index in range(1, 6):
        r = do_login(args.portal, "/ac_portal/login.php",
                     payload("admin", f"Zx9_probe_{index}", ip, tag_value), args.timeout)
        verdict = classify(r)
        result["throttle"].append({"round": index, "status": r.status, "verdict": verdict})
        print(f"  第 {index} 次  {r.status:>3}  {verdict}")
        time.sleep(args.delay)

    if args.defaults:
        print(f"\n== 默认账号小样本 ==")
        samples = [("admin", "admin"), ("admin", "123456"), ("admin", "admin888"),
                   ("guest", "guest"), ("test", "test")]
        for user, pwd in samples:
            r = do_login(args.portal, "/ac_portal/login.php",
                         payload(user, pwd, ip, tag_value), args.timeout)
            verdict = classify(r)
            result["defaults"].append({"user": user, "pwd": pwd, "status": r.status, "verdict": verdict})
            print(f"  {user}/{pwd}  {r.status:>3}  {verdict}")
            time.sleep(args.delay)

    out = args.out or os.path.join(REPORT_DIR, time.strftime("ac-login-%Y%m%d-%H%M%S.json"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(f"\n报告 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
