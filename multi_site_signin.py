#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多站点自动签到 (HDTime / CrabPT / switch520 / V2Free)
=====================================================
凭据全部来自环境变量 (GitHub Secrets)，脚本本身不含任何账号信息。

2026-12-02 重构要点
-------------------
1. switch520 改为【真实签到】：GET /user/coin 提取 data-nonce →
   POST /wp-admin/admin-ajax.php (action=user_qiandao)。
   旧版只检查页面关键字，从未真正执行签到（假成功）。
2. V2Free 修正默认域名 (www.v2free.net)，登录前先预热拿 CF Cookie，
   按 ret 字段判定；请求被 Cloudflare 拦截时自动用 cloudscraper 重试。
3. 所有请求带重试（3 次指数退避），网络抖动不再直接判失败。
4. beijing_now() 改用 timezone-aware datetime，消除 utcnow 弃用警告。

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
  HDTIME_METHOD / CRABPT_METHOD                      (GET / POST)
  HDTIME_DATA / CRABPT_DATA                          (POST 表单体，JSON 字符串)
  *_SUCCESS_KEYWORDS / *_FAIL_KEYWORDS               (逗号分隔判定关键字)

通用可选:
  PUSHPLUS_TOKEN / BARK_URL / WECOM_WEBHOOK   运行结果推送
  HTTP_PROXY / HTTPS_PROXY                    需要代理时设置
