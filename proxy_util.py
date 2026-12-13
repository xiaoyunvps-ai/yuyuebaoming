"""代理 IP 解析与连通性检查（单窗口单 IP）。

支持市面上常见代理商家格式（每行一个）：
  ip:port                       白名单无认证
  user:pass@ip:port             账密前置（最常见）
  ip:port:user:pass             账密后置冒号分隔
  ip:port,user,pass             账密后置逗号分隔
  http(s)/socks5://ip:port      带协议，可带账密
空行与 # 开头注释忽略；重复代理自动去重，确保一人一 IP。
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

# 出口 IP 探测站点（多地可用，任一成功即判定该代理可用）
TEST_URLS = [
    "https://myip.ipip.net",
    "https://api.ipify.org",
    "https://httpbin.org/ip",
]

IP_RE = re.compile(r"(\d{1,3}\.){3}\d{1,3}")


def parse_proxy_line(line: str) -> dict | None:
    """把一行文本解析成 Playwright 可用的 proxy 字典；无法解析返回 None。

    支持市面上常见代理商家（快代理/站大爷/芝麻代理/IPIPGO 等）的导出格式：
      1) ip:port                          白名单无认证
      2) user:pass@ip:port                账密前置（最常见）
      3) ip:port:user:pass                账密后置（冒号分隔）
      4) ip:port,user,pass                账密后置（逗号分隔）
      5) http://ip:port                   带协议无认证
      6) http://user:pass@ip:port         带协议+账密
      7) https://... / socks5://...       其它协议，同样支持上面的账密写法
    端口必须是 1-65535 的数字；IPv4/IPv6/域名主机均可。
    """
    s = (line or "").strip()
    if not s or s.startswith("#"):
        return None

    scheme = "http"
    username = password = None
    rest = s

    # 形如 http://... / socks5://...（含账密）
    if "://" in s:
        # 非标准 scheme（如 HTTP://）先归一，避免 urlparse 误判
        p = urlparse(s)
        if not p.hostname:
            return None
        scheme = (p.scheme or "http").lower()
        host = p.hostname
        port = p.port
        username, password = p.username, p.password
        if not port:
            return None
    else:
        # 账密前置：user:pass@ip:port
        if "@" in s:
            auth, rest = s.rsplit("@", 1)
            if ":" in auth:
                username, password = auth.split(":", 1)
            else:
                username = auth  # 少见：只有用户名
        # 账密后置逗号：ip:port,user,pass
        if "," in rest:
            parts = [x.strip() for x in rest.split(",")]
            hostport = parts[0]
            if len(parts) >= 3:
                username, password = parts[1], parts[2]
            elif len(parts) == 2:
                username = parts[1]
            if ":" not in hostport:
                return None
            host, port = hostport.rsplit(":", 1)
        else:
            parts = rest.split(":")
            if len(parts) == 2:            # ip:port
                host, port = parts
            elif len(parts) == 4:          # ip:port:user:pass
                host, port, username, password = parts
            else:
                return None

    if not host or not port:
        return None
    try:
        port = int(port)
        if not (1 <= port <= 65535):
            return None
    except (TypeError, ValueError):
        return None

    proxy = {"server": f"{scheme}://{host}:{port}"}
    if username and password:
        proxy["username"] = username
        proxy["password"] = password
    return proxy


def parse_proxies(text: str) -> tuple[list[dict], list[str]]:
    """解析整个文本框：返回 (去重后的代理列表, 格式错误行说明)。"""
    proxies: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for no, line in enumerate((text or "").splitlines(), start=1):
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        proxy = parse_proxy_line(raw)
        if proxy is None:
            errors.append(f"第 {no} 行格式无法识别：{raw[:40]}")
            continue
        key = proxy["server"]
        if key in seen:                # 去重：两人绝不用同一个出口
            errors.append(f"第 {no} 行与前面重复，已忽略：{raw[:40]}")
            continue
        seen.add(key)
        proxies.append(proxy)
    return proxies, errors


def check_proxies(proxies: list[dict], on_result=None, timeout_ms: int = 9000):
    """逐个检查代理出口 IP。返回 [(proxy, ip_or_error, ok), ...]。

    on_result(proxy, ip_or_error, ok) 可选回调，用于界面实时显示每个代理的检查结果。
    """
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for proxy in proxies:
                ctx = None
                ip = ""
                ok = False
                try:
                    ctx = browser.new_context(proxy=proxy)
                    page = ctx.new_page()
                    for url in TEST_URLS:
                        try:
                            page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                            body = page.locator("body").inner_text(timeout=2500)
                            m = IP_RE.search(body or "")
                            if m:
                                ip = m.group(0)
                                ok = True
                                break
                        except Exception:
                            continue
                    if not ok:
                        ip = "无法获取出口 IP（代理可能不通）"
                except Exception as e:
                    ip = f"{type(e).__name__}: {str(e)[:70]}"
                finally:
                    if ctx is not None:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                results.append((proxy, ip, ok))
                if on_result is not None:
                    try:
                        on_result(proxy, ip, ok)
                    except Exception:
                        pass
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return results
