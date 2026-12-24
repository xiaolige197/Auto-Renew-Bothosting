#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot-hosting.net 免费容器自动续期（SeleniumBase UC 模式）

运行方式：xvfb-run --auto-servernum python3 app.py

修复要点（相对旧版）：
  1. 新版 Cloudflare Turnstile 把 iframe 挂在 closed shadow root 里，页面 JS 和
     WebDriver 都看不到，也没有 input[name="cf-turnstile-response"]；
     现在用 CDP DOM.getDocument(pierce=True) + DOM.getBoxModel 穿透拿到 iframe
     的视口坐标和 widgetId，token 用官方 window.turnstile.getResponse() 读取。
     不修改 window.turnstile 对象，避免触发 Cloudflare 反篡改检测。
  2. 旧版用 xdotool 按估算的屏幕坐标猛点同一位置（无真人鼠标轨迹、坐标
     在 Xvfb 下容易偏移），会被 Cloudflare 判定为自动化并反复使挑战失效。
     现在先 CDP 穿透拿到精确视口坐标，换算成屏幕坐标后按 UC 模式标准做法：
     断开 chromedriver -> PyAutoGUI 曲线轨迹鼠标点击 -> 重连；点击期间没有
     CDP/WebDriver 连接。同时启用软件 WebGL（--enable-unsafe-swiftshader，
     否则 Xvfb 下 WebGL=none 是明显自动化特征）、按出口 IP 匹配浏览器时区、
     模拟人类鼠标轨迹；headless 模式兜底用 CDP Input 轨迹点击。
  3. 旧版提交后直接 sb.open('/dash/billings')，把登录失败导致的
     '?error=disconnect' 重定向误判成登录流程问题；现在监听
     POST /api/auth/email 的真实响应、等待离开 /login、支持 2FA 识别，
     并在失败通知里带上明确原因；Turnstile 未检测到时打印完整诊断信息。
"""

import os, re, sys, time, random, json, requests, subprocess
from seleniumbase import SB

# Windows 控制台/CI 默认编码可能是 cp1252，打印中文和 emoji 会 UnicodeEncodeError；
# 强制 stdout/stderr 用 UTF-8 输出（errors=replace 兜底）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱必填，登录和通知使用
PASSWORD      = os.environ.get("PASSWORD") or ""        # 主用密码登录方式, 失败时才使用,必须填写
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token

BASE_URL   = "https://bot-hosting.net"
# 带上 redirect 参数，前端登录成功后会自行跳转到账单页
LOGIN_URL  = f"{BASE_URL}/login?redirect=%2Fdash%2Fbillings"
BILLINGS_URL = f"{BASE_URL}/dash/billings"

HEADLESS   = os.environ.get("HEADLESS", "false").lower() == "true"
TURNSTILE_MAX_ATTEMPTS = max(1, int(os.environ.get("TURNSTILE_MAX_ATTEMPTS", "3")))
LOGIN_MAX_ATTEMPTS     = max(1, int(os.environ.get("LOGIN_MAX_ATTEMPTS", "2")))
DEBUG_SCREENSHOT = os.environ.get("DEBUG_SCREENSHOT", "false").lower() == "true"
# 浏览器时区：默认按出口 IP 自动匹配（Cloudflare 会比对 IP 地理与时区），也可用环境变量覆盖
BROWSER_TIMEZONE = (os.environ.get("BROWSER_TIMEZONE") or "").strip()

if not (EMAIL and PASSWORD):
    print("ℹ️ 未配置 EMAIL 和 PASSWORD,脚本终止。")
    sys.exit(1)

def _tg_proxies():
    """Telegram 通知是否走本地代理（默认跟随 IS_PROXY/PROXY_SERVER，也可用 TG_PROXY 单独指定）。"""
    proxy = (os.environ.get("TG_PROXY") or "").strip()
    if not proxy and os.environ.get("IS_PROXY", "false").lower() == "true":
        proxy = (os.environ.get("PROXY_SERVER") or "").strip() or "http://127.0.0.1:1080"
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}

# 发送tg通知
def send_telegram_message(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": message},
                      proxies=_tg_proxies(), timeout=15)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 通知格式
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****'

    lines = [
        "🇫🇮 Bot-hosting 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
    ]
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"⏱️ 登录时间: {now}")
    return "\n".join(lines)

# ---------- 基础工具 ----------
def js(sb, script, default=None, errors=None):
    """在页面执行 JS；兼容 WebDriver.execute_script 与 sb.cdp.evaluate。

    注意：WebDriver 的 execute_script 会把脚本当函数体执行，所以必须写成
    'return (function(){...})();' 才能拿到返回值；而 sb.cdp.evaluate 只接受
    表达式，因此两条路径分别处理。
    """
    iife = "(function(){\n" + script + "\n})()"
    try:
        result = sb.execute_script("return " + iife + ";")
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate(iife)
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default

# 首次打开页面前注入：捕获 POST /api/auth/email 的真实响应，便于判断登录失败原因。
# 不改动 window.turnstile 本身，避免触发 Cloudflare 的反篡改检测；
# Turnstile 组件与 token 通过 CDP 穿透 DOM + 官方 getResponse() 获取。
INIT_HOOK_JS = r"""
window.__bhAuth = null;
(function () {
  var origFetch = window.fetch;
  if (typeof origFetch !== 'function') return;
  window.fetch = function () {
    var args = Array.prototype.slice.call(arguments);
    var url = typeof args[0] === 'string' ? args[0] : ((args[0] && args[0].url) || '');
    var sentToken = '';
    try {
      var init = args[1] || {};
      if (typeof init.body === 'string') {
        var parsed = JSON.parse(init.body);
        sentToken = parsed.turnstileToken || '';
      }
    } catch (e) {}
    var p = origFetch.apply(this, args);
    if (url.indexOf('/api/auth/email') !== -1) {
      try {
        p.then(function (resp) {
          try {
            resp.clone().json().then(function (body) {
              window.__bhAuth = { status: resp.status, body: body || {}, sentToken: sentToken };
            }).catch(function () {
              window.__bhAuth = { status: resp.status, body: { raw: 'non-json' }, sentToken: sentToken };
            });
          } catch (e) {}
          return resp;
        });
      } catch (e) {}
    }
    return p;
  };
})();
"""

# 指纹伪装：与 CDP Emulation.setUserAgentOverride（Windows UA + 客户端提示头）保持一致，
# 把 Xvfb 下 SwiftShader WebGL、低硬件并发、1280x1024 屏幕、空音频设备等信号替换为常见 Windows 桌面值。
def build_stealth_js(major: str) -> str:
    return r"""
