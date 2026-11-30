#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多站点自动签到 (HDTime / CrabPT / switch520 / V2Free)
=====================================================
凭据全部来自环境变量 (GitHub Secrets)，脚本本身不含任何账号信息。

设计原则：配置驱动 —— 每个站点的 URL / 方法 / Cookie / 判定关键字
都可用环境变量覆盖，默认值填常见配置；若某站点接口变动，改 Secret 即可，
无需改代码。

环境变量清单
------------
必填（对应站点要签到才需要）:
  HDTIME_COOKIE      HDTime 站点 Cookie（浏览器 F12 -> Network 复制）
  CRABPT_COOKIE      CrabPT 站点 Cookie
  SWITCH520_COOKIE   switch520 站点 Cookie（wordpress_logged_in_xxx=...）
  V2FREE_USER        V2Free 登录邮箱（多账号逗号分隔）
  V2FREE_PASSWORD    V2Free 登录密码（多账号逗号分隔，与邮箱一一对应）

可选（接口变动时覆盖默认值）:
  HDTIME_URL / CRABPT_URL / SWITCH520_URL / V2FREE_URL
  HDTIME_METHOD / CRABPT_METHOD / SWITCH520_METHOD   (GET / POST)
  HDTIME_DATA / CRABPT_DATA / SWITCH520_DATA         (POST 表单体，JSON 字符串)
  *_SUCCESS_KEYWORDS / *_FAIL_KEYWORDS               (逗号分隔判定关键字)

通用可选:
  PUSHPLUS_TOKEN / BARK_URL / WECOM_WEBHOOK   运行结果推送
  HTTP_PROXY / HTTPS_PROXY                    需要代理时设置