"""
import os
import sys
import json
import re
import time
import random
import urllib.parse
from datetime import datetime, timedelta, timezone

try:
    import requests
except ImportError:
    print("❌ 缺少依赖 requests，请先 pip install requests")
    sys.exit(1)

# cloudscraper 为可选依赖：仅在 Cloudflare 拦截时使用
try:
    import cloudscraper
    _HAVE_CLOUDSCRAPER = True
except ImportError:
    _HAVE_CLOUDSCRAPER = False

# ==================== 工具函数 ====================
TZ_BJ = timezone(timedelta(hours=8))

def env(name, default=None):
    v = os.getenv(name)
    return v if v not in (None, "") else default

def env_list(name, default=None):
    v = os.getenv(name)
    if not v:
        return default or []
    return [x.strip() for x in v.split(",") if x.strip()]

def beijing_now():
    return datetime.now(TZ_BJ)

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

RETRY_TIMES = int(env("HTTP_RETRY_TIMES", "3"))   # 总尝试次数
RETRY_BASE_DELAY = float(env("HTTP_RETRY_BASE_DELAY", "3"))  # 首次重试等待秒数


def _is_cf_challenge(resp):
    """识别 Cloudflare 拦截（403 challenge / 503 + JS challenge 页面）"""
    if resp is None:
        return False
    if resp.headers.get("cf-mitigated", "").lower() in ("challenge", "managed"):
        return True
    if resp.status_code in (403, 503):
        head = (resp.text or "")[:2000].lower()
        return "cloudflare" in head or "jschl" in head or "cf-browser-verification" in head \
            or "just a moment" in head or "challenge-platform" in head
    return False


def http_request(method, url, headers=None, data=None, timeout=25,
                 session=None, label=""):
    """带重试的请求封装。
    返回 (resp, err_msg)。全部重试耗尽时 resp=None。
    Cloudflare 拦截且安装了 cloudscraper 时自动切换浏览器指纹重试。
    """
    last_err = None
    for attempt in range(1, RETRY_TIMES + 1):
        try:
            s = session or requests
            kw = dict(headers=headers, timeout=timeout, proxies=PROXY or None)
            resp = s.post(url, data=data, **kw) if method == "POST" else s.get(url, **kw)
            if _is_cf_challenge(resp) and _HAVE_CLOUDSCRAPER:
                # 换 cloudscraper（模拟浏览器过 CF），独立会话避免 cookie 冲突
                sc = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows"})
                kw2 = dict(headers=headers, timeout=timeout, proxies=PROXY or None)
                resp2 = sc.post(url, data=data, **kw2) if method == "POST" else sc.get(url, **kw2)
                if not _is_cf_challenge(resp2):
                    print(f"   ☁️ {label}: cloudscraper 已通过 Cloudflare (第{attempt}次尝试)")
                    return resp2, None
            return resp, None
        except Exception as e:
            last_err = str(e)[:120]
            if attempt < RETRY_TIMES:
                delay = RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 1)
                print(f"   ⏳ {label}: 第{attempt}次请求失败({last_err})，{delay:.0f}s 后重试")
                time.sleep(delay)
    return None, last_err


# ==================== 站点配置 ====================
def build_sites():
    return [
        {
            "name": "HDTime",
            "type": "keyword",                       # GET 页面即完成签到（NexusPHP 幂等）
            "url": env("HDTIME_URL", "https://hdtime.org/attendance.php"),
            "method": env("HDTIME_METHOD", "GET").upper(),
            "cookie": env("HDTIME_COOKIE"),
            "data": env("HDTIME_DATA"),
            "success": parse_keywords("HDTIME_SUCCESS_KEYWORDS",
                                      ["签到成功", "已签到", "今日已签到", "打卡成功"]),
            "fail": parse_keywords("HDTIME_FAIL_KEYWORDS",
                                   ["未登录", "请先登录", "登录超时"]),
            "required": "HDTIME_COOKIE",
        },
        {
            "name": "CrabPT",
            "type": "keyword",
            "url": env("CRABPT_URL", "https://crabpt.vip/attendance.php"),
            "method": env("CRABPT_METHOD", "GET").upper(),
            "cookie": env("CRABPT_COOKIE"),
            "data": env("CRABPT_DATA"),
            "success": parse_keywords("CRABPT_SUCCESS_KEYWORDS",
                                      ["签到成功", "已签到", "今日已签到", "打卡成功"]),
            "fail": parse_keywords("CRABPT_FAIL_KEYWORDS",
                                   ["未登录", "请先登录", "登录超时"]),
            "required": "CRABPT_COOKIE",
        },
        {
            "name": "switch520",
            "type": "ripro_ajax",                    # 真实签到：admin-ajax + 动态 nonce
            "url": env("SWITCH520_URL", "https://www.switch520.org/user/coin"),
            "ajax_url": env("SWITCH520_AJAX_URL",
                            "https://www.switch520.org/wp-admin/admin-ajax.php"),
            "method": "GET",
            "user": env("SWITCH520_USER"),           # 账密优先：自动登录，rememberme=1 下 cookie 有效 14 天
            "pass": env("SWITCH520_PASS"),
            "cookie": env("SWITCH520_COOKIE"),       # 兜底：短效登录 Cookie（未勾记住我仅 48h）
            "data": None,
            "success": [],                           # ripro_ajax 类型用 JSON status 判定
            "fail": parse_keywords("SWITCH520_FAIL_KEYWORDS",
                                   ["请先登录", "用户名或密码", "login_form"]),
            "required": "SWITCH520_USER 或 SWITCH520_COOKIE",
        },
    ]


# ==================== 签到执行器 ====================
def _signin_keyword(site):
    """NexusPHP 类：GET/POST 页面 + 关键字判定（GET 即签到，页面幂等）"""
    name = site["name"]
    resp, err = http_request(site["method"], site["url"],
                             headers={"User-Agent": UA, "Cookie": site["cookie"]},
                             data=site["data"], label=name)
    if resp is None:
        return False, f"请求异常: {err}"

    text = resp.text or ""
    if resp.status_code != 200:
        if _is_cf_challenge(resp):
            return False, f"HTTP {resp.status_code}：Cloudflare 拦截（可稍后重跑）"
        return False, f"HTTP {resp.status_code}"

    for kw in site["fail"]:
        if kw in text:
            return False, f"命中失败标识「{kw}」（Cookie 可能已过期）"
    for kw in site["success"]:
        if kw in text:
            return True, f"签到成功（命中「{kw}」）"
    return False, f"未识别到签到结果（页面 {len(text)} 字节，请核对 URL/关键字）"


def _signin_ripro(site):
    """switch520 (Ripro-v2 主题)：
    登录方式二选一：
      1) 账密自动登录（推荐）：POST admin-ajax {action:user_login, username, password, rememberme:1}
         登录成功由 Session 自动持有 Cookie（rememberme 下 14 天有效）。
      2) 浏览器 Cookie 兜底：直接以 Cookie 访问（未勾「记住我」的 Cookie 仅 48h 有效）。
    签到: GET /user/coin 提取 go-user-qiandao 的 data-nonce →
          POST /wp-admin/admin-ajax.php {action: user_qiandao, nonce}
    响应: {"status":"1","msg":"签到成功，奖励已到账：0.5金币"}
          {"status":"0","msg":"今日已签到，请明日再来"}
    已签到时页面按钮自带 disabled 属性。
    """
    name = site["name"]
    base = site["url"].rsplit("/", 1)[0] + "/"
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": base})

    cookie = site.get("cookie")
    user = site.get("user")
    pwd = site.get("pass")

    # 1) 建立登录态
    if user and pwd:
        r, err = http_request("POST", site["ajax_url"], session=s,
                              headers={"User-Agent": UA, "Referer": base},
                              data={"action": "user_login", "username": user,
                                    "password": pwd, "rememberme": "1"},
                              label=name + "-登录")
        if r is None:
            return False, f"登录请求异常: {err}"
        try:
            d = json.loads((r.text or "").strip())
        except Exception:
            return False, f"登录响应非 JSON: HTTP {r.status_code} {(r.text or '')[:60]}"
        if str(d.get("status")) != "1":
            return False, f"登录失败: {str(d.get('msg', ''))[:50]}（请核对 SWITCH520_USER/PASS）"
        login_note = "账密登录成功"
    elif cookie:
        s.headers["Cookie"] = cookie
        login_note = "Cookie 模式"
    else:
        return False, f"未配置 {site['required']}（跳过）"

    # 2) 打开用户页
    resp, err = http_request("GET", site["url"], session=s, label=name)
    if resp is None:
        return False, f"页面请求异常: {err}"
    page = resp.text or ""
    if resp.status_code != 200:
        return False, f"页面 HTTP {resp.status_code}"

    # 3) 登录态检查（未登录页含 login-btn 且无退出标记）
    for kw in site["fail"]:
        if kw in page:
            return False, f"命中失败标识「{kw}」（登录态异常）"
    if "login-btn" in page and "wp-logout" not in page:
        if cookie and not (user and pwd):
            return False, "Cookie 已失效（页面处于未登录状态，未勾记住我的 Cookie 仅 48h）——建议改配 SWITCH520_USER/PASS 账密"
        return False, "登录后仍为未登录状态（站点可能开启风控，请人工核对）"

    # 4) 提取签到按钮 nonce
    m = re_search_nonce(page)
    if not m:
        if "coin" in page.lower() and "wp-logout" in page:
            return True, "页面无签到按钮（可能今日已完成）"
        return False, "未找到签到按钮（页面可能改版，请人工核对）"
    nonce, disabled = m

    if disabled:
        return True, "今日已签到（按钮为禁用状态）"

    # 5) 执行真实签到
    resp2, err2 = http_request("POST", site["ajax_url"], session=s,
                               headers={"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"},
                               data={"action": "user_qiandao", "nonce": nonce},
                               label=name + "-签到")
    if resp2 is None:
        return False, f"签到请求异常: {err2}"
    body = (resp2.text or "").strip()
    try:
        d = json.loads(body)
    except Exception:
        return False, f"签到响应非 JSON: HTTP {resp2.status_code} {body[:80]}"

    msg = str(d.get("msg", ""))
    if str(d.get("status")) == "1":
        return True, f"签到成功，{msg}" if msg else "签到成功"
    if "已签到" in msg or "明日" in msg:
        return True, f"今日已签到（{msg[:30]}）"
    if "nonce" in body.lower() or "过期" in msg:
        return False, f"nonce 失效: {msg[:60]}（可重跑一次）"
    return False, f"签到失败: {msg[:60] or body[:60]}"


def re_search_nonce(page):
    """从页面提取 (nonce, disabled)。返回 None 表示无签到按钮。"""
    m = re.search(r'<button[^>]*go-user-qiandao[^>]*>', page, re.S)
    if not m:
        return None
    tag = m.group(0)
    nm = re.search(r'data-nonce="([a-f0-9]+)"', tag)
    if not nm:
        return None
    return nm.group(1), "disabled" in tag


def do_signin(site):
    """执行单个站点签到，返回 (success: bool, message: str)"""
    if site["type"] == "ripro_ajax":
        return _signin_ripro(site)
    return _signin_keyword(site)


# ==================== V2Free（SSPanel：登录换 Cookie） ====================
def v2free_signin(accounts):
    """accounts: [(email, password), ...]
    流程: GET /auth/login 预热(CF cookie) → POST /auth/login → POST /user/checkin
    判定: ret==1 成功；msg 含「已签到」也算成功
    """
    results = []
    base = env("V2FREE_URL", "https://www.v2free.net").rstrip("/")
    for email, pwd in accounts:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Referer": base + "/auth/login"})
        try:
            # 0) 预热：让 Cloudflare 先种 cookie
            r0, err0 = http_request("GET", base + "/auth/login", session=s,
                                    headers={"User-Agent": UA}, label="V2Free-预热")
            if r0 is not None and _is_cf_challenge(r0):
                results.append((email, False, "预热即被 Cloudflare 拦截（时段性，稍后重跑）"))
                continue

            # 1) 登录（SSPanel: email/passwd 表单）
            r, err = http_request("POST", base + "/auth/login", session=s,
                                  headers={"User-Agent": UA, "Referer": base + "/auth/login",
                                           "X-Requested-With": "XMLHttpRequest"},
                                  data={"email": email, "passwd": pwd, "code": "",
                                        "agree": "1", "remember_me": "1"},
                                  label="V2Free-登录")
            if r is None:
                results.append((email, False, f"登录请求异常: {err}"))
                continue
            if _is_cf_challenge(r):
                results.append((email, False, "登录被 Cloudflare 拦截（时段性，稍后重跑）"))
                continue
            try:
                d = r.json()
            except Exception:
                results.append((email, False, f"登录响应非 JSON: HTTP {r.status_code}"))
                continue
            # 登录限频（"请求过于频繁"）时等待后重试
            retry_login = 0
            while d.get("ret") != 1 and ("频繁" in str(d.get("msg", "")) or "frequent" in str(d.get("msg", "")).lower()) and retry_login < 2:
                retry_login += 1
                wait = 30 * retry_login
                print(f"   ⏳ V2Free 登录限频，{wait}s 后重试（第{retry_login}次）")
                time.sleep(wait)
                r, err = http_request("POST", base + "/auth/login", session=s,
                                      headers={"User-Agent": UA, "Referer": base + "/auth/login",
                                               "X-Requested-With": "XMLHttpRequest"},
                                      data={"email": email, "passwd": pwd, "code": "",
                                            "agree": "1", "remember_me": "1"},
                                      label="V2Free-登录重试")
                if r is None:
                    break
                try:
                    d = r.json()
                except Exception:
                    break
            if d.get("ret") != 1:
                results.append((email, False, f"登录失败: {str(d.get('msg', ''))[:50]}"))
                continue

            # 2) 签到（限频时等待重试）
            r2, err2 = http_request("POST", base + "/user/checkin", session=s,
                                    headers={"User-Agent": UA, "Referer": base + "/user",
                                             "X-Requested-With": "XMLHttpRequest"},
                                    label="V2Free-签到")
            if r2 is None:
                results.append((email, False, f"签到请求异常: {err2}"))
                continue
            try:
                d2 = r2.json()
            except Exception:
                results.append((email, False, f"签到响应非 JSON: HTTP {r2.status_code}"))
                continue
            retry_checkin = 0
            while d2.get("ret") != 1 and ("频繁" in str(d2.get("msg", "")) or "frequent" in str(d2.get("msg", "")).lower()) and retry_checkin < 2:
                retry_checkin += 1
                wait = 30 * retry_checkin
                print(f"   ⏳ V2Free 签到限频，{wait}s 后重试（第{retry_checkin}次）")
                time.sleep(wait)
                r2, err2 = http_request("POST", base + "/user/checkin", session=s,
                                        headers={"User-Agent": UA, "Referer": base + "/user",
                                                 "X-Requested-With": "XMLHttpRequest"},
                                        label="V2Free-签到重试")
                if r2 is None:
                    break
                try:
                    d2 = r2.json()
                except Exception:
                    break
            msg = str(d2.get("msg", ""))
            if d2.get("ret") == 1 or any(k in msg for k in ("已签到", "已經簽到", "已经签到", "签到过", "簽到過")):
                results.append((email, True, f"签到成功: {msg[:60] or '已签到'}"))
            else:
                results.append((email, False, f"签到失败: {msg[:60] or r2.text[:60]}"))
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
                          timeout=10, proxies=PROXY or None)
            sent.append("PushPlus")
        except Exception:
            pass
    bark = env("BARK_URL")
    if bark:
        try:
            requests.post(f"{bark.rstrip('/')}/{urllib.parse.quote(title)}",
                          data={"body": content}, timeout=10, proxies=PROXY or None)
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
                          timeout=10, proxies=PROXY or None)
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
    fresh = 0        # 真实执行的新签到数
    already = 0      # 今日已完成（幂等命中）数

    # --- PT 站 & switch520 ---
    for site in build_sites():
        has_cred = bool(site.get("cookie") or (site.get("user") and site.get("pass")))
        if not has_cred:
            print(f"⏭️  {site['name']}: 未配置凭据，跳过")
            report.append(f"⏭️ {site['name']}: 未配置凭据，跳过")
            continue
        total += 1
        # 随机延迟，降低风控概率
        time.sleep(random.uniform(1.0, 2.5))
        success, msg = do_signin(site)
        if success:
            ok_cnt += 1
            if "已签到" in msg or "已签" in msg or "禁用" in msg or "已完成" in msg:
                already += 1
                mark = "☑️"
            else:
                fresh += 1
                mark = "✅"
        else:
            mark = "❌"
        line = f"{mark} {site['name']}: {msg}"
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
                    if "已签到" in msg:
                        already += 1
                        mark = "☑️"
                    else:
                        fresh += 1
                        mark = "✅"
                else:
                    mark = "❌"
                line = f"{mark} V2Free({email}): {msg}"
                print(line)
                report.append(line)
    else:
        print("⏭️  V2Free: 未配置账号密码，跳过")

    # --- 汇总 ---
    summary = (f"\n📊 汇总: {ok_cnt}/{total} 成功"
               f"（新签 {fresh}，已完成 {already}，失败 {total - ok_cnt}）")
    print(summary)
    report.append(summary)
    if total > 0 and ok_cnt == total:
        report.append("🎉 全部站点今日签到完成")

    content = "\n".join(report)
    sent = notify("多站点签到报告", content)
    if sent:
        print(f"📢 已推送: {', '.join(sent)}")

    print("=" * 60)
    return 0 if ok_cnt == total and total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