(function () {
  try {
    Object.defineProperty(Navigator.prototype, 'platform', {
      get: function () { return 'Win32'; }, configurable: true
    });
    Object.defineProperty(Navigator.prototype, 'hardwareConcurrency', {
      get: function () { return 8; }, configurable: true
    });
    Object.defineProperty(Navigator.prototype, 'deviceMemory', {
      get: function () { return 8; }, configurable: true
    });
    try {
      if (window.screen && screen.width < 1600) {
        Object.defineProperty(Screen.prototype, 'width', {get: function () { return 1920; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'height', {get: function () { return 1080; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'availWidth', {get: function () { return 1920; }, configurable: true});
        Object.defineProperty(Screen.prototype, 'availHeight', {get: function () { return 1040; }, configurable: true});
      }
    } catch (e) {}
    try {
      Object.defineProperty(Navigator.prototype, 'languages', {
        get: function () { return ['en-US', 'en']; }, configurable: true
      });
    } catch (e) {}
    var vendor = 'Google Inc. (NVIDIA)';
    var renderer = 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB Direct3D11 vs_5_0 ps_5_0, D3D11)';
    function patch(proto) {
      if (!proto || !proto.getParameter) return;
      var orig = proto.getParameter;
      proto.getParameter = function (p) {
        if (p === 37445) return vendor;
        if (p === 37446) return renderer;
        return orig.apply(this, arguments);
      };
    }
    if (window.WebGLRenderingContext) patch(WebGLRenderingContext.prototype);
    if (window.WebGL2RenderingContext) patch(WebGL2RenderingContext.prototype);
    // 无头/容器环境没有音频设备，enumerateDevices 返回空数组；补上常见的音频设备
    try {
      if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {
        var origEnum = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
        var fakeDevs = [
          {deviceId: 'default', kind: 'audioinput', label: '', groupId: 'default'},
          {deviceId: 'communications', kind: 'audioinput', label: '', groupId: 'default'},
          {deviceId: 'default', kind: 'audiooutput', label: '', groupId: 'default'},
          {deviceId: 'communications', kind: 'audiooutput', label: '', groupId: 'default'}
        ];
        navigator.mediaDevices.enumerateDevices = function () {
          return origEnum().then(function (list) {
            return (list && list.length) ? list : fakeDevs;
          }).catch(function () { return fakeDevs; });
        };
      }
    } catch (e) {}
  } catch (e) {}
})();
""".replace("%MAJOR%", str(major))

# Turnstile token：用官方 getResponse()（无参取最后一个 widget，或按 CDP 穿透得到的 widgetId），
# 最后兜底隐藏域。不修改 Cloudflare 的 API 对象。
TURNSTILE_TOKEN_JS = r"""
try {
  if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
    var wid = window.__bhWidgetId;
    if (wid) {
      var candidates = [wid];
      if (wid.indexOf('cf-chl-widget-') === 0) candidates.push(wid.replace(/^cf-chl-widget-/, ''));
      for (var i = 0; i < candidates.length; i++) {
        try { var v = window.turnstile.getResponse(candidates[i]); if (v) return v; } catch (e0) {}
      }
    }
    try { var t = window.turnstile.getResponse(); if (t) return t; } catch (e1) {}
  }
} catch (e2) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = r"""
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], '
    + 'iframe[id^="cf-chl-widget-"], .cf-turnstile'
) !== null;
"""

# 视口坐标（不是屏幕坐标）：Turnstile 复选框位于 iframe 左侧约 26px、垂直居中
TS_COORDS_JS = r"""
function findIframe(root) {
  var els = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"], iframe[id^="cf-chl-widget-"]');
  for (var i = 0; i < els.length; i++) {
    var r = els[i].getBoundingClientRect();
    if (r.width > 50 && r.height > 20) return els[i];
  }
  var all = root.querySelectorAll('*');
  for (var j = 0; j < all.length; j++) {
    if (all[j].shadowRoot) {
      var f = findIframe(all[j].shadowRoot);
      if (f) return f;
    }
  }
  return null;
}
var hit = findIframe(document);
if (!hit) return null;
var r = hit.getBoundingClientRect();
var offsetX = Math.min(24, Math.round(r.width * 0.08));
return {
  cx: Math.round(r.left + offsetX),
  cy: Math.round(r.top + r.height / 2),
  x: Math.round(r.left), y: Math.round(r.top),
  w: Math.round(r.width), h: Math.round(r.height)
};
"""

# 不依赖 CDP 的定位方式：登录页里 Turnstile 挂载容器是 light DOM 的
# <div style="display:flex; min-height:65px; justify-content:center">，
# 300x65 的 iframe 在其中水平居中、顶部对齐。这样点击前完全不用 CDP 遍历 DOM，
# 减少被 Cloudflare 检测到 DevTools/DOM 检查的机会。
TS_BOX_JS = r"""
var c = document.querySelector('form div[style*="min-height: 65px"]');
if (!c) {
  var all = document.querySelectorAll('div[style*="min-height: 65px"]');
  for (var i = 0; i < all.length; i++) {
    var rr = all[i].getBoundingClientRect();
    if (rr.width > 50 && rr.height > 30) { c = all[i]; break; }
  }
}
if (!c) return null;
var r = c.getBoundingClientRect();
if (r.width < 50 || r.height < 20) return null;
var w = Math.min(300, Math.round(r.width));
var h = 65;
var left = r.left + Math.max(0, (r.width - w) / 2);
var top = r.top;
return {
  x: Math.round(left), y: Math.round(top), w: w, h: h,
  cx: Math.round(left + 24), cy: Math.round(top + h / 2),
  widgetId: ''
};
"""

# Turnstile 定位失败时的现场诊断快照
def diag_turnstile_dom(sb, errors=None):
    snap = js(sb, r"""
        var out = [];
        var ifr = document.querySelectorAll('iframe');
        out.push('top-doc iframes: ' + ifr.length);
        for (var i = 0; i < ifr.length; i++) {
            var r = ifr[i].getBoundingClientRect();
            out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height)
                     + ' x=' + Math.round(r.left) + ' y=' + Math.round(r.top)
                     + ' src=' + (ifr[i].src || '').slice(0, 90));
        }
        out.push('window.turnstile=' + (typeof window.turnstile)
                 + ' readyState=' + document.readyState);
        out.push('getResponse=' + (function(){ try { return !!window.turnstile.getResponse(); } catch(e){ return 'ERR'; } })());
        var alert = document.querySelector('[role="alert"], .alert');
        if (alert) out.push('page-alert: ' + (alert.innerText || '').slice(0, 160));
        out.push('auth=' + JSON.stringify(window.__bhAuth || null).slice(0, 220));
        return out.join('\n');
    """, "")
    for line in str(snap).splitlines():
        print("   [diag] " + line)
    try:
        cdp_box = turnstile_box_cdp(sb)
        print(f"   [diag] cdp-pierced Turnstile box: {cdp_box}")
    except Exception as e:
        print(f"   [diag] cdp-pierced box failed: {type(e).__name__}: {str(e)[:120]}")
    try:
        doc = _cdp_cmd(sb, "DOM.getDocument", {"depth": -1, "pierce": True})
        rows = []

        def collect(n):
            if not n:
                return
            if str(n.get("nodeName") or "").lower() == "iframe":
                kv = n.get("attributes") or []
                a = {str(kv[i]).lower(): kv[i + 1] for i in range(0, len(kv) - 1, 2)}
                rows.append(f"{a.get('id','')}|{a.get('src','')[:80]}")
            for c in n.get("children") or []:
                collect(c)
            for sh in n.get("shadowRoots") or []:
                collect(sh)

        collect((doc or {}).get("root"))
        print(f"   [diag] pierced iframes ({len(rows)}): {rows}")
    except Exception as e:
        print(f"   [diag] pierced iframe scan failed: {type(e).__name__}: {str(e)[:120]}")
    if errors:
        for err in errors:
            print("   [diag][exec-error] " + str(err)[:200])

def maybe_screenshot(sb, prefix="bot_hosting_failed"):
    """失败时保存整页截图（无条件保存，便于排查；GitHub Actions 需 upload-artifact 才能看到文件）。"""
    try:
        path = f"{prefix}_{int(time.time())}.png"
        sb.save_screenshot(path)
        print(f"📸 已保存诊断截图: {path}")
    except Exception as e:
        print(f"⚠️ 截图失败: {e}")

def capture_widget_screenshot(sb, prefix="turnstile_widget"):
    """用 CDP 截取 Turnstile 组件区域，便于判断是未点击、验证中还是报错状态。"""
    try:
        box = turnstile_box(sb)
        if not box:
            return
        clip = {"x": max(0, box["x"] - 5), "y": max(0, box["y"] - 5),
                "width": box["w"] + 10, "height": box["h"] + 10, "scale": 1}
        r = _cdp_cmd(sb, "Page.captureScreenshot", {"format": "png", "clip": clip})
        data = (r or {}).get("data")
        if data:
            import base64
            path = f"{prefix}_{int(time.time())}.png"
            with open(path, "wb") as f:
                f.write(base64.b64decode(data))
            print(f"📸 已保存 Turnstile 组件截图: {path} "
                  f"(GitHub Actions 需用 actions/upload-artifact 才能下载查看)")
    except Exception as e:
        print(f"⚠️ 组件截图失败: {type(e).__name__}: {str(e)[:120]}")

def _cdp_cmd(sb, method, params=None):
    """兼容 UC 模式 (sb.driver) 与 CDP 模式 (sb.cdp) 发送 CDP 命令。"""
    try:
        return sb.driver.execute_cdp_cmd(method, params or {})
    except Exception:
        return sb.execute_cdp_cmd(method, params or {})

def turnstile_box_cdp(sb):
    """通过 CDP DOM.pierce 找到 closed shadow root 里的 Turnstile iframe 视口矩形。"""
    doc = _cdp_cmd(sb, "DOM.getDocument", {"depth": -1, "pierce": True})
    root = (doc or {}).get("root")
    if not root:
        return None
    found = [None]

    def walk(node):
        if found[0]:
            return
        attrs = {}
        kv = node.get("attributes") or []
        for i in range(0, len(kv) - 1, 2):
            attrs[str(kv[i]).lower()] = kv[i + 1]
        name = str(node.get("nodeName") or "").lower()
        src = attrs.get("src", "")
        wid = attrs.get("id", "") + " " + attrs.get("name", "")
        if name == "iframe" and ("challenges.cloudflare.com" in src or "cf-chl-widget-" in wid):
            found[0] = {"nodeId": node["nodeId"],
                        "id": attrs.get("id", ""), "name": attrs.get("name", "")}
            return
        for child in node.get("children") or []:
            walk(child)
        for sh in node.get("shadowRoots") or []:
            walk(sh)
        cd = node.get("contentDocument")
        if isinstance(cd, dict):
            walk(cd)

    walk(root)
    if not found[0]:
        return None
    box = _cdp_cmd(sb, "DOM.getBoxModel", {"nodeId": found[0]["nodeId"]})
    model = (box or {}).get("model") or {}
    quad = model.get("content") or model.get("border")
    if not quad or len(quad) < 8:
        return None
    xs, ys = quad[0::2], quad[1::2]
    left, top = min(xs), min(ys)
    w, h = max(xs) - left, max(ys) - top
    if w < 50 or h < 20:
        return None
    widget_id = found[0]["id"] or found[0]["name"] or ""
    return {
        "x": round(left), "y": round(top), "w": round(w), "h": round(h),
        # Turnstile 复选框位于 iframe 内 x≈10..37, y≈19..46（300x65 标准尺寸），中心约 (24, 32.5)
        "cx": round(left + min(24, w * 0.08)),
        "cy": round(top + h / 2),
        "widgetId": widget_id,
    }

def turnstile_box(sb):
    """优先用 light DOM 容器坐标（不触发 CDP DOM 检查），失败再用 CDP 穿透兜底。"""
    box = js(sb, TS_BOX_JS, None)
    if box:
        return box
    try:
        return turnstile_box_cdp(sb)
    except Exception:
        return None

def apply_page_hooks(sb):
    """在当前文档注入：登录接口监听 + 指纹伪装。
    UC 模式下 execute_cdp_cmd 是临时会话，Page.addScriptToEvaluateOnNewDocument
    不会对新页面生效，所以改为每次 open 之后用 js() 直接注入当前文档。"""
    try:
        js(sb, INIT_HOOK_JS, None)
    except Exception as e:
        print(f"⚠️ 注入登录响应监听钩子失败（不影响主流程）: {type(e).__name__}: {str(e)[:120]}")
    if os.environ.get("SPOOF_FINGERPRINT", "true").lower() not in ("1", "true", "yes", "on"):
        return
    try:
        ua = js(sb, "return navigator.userAgent;", "") or ""
        m = re.search(r"Chrome/(\d+)", ua)
        major = m.group(1) if m else "131"
        # 关键：页面加载后用 CDP Emulation.setUserAgentOverride 带 userAgentMetadata，
        # 它会同时改 UA、navigator.platform、userAgentData 和 Sec-CH-UA-* 请求头，
        # 且对后续导航/子框架请求持续生效（--user-agent 启动参数只改 UA，头会露馅）。
        ver_major = f"{major}.0.0.0"
        _cdp_cmd(sb, "Emulation.setUserAgentOverride", {
            "userAgent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          f"(KHTML, like Gecko) Chrome/{ver_major} Safari/537.36"),
            "platform": "Win32",
            "acceptLanguage": "en-US,en;q=0.9",
            "userAgentMetadata": {
                "brands": [
                    {"brand": "Not?A_Brand", "version": "24"},
                    {"brand": "Chromium", "version": major},
                    {"brand": "Google Chrome", "version": major},
                ],
                "fullVersionList": [
                    {"brand": "Not?A_Brand", "version": "24.0.0.0"},
                    {"brand": "Chromium", "version": ver_major},
                    {"brand": "Google Chrome", "version": ver_major},
                ],
                "platform": "Windows",
                "platformVersion": "10.0.0",
                "architecture": "x86",
                "model": "",
                "mobile": False,
            },
        })
        js(sb, build_stealth_js(major), None)
        print(f"🎭 已伪装为 Windows Chrome {major} (CDP UA/头一致 + WebGL=NVIDIA + hc/dm=8 + 屏幕 1920x1080)")
    except Exception as e:
        print(f"⚠️ 注入指纹伪装失败: {type(e).__name__}: {str(e)[:120]}")

def detect_chrome_major() -> str:
    """启动前探测本机 Chrome 主版本，用于构造匹配的 Windows UA。"""
    for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"(\d+)\.", out)
            if m:
                return m.group(1)
        except Exception:
            pass
    return "131"

def remember_widget_id(sb, box):
    """把 CDP 穿透拿到的 widgetId 写到页面全局，供 getResponse(widgetId) 使用。"""
    wid = (box or {}).get("widgetId") or ""
    if wid:
        js(sb, f"window.__bhWidgetId = {json.dumps(wid)}; return true;", True)

# Turnstile 组件异步渲染，轮询等待组件出现（含 closed shadow root）
def wait_turnstile_present(sb, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        try:
            box = turnstile_box(sb)
            if box:
                remember_widget_id(sb, box)
                return True
        except Exception:
            pass
        time.sleep(1)
    return False

def turnstile_token(sb) -> str:
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""

def viewport_to_screen(sb, vx, vy):
    """把视口 CSS 坐标换算成屏幕坐标（用于 PyAutoGUI 系统级鼠标）。"""
    info = js(sb, r"""
        return {
          sx: (window.screenX || 0), sy: (window.screenY || 0),
          ow: window.outerWidth || 0, oh: window.outerHeight || 0,
          iw: window.innerWidth || 0, ih: window.innerHeight || 0
        };
    """, {}) or {}
    sx = float(info.get("sx") or 0)
    sy = float(info.get("sy") or 0)
    ow = float(info.get("ow") or 0)
    oh = float(info.get("oh") or 0)
    iw = float(info.get("iw") or 0)
    ih = float(info.get("ih") or 0)
    left_border = max(0.0, (ow - iw) / 2.0)
    top_bar = max(0.0, oh - ih)
    return int(round(vx + sx + left_border)), int(round(vy + sy + top_bar))

def _human_pyautogui_click(sx, sy):
    """带曲线轨迹、随机停顿和小幅抖动的 PyAutoGUI 点击，比直线 moveTo 更像真人。"""
    import pyautogui
    for _ in range(random.randint(2, 4)):
        pyautogui.moveTo(random.randint(max(0, sx - 420), sx + 420),
                         random.randint(max(0, sy - 260), sy + 260),
                         random.uniform(0.15, 0.45), pyautogui.easeInOutQuad)
        time.sleep(random.uniform(0.08, 0.25))
    start = pyautogui.position()
    ctrl = (start[0] + random.randint(-160, 160), start[1] + random.randint(-120, 120))
    steps = random.randint(25, 40)
    for i in range(steps + 1):
        t = i / steps
        x = (1 - t) ** 2 * start[0] + 2 * (1 - t) * t * ctrl[0] + t ** 2 * sx
        y = (1 - t) ** 2 * start[1] + 2 * (1 - t) * t * ctrl[1] + t ** 2 * sy
        pyautogui.moveTo(x + random.uniform(-1.2, 1.2), y + random.uniform(-1.2, 1.2))
        time.sleep(random.uniform(0.006, 0.018))
    time.sleep(random.uniform(0.15, 0.4))
    pyautogui.moveTo(sx + random.uniform(-1.5, 1.5), sy + random.uniform(-1.5, 1.5))
    time.sleep(random.uniform(0.05, 0.15))
    pyautogui.click()

def _gui_click(sb, box) -> bool:
    """UC 模式标准做法：断开 chromedriver -> PyAutoGUI 系统级鼠标点击 -> 重连。
    点击时没有 CDP/WebDriver 连接，Turnstile 不会因为检测到自动化连接而报 600010。"""
    if HEADLESS:
        return False
    sx, sy = viewport_to_screen(sb, box["cx"], box["cy"])
    # Windows 高 DPI 缩放：pyautogui 用物理像素，JS 坐标是 DIP
    try:
        import pyautogui
        screen_w_js = js(sb, "return screen.width;", 0) or 0
        if screen_w_js:
            ratio = pyautogui.size().width / float(screen_w_js)
            if 0.4 < ratio < 2.6 and abs(ratio - 1.0) > 0.02:
                sx, sy = int(round(sx * ratio)), int(round(sy * ratio))
                print(f"🖥️ 检测到 DPI 缩放 {ratio:.2f}，修正点击坐标 ({sx}, {sy})")
    except Exception:
        pass
    print(f"🖱️ PyAutoGUI 屏幕坐标点击 Turnstile ({sx}, {sy})")
    # 确保 Chrome 窗口在前台（Windows 上如果别的窗口有焦点，PyAutoGUI 可能点到别处）
    try:
        sb.driver.switch_to.window(sb.driver.current_window_handle)
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                found = []
                Proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

                def _cb(hwnd, lparam):
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    cls = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(hwnd, cls, 256)
                    if cls.value == "Chrome_WidgetWin_1":
                        found.append(hwnd)
                    return True

                user32.EnumWindows(Proc(_cb), 0)
                for hwnd in found:
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
    except Exception:
        pass
    disconnected = False
    try:
        try:
            if hasattr(sb.driver, "disconnect"):
                sb.driver.disconnect()
                disconnected = True
                time.sleep(0.4)
        except Exception as e:
            print(f"⚠️ 断开驱动失败（继续尝试点击）: {type(e).__name__}: {str(e)[:100]}")
        try:
            _human_pyautogui_click(sx, sy)
        except ImportError:
            from seleniumbase.core.browser_launcher import install_pyautogui_if_missing
            install_pyautogui_if_missing(sb.driver)
            _human_pyautogui_click(sx, sy)
        time.sleep(0.5)
        return True
    except Exception as e:
        print(f"⚠️ PyAutoGUI 点击失败: {type(e).__name__}: {str(e)[:120]}")
        return False
    finally:
        if disconnected:
            try:
                sb.driver.reconnect(2)
            except Exception as e:
                print(f"⚠️ 驱动重连失败: {type(e).__name__}: {str(e)[:120]}")

def _cdp_human_click(sb, box=None) -> bool:
    """用视口坐标 + CDP 真人鼠标轨迹点击 Turnstile（headless 兜底）。"""
    if not box:
        box = turnstile_box(sb) or js(sb, TS_COORDS_JS, None)
    if not box:
        print("⚠️ 无法定位 Turnstile 坐标, 打印现场诊断:")
        diag_turnstile_dom(sb)
        return False
    cx, cy = int(box["cx"]), int(box["cy"])
    print(f"🖱️ CDP 轨迹点击 Turnstile 视口坐标 ({cx}, {cy})"
          + (f" [iframe {box.get('w')}x{box.get('h')}]" if box.get("w") else ""))

    emit = lambda event, x, y, **extra: _cdp_cmd(sb, "Input.dispatchMouseEvent", dict(
        {"type": event, "x": float(x), "y": float(y), "button": "left",
         "clickCount": 1, "pointerType": "mouse"}, **extra))

    sx = cx + random.randint(110, 190)
    sy = cy - random.randint(35, 85)
    steps = 12
    for i in range(steps + 1):
        t = i / steps
        x = sx + (cx - sx) * t + random.uniform(-1.5, 1.5)
        y = sy + (cy - sy) * t + random.uniform(-1.5, 1.5)
        emit("mouseMoved", round(x, 1), round(y, 1), buttons=0)
        time.sleep(random.uniform(0.015, 0.035))
    time.sleep(random.uniform(0.08, 0.2))
    emit("mousePressed", cx, cy, buttons=1)
    time.sleep(random.uniform(0.05, 0.12))
    emit("mouseReleased", cx, cy, buttons=0)
    return True

def click_turnstile(sb) -> bool:
    """定位 Turnstile（light DOM 容器坐标优先，CDP 穿透兜底）-> 断开驱动 + PyAutoGUI 点击。"""
    box = None
    try:
        box = turnstile_box(sb)
    except Exception as e:
        print(f"⚠️ 定位 Turnstile 失败: {type(e).__name__}: {str(e)[:120]}")
    if box:
        print(f"🎯 已定位 Turnstile: {box}")
        remember_widget_id(sb, box)
        # 首选：UC 模式标准做法（断开 chromedriver 后用 PyAutoGUI 系统级点击）
        if not HEADLESS and _gui_click(sb, box):
            return True
        # 兜底：CDP 轨迹点击（headless 或 PyAutoGUI 不可用）
        return _cdp_human_click(sb, box)

    # 兜底 1：SeleniumBase 官方 UC GUI 点击（适用于 open shadow root 的旧版）
    if not HEADLESS and hasattr(sb, "uc_gui_click_captcha"):
        try:
            print("🖱️ 使用 SeleniumBase uc_gui_click_captcha 点击 Turnstile ...")
            sb.uc_gui_click_captcha(frame="iframe")
            sb.sleep(2)
            return True
        except Exception as e:
            print(f"⚠️ uc_gui_click_captcha 失败: {type(e).__name__}: {str(e)[:120]}")

    # 兜底 2：SeleniumBase CDP 内置 CAPTCHA 点击
    cdp = getattr(sb, "cdp", None)
    for name in ("solve_captcha", "click_captcha", "gui_click_captcha"):
        fn = getattr(cdp, name, None)
        if callable(fn):
            try:
                print(f"🖱️ 使用 sb.cdp.{name}() 点击 Turnstile ...")
                fn()
                sb.sleep(2)
                return True
            except Exception as e:
                print(f"⚠️ sb.cdp.{name}() 失败: {type(e).__name__}: {str(e)[:120]}")

    # 兜底 3：页面 JS 可见坐标
    return _cdp_human_click(sb)

def reset_turnstile(sb):
    """注意：turnstile.reset() 不带参数不会生效（内部按 widgetId/容器查找），
    要传挂载容器元素或 widgetId。"""
    js(sb, r"""
      try {
        if (window.turnstile && window.turnstile.reset) {
          var c = document.querySelector('form div[style*="min-height: 65px"]');
          if (c) { window.turnstile.reset(c); }
          else if (window.__bhWidgetId) { window.turnstile.reset(window.__bhWidgetId); }
          else {
            var d = document.querySelector('div[style*="min-height: 65px"]');
            if (d) window.turnstile.reset(d);
          }
        }
      } catch (e) {}
      return true;
    """, True)

def widget_signature(sb):
    """截取 Turnstile 组件区域并返回内容签名，用来判断点击是否真的落在复选框上。"""
    try:
        box = turnstile_box(sb)
        if not box:
            return None
        clip = {"x": max(0, box["x"] - 5), "y": max(0, box["y"] - 5),
                "width": box["w"] + 10, "height": box["h"] + 10, "scale": 1}
        r = _cdp_cmd(sb, "Page.captureScreenshot", {"format": "png", "clip": clip})
        data = (r or {}).get("data") or ""
        if not data:
            return None
        import hashlib
        return hashlib.md5(data.encode()).hexdigest()[:12]
    except Exception:
        return None

def solve_turnstile(sb, timeout=90, tag="Turnstile", first_wait=3) -> bool:
    if turnstile_token(sb):
        print(f"✅ {tag}已自动通过")
        return True
    if not wait_turnstile_present(sb, timeout=15):
        print(f"❌ {tag}组件未出现")
        diag_turnstile_dom(sb)
        capture_widget_screenshot(sb, "turnstile_missing")
        maybe_screenshot(sb, "bot_hosting_no_turnstile")
        return bool(turnstile_token(sb))

    deadline = time.time() + timeout
    attempt = 0
    while time.time() < deadline and attempt < TURNSTILE_MAX_ATTEMPTS:
        attempt += 1
        print(f"🛡️ {tag} 第 {attempt}/{TURNSTILE_MAX_ATTEMPTS} 次人机验证...")
        sb.sleep(first_wait if attempt == 1 else 1.5)
        sig_before = widget_signature(sb)
        click_turnstile(sb)
        sb.sleep(2)
        sig_after = widget_signature(sb)
        if sig_before and sig_after:
            if sig_before == sig_after:
                print("⚠️ 点击后 Turnstile 组件画面未变化（可能没点中复选框）")
            else:
                print("ℹ️ Turnstile 组件画面已变化（点击已生效，等待验证结果）")

        poll_end = time.time() + (12 if attempt < TURNSTILE_MAX_ATTEMPTS else 15)
        while time.time() < poll_end:
            sb.sleep(1)
            if turnstile_token(sb):
                print(f"✅ {tag}已通过(已获取 token)")
                return True
            if time.time() > deadline:
                break

        if attempt < TURNSTILE_MAX_ATTEMPTS:
            print("🔄 挑战未通过，重置组件获取新挑战...")
            reset_turnstile(sb)
            sb.sleep(3)

    print(f"❌ {tag}未通过")
    print("💡 若组件显示 'Verification failed'，通常是出口 IP（数据中心/代理）被 Cloudflare 风控，"
          "建议更换住宅 IP 或代理节点重试；已自动启用软件 WebGL、时区匹配与人类化鼠标轨迹。")
    diag_turnstile_dom(sb)
    capture_widget_screenshot(sb)
    maybe_screenshot(sb)
    return False

def handle_turnstile(sb) -> bool:
    print("🛡️ 处理 Turnstile 验证...")
    return solve_turnstile(sb, timeout=90, tag="Turnstile", first_wait=3)

def get_auth_result(sb):
    return js(sb, "return window.__bhAuth || null;", None)

def auth_error_text(auth) -> str:
    if not isinstance(auth, dict):
        return ""
    body = auth.get("body")
    if isinstance(body, dict):
        return str(body.get("error") or body.get("message") or "")[:200]
    return str(body or "")[:200]

def is_captcha_error(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in ("turnstile", "captcha", "challenge", "security",
                                  "verification", "verify", "human", "cloudflare", "expired"))

def close_extra_tabs(sb):
    """广告可能新开标签页，关掉多余的标签并切回主窗口。"""
    try:
        main = sb.driver.current_window_handle
        for h in sb.driver.window_handles:
            if h != main:
                sb.driver.switch_to.window(h)
                sb.driver.close()
        sb.driver.switch_to.window(main)
    except Exception:
        try:
            sb.driver.switch_to.default_content()
        except Exception:
            pass

def dismiss_ad_overlay(sb):
    """关闭 Google AdSense vignette 插屏广告（bot-hosting 账单页 URL 会带 #google_vignette），
    避免遮罩挡住页面导致续期按钮点不到/点击被拦截。"""
    try:
        close_extra_tabs(sb)
        is_ad = False
        try:
            url = sb.get_current_url() or ""
            is_ad = "google_vignette" in url
        except Exception:
            pass
        if not is_ad:
            is_ad = js(sb, r"""
              return !!document.querySelector('#google_vignette, [id*="google_vignette"], ins.adsbygoogle');
            """, False)
        if not is_ad:
            return False

        print("🧹 检测到广告遮罩，尝试关闭...")
        # 1) 直接点可见的 Close 按钮
        for sel in ('button:contains("Close")', 'button:contains("关闭")',
                    '[aria-label="Close"]', '[aria-label*="close" i]',
                    '[title="Close"]', 'div[role="button"]:contains("Close")'):
            try:
                if sb.is_element_visible(sel):
                    sb.click(sel, timeout=2)
                    print(f"✅ 已点击广告关闭按钮: {sel}")
                    sb.sleep(1)
                    break
            except Exception:
                pass
        # 2) 关闭按钮在广告 iframe 内：切进去找 Close 点一下
        try:
            frames = sb.driver.find_elements(
                "css selector", 'iframe[id*="google_vignette"], iframe[src*="googleads"], iframe[src*="doubleclick"]')
            for fr in frames:
                try:
                    sb.driver.switch_to.frame(fr)
                    clicked = js(sb, r"""
                      var btns = document.querySelectorAll('button, [role="button"], [aria-label*="close" i], [title*="close" i]');
                      for (var i = 0; i < btns.length; i++) {
                        var el = btns[i], r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) { el.click(); return true; }
                      }
                      return false;
                    """, False)
                    sb.driver.switch_to.default_content()
                    if clicked:
                        print("✅ 已在广告 iframe 内点击关闭")
                        break
                except Exception:
                    try:
                        sb.driver.switch_to.default_content()
                    except Exception:
                        pass
        except Exception:
            pass
        # 3) JS 移除遮罩元素并恢复滚动、去掉 #google_vignette
        removed = js(sb, r"""
          var n = 0;
          document.querySelectorAll('ins.adsbygoogle, #google_vignette, [id*="google_vignette"], [class*="vignette"]').forEach(function (el) {
            try { el.remove(); n++; } catch (e) {}
          });
          try { document.documentElement.style.overflow = ''; document.body.style.overflow = ''; } catch (e) {}
          if (location.hash.indexOf('google_vignette') >= 0) {
            history.replaceState(null, '', location.pathname + location.search);
          }
          return n;
        """, 0)
        sb.sleep(1)
        print(f"🧹 广告遮罩清理完成 (移除元素 {removed} 个)")
        return True
    except Exception as e:
        print(f"⚠️ 关闭广告遮罩失败: {type(e).__name__}: {str(e)[:100]}")
        return False

def login_with_password(sb):
    """返回 (是否登录成功, 失败原因)。"""
    for attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
        print(f"🌐 访问 {LOGIN_URL} (第 {attempt}/{LOGIN_MAX_ATTEMPTS} 次)")
        try:
            # 页面加载时断开 chromedriver（UC 模式推荐做法），避免 Turnstile 脚本加载时检测到 CDP
            if hasattr(sb, "uc_open_with_reconnect") and not HEADLESS:
                sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=4)
            else:
                sb.open(LOGIN_URL)
            sb.wait_for_ready_state_complete()
            sb.sleep(2)
            apply_timezone(sb, BROWSER_TIMEZONE)
            apply_page_hooks(sb)  # 监听登录接口 + 指纹伪装（每次 open 后注入）
            dismiss_ad_overlay(sb)  # 关掉可能出现的广告遮罩

            sb.wait_for_element_visible('input[type="email"]', timeout=20)
            print("📧 填写邮箱...")
            sb.type('input[type="email"]', EMAIL)
            # 点击 Continue 时也先断开驱动，让密码步骤和 Turnstile 脚本在无 CDP 连接时加载
            if hasattr(sb, "uc_click") and not HEADLESS:
                sb.uc_click('form button[type="submit"]', reconnect_time=4)
            else:
                sb.click('form button[type="submit"]')  # Continue with email
            sb.wait_for_element_visible('input[type="password"]', timeout=20)
            sb.sleep(1)

            print("🔑 填写密码...")
            sb.type('input[type="password"]', PASSWORD)
            sb.sleep(1.5)

            if wait_turnstile_present(sb, timeout=15):
                if not handle_turnstile(sb):
                    print("❌ 登录界面的 Turnstile 验证失败，重新加载登录页重试...")
                    diag_turnstile_dom(sb)
                    maybe_screenshot(sb, "bot_hosting_turnstile_failed")
                    continue
            else:
                print("ℹ️ 未检测到 Turnstile")
                diag_turnstile_dom(sb)
                if not turnstile_token(sb):
                    print("⚠️ 未获取到 Turnstile token，尝试重新加载登录页...")
                    continue

            sb.click('form button[type="submit"]')  # 提交登录
            print("🖱️ 提交登录按钮")

            # 等待 POST /api/auth/email 响应与页面跳转
            deadline = time.time() + 35
            auth_seen = None
            while time.time() < deadline:
                sb.sleep(1.2)
                url = sb.get_current_url()
                auth = get_auth_result(sb)
                if isinstance(auth, dict) and auth.get("status"):
                    auth_seen = auth
                    err = auth_error_text(auth)
                    print(f"📡 登录接口返回: HTTP {auth['status']}"
                          + (f", error={err}" if err else ""))
                if "/login/2fa" in url:
                    return False, "账号开启了 2FA，需人工完成二次验证"
                if "/login" not in url:
                    print(f"✅ 登录成功，落地: {url}")
                    break
                if isinstance(auth, dict) and auth.get("status") and int(auth["status"]) >= 400:
                    err = auth_error_text(auth)
                    if err and not is_captcha_error(err):
                        return False, f"登录被拒: {err}"
                    break  # 人机校验类错误 -> 外层重新登录
                if "error=disconnect" in url:
                    print("⚠️ 被重定向到 login?error=disconnect（未建立有效会话）")
                    break
            else:
                print("⏳ 等待登录结果超时")

            if "/login" in sb.get_current_url():
                err = auth_error_text(auth_seen)
                if not err and "error=disconnect" in sb.get_current_url():
                    err = "Turnstile 未通过导致会话未建立 (error=disconnect)"
                if not is_captcha_error(err):
                    return False, err or "登录后仍停留在登录页"
                continue

            # 确认能正常访问账单页（避免登录态失效被踢回 /login）
            sb.open(BILLINGS_URL)
            sb.wait_for_ready_state_complete()
            sb.sleep(2)
            dismiss_ad_overlay(sb)  # 账单页可能弹出 Google vignette 广告遮罩
            current_url = sb.get_current_url()
            current_title = sb.get_title()
            print(f"📝 当前URL: {current_url}, Title: {current_title}")
            if ("/dash/billings" in current_url and "/login" not in current_url
                    and "error=" not in current_url):
                print("✅ Password 登录成功,当前已到达账单页")
                return True, ""
            print(f"❌ 访问账单页被重定向: {current_url}")
            if "error=disconnect" in current_url:
                return False, "账单页提示 error=disconnect（登录态未生效）"

        except Exception as e:
            print(f"❌ Password 登录过程异常: {type(e).__name__}: {str(e)[:180]}")
            maybe_screenshot(sb, "bot_hosting_login_error")

    return False, "多次尝试后仍无法通过 Turnstile/登录（建议更换出口 IP 或先人工登录一次）"

# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
    response.raise_for_status()
    return response.text.strip()

def lookup_timezone(ip: str, proxy_server: str = "") -> str:
    """按出口 IP 推断时区（Cloudflare Turnstile 会比对 IP 地理与时区）。"""
    if BROWSER_TIMEZONE:
        return BROWSER_TIMEZONE
    if not ip:
        return ""
    try:
        proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
        r = requests.get(f"http://ip-api.com/json/{ip}?fields=timezone", proxies=proxies, timeout=10)
        return str((r.json() or {}).get("timezone") or "")
    except Exception:
        return ""

def apply_timezone(sb, tz: str):
    if not tz:
        return
    try:
        _cdp_cmd(sb, "Emulation.setTimezoneOverride", {"timezoneId": tz})
        got = js(sb, "return Intl.DateTimeFormat().resolvedOptions().timeZone;", "")
        print(f"🕒 浏览器时区: {tz} (实际 {got})")
    except Exception as e:
        print(f"⚠️ 设置浏览器时区失败: {type(e).__name__}: {str(e)[:100]}")

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except:
        return countdown_str

# 归一化日期为 YYYY/MM/DD
def normalize_date(date_str: str) -> str:
    parts = date_str.split('/')
    if len(parts) == 3:
        if len(parts[2]) == 4:   # MM/DD/YYYY
            return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
        if len(parts[0]) == 4:   # YYYY/MM/DD
            return f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
    return date_str

DATE_RE = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"

# 获取过期日期
def extract_expiry_date(page_source: str) -> str:
    patterns = [
        r"[Ee]xpires\s*[: \-]?\s*" + DATE_RE,   # 优先匹配包含 "Expires" 的
        DATE_RE,                                # 兜底匹配
    ]
    for pattern in patterns:
        match = re.search(pattern, page_source)
        if match:
            return normalize_date(match.group(1))
    return None

# 优先从 DOM 的 st-meta 元素提取到期日期 (不依赖页面语言)
def get_expiry_from_dom(sb) -> str:
    for selector in ['span.st-meta', '.st-meta', '[class*="st-meta"]']:
        try:
            if sb.is_element_present(selector):
                match = re.search(DATE_RE, sb.get_text(selector))
                if match:
                    return normalize_date(match.group(1))
        except Exception:
            pass
    return None

# 主流程
def main():
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print("#" * 25)

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"

    sb_kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US"}
    # 软件 WebGL：Xvfb/无 GPU 环境下默认没有 WebGL，是 Turnstile 的明显自动化特征
    chromium_args = ["--enable-unsafe-swiftshader",
                     "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                     "--disable-dev-shm-usage",
                     "--disable-quic"]  # 防止 QUIC(UDP) 绕过 socks5 代理直连暴露 runner 真实 IP  # Docker/青龙容器 /dev/shm 太小，避免 Chrome 崩溃
    extra_args = (os.environ.get("EXTRA_CHROMIUM_ARGS") or "").strip()
    if extra_args:
        chromium_args.extend(a.strip() for a in extra_args.split(",") if a.strip())
    sb_kwargs["chromium_arg"] = ",".join(chromium_args)
    # 注意：不要用 SB(agent=Windows UA) 伪装——Chrome 的 --user-agent 不会同步
    # Sec-CH-UA-Platform 请求头（仍为 "Linux"），UA 与客户端提示头矛盾反而会被风控。
    user_data_dir = (os.environ.get("USER_DATA_DIR") or "").strip()
    if user_data_dir:
        sb_kwargs["user_data_dir"] = user_data_dir
    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
        sb_kwargs["proxy"] = PROXY_SERVER
    else:
        print("🍭 未使用代理，直连访问")

    with SB(**sb_kwargs) as sb:
        try:
            ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
            print(f"📍 当前出口IP: {ip}")
            global BROWSER_TIMEZONE
            if not BROWSER_TIMEZONE:
                BROWSER_TIMEZONE = lookup_timezone(ip, PROXY_SERVER if IS_PROXY else "")
            if BROWSER_TIMEZONE:
                print(f"🕒 按出口 IP 匹配浏览器时区: {BROWSER_TIMEZONE}")
        except Exception as e:
            print(f"⚠️ 获取出口 IP 失败: {e}")

        print("🚀 启动浏览器...")
        login_ok, login_err = login_with_password(sb)
        if not login_ok:
            send_telegram_message(format_notification("❌ 登录失败", error=login_err))
            return

        # 提取当前到期日期
        sb.sleep(3)
        dismiss_ad_overlay(sb)  # 广告可能延迟加载，再清一次
        try:
            page_source = sb.get_page_text() + "\n" + sb.get_page_source()
        except Exception:
            page_source = sb.get_page_source()
        current_expiry = get_expiry_from_dom(sb) or extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_selector = None
        countdown_text = None
        possible_selectors = [
            'type:button("Renew free plan")',
            'button:contains("Renew free plan")',
            '[class*="btn btn-primary btn-sm"]',
        ]

        for selector in possible_selectors:
            try:
                if sb.is_element_visible(selector):
                    button_text = sb.get_text(selector)
                    # "Renew in HH:MM:SS" / "Renewal cooldown HH:MM:SS" 都表示冷却中
                    match = re.search(r"(?:Renew in|Renewal cooldown)\s+(\d{1,2}:\d{2}:\d{2})", button_text, re.I)
                    if match:
                        countdown_text = match.group(1)
                        print(f"⏳ 续期冷却中, 未到续期时间: '{button_text}'")
                        break
                    elif "Renew" in button_text:
                        outer_renew_selector = selector
                        print(f"✅ 续期按钮可用: '{button_text}'")
                        break
            except Exception:
                pass

        # 点击外部续期按钮等待弹窗
        if outer_renew_selector:
            print("🔄 点击外部续期按钮，等待验证窗口...")
            try:
                sb.sleep(2)
                dismiss_ad_overlay(sb)  # 点击前再确认一次广告遮罩已关闭
                try:
                    sb.click(outer_renew_selector)
                except Exception as e1:
                    print(f"⚠️ 首次点击续期按钮失败（可能被广告拦截），清理后重试: {str(e1)[:120]}")
                    dismiss_ad_overlay(sb)
                    sb.sleep(1)
                    sb.click(outer_renew_selector)
                sb.sleep(15)  # 等待模态框加载
            except Exception as e:
                print(f"❌ 点击外部按钮失败: {e}")
                send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
                return

            # 处理弹窗中的 Turnstile
            turnstile_passed = True  # 未检测到 Turnstile 时视为无需验证
            if wait_turnstile_present(sb):
                turnstile_passed = handle_turnstile(sb)
                if not turnstile_passed:
                    print("❌ Turnstile 验证最终未通过，脚本退出")
                    send_telegram_message(format_notification("❌ 续期失败", error="Turnstile 验证未通过"))
                    return
            else:
                print("ℹ️ 未检测到 Turnstile")

            # 点击续期按钮
            print("⏳ 等待续期按钮可用并点击...")
            time.sleep(5)

            modal_button_clicked = False
            try:
                selector = 'div[role="dialog"] button.btn-primary'
                dismiss_ad_overlay(sb)
                sb.click(selector, timeout=8)
                modal_button_clicked = True
                print("✅ 已点击续期按钮")
            except Exception as e:
                print(f"续期按钮点击失败: {e}")

            sb.sleep(5)
            sb.refresh()
            print("⏳ 等待新的过期时间...")
            sb.wait_for_ready_state_complete()
            sb.sleep(3)
            dismiss_ad_overlay(sb)  # 刷新后也可能再次出现广告遮罩

            # 提取新的到期日期和倒计时
            try:
                new_page_text = sb.get_page_text() + "\n" + sb.get_page_source()
            except Exception:
                new_page_text = sb.get_page_source()
            new_expiry = get_expiry_from_dom(sb) or extract_expiry_date(new_page_text)
            new_match = re.search(r"(?:Renewal cooldown|Renew in)\s+(\d{1,2}:\d{2}:\d{2})", new_page_text)
            if new_match:
                new_countdown = new_match.group(1)
                print(f"✅ 续期成功！新的倒计时: {new_countdown}")
                if new_expiry:
                    print(f"📅 新的到期日期: {new_expiry}")
                send_telegram_message(
                    format_notification(
                        "✅ 续期成功",
                        extra=f"⏱️ 可续期时间: {format_countdown(new_countdown)}后",
                        expiry_date=new_expiry or "（未获取到）"
                    )
                )
            else:
                if new_expiry and new_expiry != current_expiry:
                    print(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
                    send_telegram_message(
                        format_notification(
                            "✅ 续期成功",
                            extra="到期日期已更新",
                            expiry_date=new_expiry
                        )
                    )
                else:
                    print("⚠️ 续期结果未知，到期日期未变化，请手动检查")
                    send_telegram_message(
                        format_notification(
                            "⚠️ 续期可能未成功",
                            extra="请登录后台检查",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )

        else:
            if countdown_text:
                friendly = format_countdown(countdown_text)
                print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                send_telegram_message(
                    format_notification(
                        "⏳ 未到续期时间",
                        extra=f"⏱️ 可续期时间: {friendly}后",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                send_telegram_message(
                    format_notification(
                        "ℹ️ 无需续期",
                        extra="当前状态未知，请手动检查",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )

        print("🏁 脚本执行完毕")

if __name__ == "__main__":
    main()