"""
import os
import sys
import json
import time
import random
import urllib.parse
from datetime import datetime

try:
    import requests
except ImportError:
    print("❌ 缺少依赖 requests，请先 pip install requests")
    sys.exit(1)

# ==================== 工具函数 ====================
def env(name, default=None):
    v = os.getenv(name)
    return v if v not in (None, "") else default

def env_list(name, default=None):
    v = os.getenv(name)
    if not v:
        return default or []
    return [x.strip() for x in v.split(",") if x.strip()]

def beijing_now():
    return datetime.utcnow() + __import__("datetime").timedelta(hours=8)

def parse_keywords(name, default):
    raw = env(name)
    if not raw:
        return default
    return [k.strip() for k in raw.split(",") if k.strip()]

PROXY = {}
if env("HTTP_PROXY") or env("HTTPS_PROXY"):
    PROXY = {"http": env("HTTP_PROXY"), "https": env("HTTPS_PROXY")}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

# ==================== 站点配置 ====================
def build_sites():
    return [
        {
            "name": "HDTime",
            "url": env("HDTIME_URL", "https://hdtime.org/attendance.php"),
            "method": env("HDTIME_METHOD", "GET").upper(),
            "cookie": env("HDTIME_COOKIE"),
            "data": env("HDTIME_DATA"),
            "success": parse_keywords("HDTIME_SUCCESS_KEYWORDS",
                                      ["签到成功", "已签到", "今日已签到", "打卡成功"]),
            "fail": parse_keywords("HDTIME_FAIL_KEYWORDS",
                                   ["未登录", "请先登录", "登录超时", "cookie"]),
            "required": "HDTIME_COOKIE",
        },
        {
            "name": "CrabPT",
            "url": env("CRABPT_URL", "https://crabpt.xyz/attendance.php"),
            "method": env("CRABPT_METHOD", "GET").upper(),
            "cookie": env("CRABPT_COOKIE"),
            "data": env("CRABPT_DATA"),
            "success": parse_keywords("CRABPT_SUCCESS_KEYWORDS",
                                      ["签到成功", "已签到", "今日已签到", "打卡成功"]),
            "fail": parse_keywords("CRABPT_FAIL_KEYWORDS",
                                   ["未登录", "请先登录", "登录超时", "cookie"]),
            "required": "CRABPT_COOKIE",
        },
        {
            "name": "switch520",
            "url": env("SWITCH520_URL", "https://www.switch520.org/user/coin"),
            "method": env("SWITCH520_METHOD", "GET").upper(),
            "cookie": env("SWITCH520_COOKIE"),
            "data": env("SWITCH520_DATA"),
            "success": parse_keywords("SWITCH520_SUCCESS_KEYWORDS",
                                      ["签到成功", "已签到", "今日已签到", "签到"]),
            "fail": parse_keywords("SWITCH520_FAIL_KEYWORDS",
                                   ["未登录", "请先登录", "登录", "error"]),
            "required": "SWITCH520_COOKIE",
        },
    ]

# ==================== 通用签到执行器 ====================
def do_signin(site):
    """执行单个站点签到，返回 (success: bool, message: str)"""
    name = site["name"]
    if not site["cookie"]:
        return False, f"未配置 {site['required']}（跳过）"

    headers = {"User-Agent": UA, "Cookie": site["cookie"]}
    if site["data"]:
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    try:
        if site["method"] == "POST":
            resp = requests.post(site["url"], headers=headers,
                                 data=site["data"], timeout=15, proxies=PROXY)
        else:
            resp = requests.get(site["url"], headers=headers,
                                timeout=15, proxies=PROXY)
    except Exception as e:
        return False, f"请求异常: {e}"

    text = resp.text or ""
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}"

    # 判定逻辑：先查失败关键字，再查成功关键字
    for kw in site["fail"]:
        if kw in text:
            return False, f"命中失败标识「{kw}」（Cookie 可能已过期）"
    for kw in site["success"]:
        if kw in text:
            return True, f"签到成功（命中「{kw}」）"

    # 没有明确标识时，用页面长度做弱判断
    return False, f"未识别到签到结果（页面 {len(text)} 字节，请核对 URL/关键字）"

# ==================== V2Free（需登录换 Cookie） ====================
def v2free_signin(accounts):
    """accounts: [(email, password), ...]"""
    results = []
    base = env("V2FREE_URL", "https://v2free.com").rstrip("/")
    for email, pwd in accounts:
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
        try:
            # 1) 登录
            r = s.post(f"{base}/auth/login",
                       data={"email": email, "passwd": pwd},
                       timeout=15, proxies=PROXY)
            if r.status_code != 200:
                results.append((email, False, f"登录 HTTP {r.status_code}"))
                continue
            # 2) 签到
            r2 = s.post(f"{base}/user/checkin", timeout=15, proxies=PROXY)
            body = r2.text or ""
            if r2.status_code == 200 and ("签到成功" in body or "已签到" in body
                                          or "checkin" in body.lower()):
                results.append((email, True, "签到成功"))
            else:
                results.append((email, False,
                                f"签到失败 HTTP {r2.status_code} {body[:80]}"))
        except Exception as e:
            results.append((email, False, f"异常: {e}"))
    return results

# ==================== 推送 ====================
def notify(title, content):
    sent = []
    token = env("PUSHPLUS_TOKEN")
    if token:
        try:
            requests.post("https://www.pushplus.plus/send",
                          data={"token": token, "title": title,
                                "content": content, "template": "txt"},
                          timeout=10, proxies=PROXY)
            sent.append("PushPlus")
        except Exception:
            pass
    bark = env("BARK_URL")
    if bark:
        try:
            requests.post(f"{bark.rstrip('/')}/{urllib.parse.quote(title)}",
                          data={"body": content}, timeout=10, proxies=PROXY)
            sent.append("Bark")
        except Exception:
            pass
    hook = env("WECOM_WEBHOOK")
    if hook:
        try:
            if not hook.startswith("http"):
                hook = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={hook}"
            requests.post(hook, json={"msgtype": "text",
                                      "text": {"content": f"{title}\n{content}"}},
                          timeout=10, proxies=PROXY)
            sent.append("企业微信")
        except Exception:
            pass
    return sent

# ==================== 主流程 ====================
def main():
    print("=" * 60)
    print(f"🚀 多站点自动签到  {beijing_now():%Y-%m-%d %H:%M:%S}")
    print("=" * 60)

    report = []
    ok_cnt = 0
    total = 0

    # --- PT 站 & switch520 ---
    for site in build_sites():
        total += 1
        if not site["cookie"]:
            print(f"⏭️  {site['name']}: 未配置 Cookie，跳过")
            report.append(f"⏭️ {site['name']}: 未配置 Cookie，跳过")
            continue
        # 随机延迟，降低风控概率
        time.sleep(random.uniform(1.0, 2.5))
        success, msg = do_signin(site)
        if success:
            ok_cnt += 1
        line = f"{'✅' if success else '❌'} {site['name']}: {msg}"
        print(line)
        report.append(line)

    # --- V2Free ---
    users = env_list("V2FREE_USER")
    pwds = env_list("V2FREE_PASSWORD")
    if users and pwds:
        if len(users) != len(pwds):
            print("⚠️  V2FREE_USER 与 V2FREE_PASSWORD 数量不一致，请检查")
            report.append("⚠️ V2Free: 账号与密码数量不一致")
        else:
            for (email, success, msg) in v2free_signin(list(zip(users, pwds))):
                total += 1
                if success:
                    ok_cnt += 1
                line = f"{'✅' if success else '❌'} V2Free({email}): {msg}"
                print(line)
                report.append(line)
    else:
        print("⏭️  V2Free: 未配置账号密码，跳过")

    # --- 汇总 ---
    summary = f"\n📊 汇总: {ok_cnt}/{total} 成功"
    print(summary)
    report.append(summary)

    content = "\n".join(report)
    sent = notify("多站点签到报告", content)
    if sent:
        print(f"📢 已推送: {', '.join(sent)}")

    print("=" * 60)
    return 0 if ok_cnt == total and total > 0 else 1

if __name__ == "__main__":
    sys.exit(main())