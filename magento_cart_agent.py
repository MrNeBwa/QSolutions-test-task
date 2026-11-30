#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv
from playwright.async_api import async_playwright

logger = logging.getLogger("magento_cart_agent")

# текущий URL нужен, чтобы verify_magento_cart не читал корзину из старых вкладок
_CURRENT_CDP_URL: str | None = None
_CURRENT_URL: str | None = None
_CURRENT_REDIRECT_URLS: set[str] = set()

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_STEALTH_JS = r"""
(() => {
  try { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); } catch (e) {}
  try { Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] }); } catch (e) {}
  try {
    Object.defineProperty(navigator, 'plugins', {
      get: () => [{ name: 'Chrome PDF Plugin' }, { name: 'Chrome PDF Viewer' }],
    });
  } catch (e) {}
  try { if (!window.chrome) window.chrome = { runtime: {} }; } catch (e) {}
  try {
    const q = navigator.permissions && navigator.permissions.query;
    if (q) navigator.permissions.query = (p) =>
      p && p.name === 'notifications' ? Promise.resolve({ state: Notification.permission }) : q(p);
  } catch (e) {}
})();
"""

MAGE_CART_JS = r"""
(() => {
  let raw = null;
  try { raw = localStorage.getItem('mage-cache-storage'); } catch (e) {}
  if (raw == null) { try { raw = sessionStorage.getItem('mage-cache-storage'); } catch (e) {} }
  if (raw == null) return { found: false };
  try {
    const data = JSON.parse(raw);
    return { found: true, cart: (data && data.cart) ? data.cart : null };
  } catch (e) {
    return { found: true, parse_error: String(e), cart: null };
  }
})()
"""

SITE_SIGNALS_JS = r"""
(() => {
  const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 120000) : '';
  const low = html.toLowerCase();
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const metaGen = (document.querySelector('meta[name="generator"]')?.getAttribute('content') || '').toLowerCase();
  const lsKeys = (() => { try { return Object.keys(localStorage); } catch (e) { return []; } })();

  const cfSel = [
    '#challenge-form', '#challenge-running', '#challenge-stage', '#cf-challenge-running',
    'form[action*="__cf_chl"]', 'iframe[src*="challenges.cloudflare.com"]', '.cf-error-details', '#cf-wrapper',
  ].filter((s) => { try { return !!document.querySelector(s); } catch (e) { return false; } });

  const magento = [];
  if (lsKeys.includes('mage-cache-storage')) magento.push('ls:mage-cache-storage');
  if (typeof window.Magento !== 'undefined') magento.push('window.Magento');
  if (typeof window.checkoutConfig !== 'undefined') magento.push('window.checkoutConfig');
  if (typeof window.hyva !== 'undefined') magento.push('window.hyva');
  if (document.querySelector('script[type="text/x-magento-init"]')) magento.push('script:text/x-magento-init');
  if (html.includes('requirejs-config.js') || html.includes('requirejs/require')) magento.push('html:requirejs');
  if (/Magento_[A-Z][a-zA-Z]+/.test(html)) magento.push('html:Magento_');
  if (html.includes('mage/cookies') || html.includes('customer/section/load')) magento.push('html:mage/');

  const shopify = [];
  if (typeof window.Shopify !== 'undefined') shopify.push('window.Shopify');
  if (lsKeys.some((k) => k.startsWith('shopify:'))) shopify.push('ls:shopify:');
  if (document.querySelector('script[src*="cdn.shopify.com"], link[href*="cdn.shopify.com"]')) shopify.push('asset:cdn.shopify.com');
  if (low.includes('powered by shopify') || html.includes('Shopify.theme') || html.includes('/cart.js')) shopify.push('html:shopify');

  const woo = [];
  if (typeof window.wc_add_to_cart_params !== 'undefined' || typeof window.woocommerce_params !== 'undefined') woo.push('window.wc_params');
  if (document.body && /\bwoocommerce\b/i.test(document.body.className || '')) woo.push('body:woocommerce');
  if (low.includes('/wp-content/plugins/woocommerce') || low.includes('/wp-json/wc/')) woo.push('html:woocommerce_plugin');
  else if ((low.includes('/wp-content/') || low.includes('/wp-json/')) && low.includes('woocommerce')) woo.push('html:wp_woocommerce');

  const shopware = [];
  if (typeof window.shopware !== 'undefined') shopware.push('window.shopware');
  if (metaGen.includes('shopware')) shopware.push('meta:shopware');
  if (low.includes('bundles/storefront') || low.includes('shopware') || document.querySelector('[data-shopware-plugin], .cms-page.sw-cms')) shopware.push('html:shopware');

  const jtl = [];
  if (metaGen.includes('jtl')) jtl.push('meta:jtl');
  if (document.querySelector('[class*="jtl-"], [id*="jtl-"], input[name="jtl_token"]') || low.includes('jtl-shop') || low.includes('jtl_token')) jtl.push('dom:jtl-');

  const presta = [];
  if (typeof window.prestashop !== 'undefined') presta.push('window.prestashop');
  if (metaGen.includes('prestashop')) presta.push('meta:prestashop');

  const oxid = [];
  if (metaGen.includes('oxid') || low.includes('oxbasket') || low.includes('cl=basket')) oxid.push('html:oxid');

  return {
    url: location.href,
    title: document.title || '',
    body_len: bodyText.length,
    text_snippet: bodyText.slice(0, 1200),
    cf_selectors: cfSel,
    has_cf_challenge_script: !!(document.querySelector('script[src*="/cdn-cgi/challenge-platform/"]') || html.includes('window._cf_chl_opt') || html.includes('/cdn-cgi/challenge-platform/')),
    magento_markers: magento,
    shopify_markers: shopify,
    woocommerce_markers: woo,
    shopware_markers: shopware,
    jtl_markers: jtl,
    prestashop_markers: presta,
    oxid_markers: oxid,
  };
})()
"""

MULTI_PART_TLDS = {
    "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "org.au", "co.nz",
    "co.jp", "com.br", "co.at", "co.ch", "com.de", "com.es", "com.fr", "co.za", "com.pl",
}

PROVIDERS = {
    "deepseek": ("deepseek", "deepseek-flash", ("DEEPSEEK_API_KEY",)),
    "openai": ("openai", "gpt-4o", ("OPENAI_API_KEY",)),
    "anthropic": ("anthropic", "claude-sonnet-4-5", ("ANTHROPIC_API_KEY",)),
    "google": ("google", "gemini-2.5-flash", ("GOOGLE_API_KEY", "GEMINI_API_KEY")),
}


# === URLS & HOSTS ===


def normalize_url(url: str) -> str:
    url = url.strip()
    return url if "://" in url else "https://" + url


def load_urls(path: str | Path) -> list[str]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [normalize_url(line) for line in lines if line.strip() and not line.strip().startswith("#")]


def _host(url: str) -> str:
    if not url:
        return ""
    p = urlsplit(url if "://" in url else f"https://{url}")
    if p.scheme and p.scheme not in ("http", "https"):
        return ""
    h = (p.hostname or "").lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def hosts_match(page_url: str, target_url: str) -> bool:
    a, b = _host(page_url), _host(target_url)
    if not a or not b:
        return False
    if a == b:
        return True
    for h in (a, b):
        if h == "localhost" or ":" in h or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", h):
            return False
    if a.endswith("." + b) or b.endswith("." + a):
        return True

    def base(h: str) -> str:
        parts = h.split(".")
        n = 3 if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_TLDS else 2
        return ".".join(parts[-n:])

    return base(a) == base(b)


def _matches_current(page_url: str, target_url: str | None, extra_urls: set[str] | None = None) -> bool:
    if not target_url:
        return False
    return hosts_match(page_url, target_url) or bool(extra_urls and any(hosts_match(page_url, u) for u in extra_urls))


def domain_from_url(url: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", _host(normalize_url(url)) or "unknown")


def set_current_context(cdp_url: str | None, url: str | None, redirect_urls: set[str] | None = None):
    global _CURRENT_CDP_URL, _CURRENT_URL, _CURRENT_REDIRECT_URLS
    _CURRENT_CDP_URL = cdp_url
    _CURRENT_URL = url
    _CURRENT_REDIRECT_URLS = set(redirect_urls) if redirect_urls else set()


# === CART & DETECTION ===


def _num(val, as_int: bool = False):
    if val is None or isinstance(val, bool):
        return 0 if as_int else None
    try:
        n = float(str(val).strip().replace(",", "."))
        return int(n) if as_int else n
    except (TypeError, ValueError):
        return 0 if as_int else None


def parse_magento_cart(raw: dict | None, page_url: str | None = None) -> dict:
    empty = {"in_cart": False, "summary_count": 0, "items_count": 0, "subtotal": None, "skus": [], "found": False, "page_url": page_url}
    if not isinstance(raw, dict) or not raw.get("found"):
        return empty

    cart = raw.get("cart")
    if not isinstance(cart, dict):
        res = dict(empty, found=True)
        if raw.get("parse_error"):
            res["parse_error"] = str(raw["parse_error"])
        return res

    summary_count = _num(cart.get("summary_count"), as_int=True)
    items = cart.get("items") if isinstance(cart.get("items"), list) else []
    items_count = len(items) or _num(cart.get("items_count"), as_int=True)
    skus = [
        str(i.get("product_sku") or i.get("sku")).strip()
        for i in items
        if isinstance(i, dict) and (i.get("product_sku") or i.get("sku"))
    ]

    subtotal = _num(cart.get("subtotalAmount"))
    if subtotal is None:
        subtotal = _num(cart.get("subtotal_excl_tax"))
    if subtotal is None and cart.get("subtotal"):
        subtotal = re.sub(r"<[^>]+>", "", str(cart["subtotal"])).strip() or None

    return {
        "in_cart": bool(summary_count > 0 or items_count > 0),
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": subtotal,
        "skus": skus,
        "found": True,
        "page_url": page_url,
    }


def detect_cloudflare(
    signals: dict | None,
    cookies: list[dict] | None,
    http_responses: list[dict] | None,
    agent_text: str | None = None,
    cart: dict | None = None,
) -> tuple[bool, list[str]]:
    sig = signals or {}
    hard: list[str] = []
    soft: list[str] = []

    title = str(sig.get("title") or "").strip()
    title_low = title.lower()
    snippet_low = str(sig.get("text_snippet") or "").lower()
    body_len = int(sig.get("body_len") or 0)

    cf_titles = (
        "just a moment", "nur einen moment", "einen moment bitte", "un instant", "un momento",
        "een ogenblik", "attention required", "achtung erforderlich", "one more step",
        "checking your browser", "sicherheitsüberprüfung", "please wait... | cloudflare",
        "access denied |", "sorry, you have been blocked",
    )
    if any(t in title_low for t in cf_titles):
        hard.append(f"title:{title}")

    hard.extend(f"dom:{sel}" for sel in (sig.get("cf_selectors") or []))

    if sig.get("has_cf_challenge_script"):
        phrases = (
            "verify you are human", "checking if the site connection is secure",
            "enable javascript and cookies to continue", "just a moment", "nur einen moment",
            "sicherheitsüberprüfung", "cloudflare ray id", "ray id:", "attention required",
            "performance & security by cloudflare", "performance und sicherheit von cloudflare",
        )
        if body_len < 2500 or any(p in snippet_low for p in phrases):
            hard.append("dom:cf-challenge-platform")
        else:
            soft.append("dom:cf-challenge-script")

    ok_page = False
    for r in http_responses or []:
        st = int(r.get("status") or 0)
        srv = str(r.get("server") or "").lower()
        mit = str(r.get("cf_mitigated") or "").lower()
        is_cf = "cloudflare" in srv or bool(r.get("cf_ray")) or bool(mit)
        if is_cf:
            soft.append("header:server=cloudflare")
        if st in (403, 503, 429) and is_cf:
            hard.append(f"http_{st}_cloudflare")
        elif mit == "challenge":
            hard.append("header:cf-mitigated=challenge")
        elif 200 <= st < 300 and body_len > 2500:
            ok_page = True

    # обычный Cloudflare CDN (200 OK на живом магазине) не считаем блокировкой
    verified_cart = isinstance(cart, dict) and cart.get("in_cart") is True
    if (ok_page or verified_cart) and not any(m.startswith(("title:", "dom:")) for m in hard):
        hard = [m for m in hard if not m.startswith(("http_", "header:"))]

    cookie_names = {str(c.get("name") or "") for c in (cookies or []) if isinstance(c, dict)}
    for name in ("__cf_bm", "cf_clearance"):
        if name in cookie_names:
            soft.append(f"cookie:{name}")

    text_low = (agent_text or "").lower()
    explicit_none = bool(re.search(r'\bcloudflare["\']?\s*[:=]\s*["\']?none\b', text_low))
    reported_cf = (not explicit_none) and (
        bool(re.search(r'\bcloudflare["\']?\s*[:=]\s*["\']?blocked\b', text_low))
        or bool(re.search(r"(?<!\bno\s)(?<!\bnot\s)\b(blocked by cloudflare|cloudflare_blocked)\b", text_low))
    )
    if reported_cf and not hard and not verified_cart and (soft or (not title and body_len == 0)):
        hard.append("agent:cloudflare_blocked")

    return bool(hard), list(dict.fromkeys(hard + soft))


def detect_platform(
    signals: dict | None,
    cookies: list[dict] | None,
    cart: dict | None = None,
    agent_text: str | None = None,
) -> str:
    sig = signals or {}
    c_low = {str(c.get("name") or "").lower() for c in (cookies or []) if isinstance(c, dict)}

    scores = {
        "magento": (5 if isinstance(cart, dict) and cart.get("found") else 0)
        + len(sig.get("magento_markers") or []) * 2
        + (3 if c_low & {"mage-cache-sessid", "mage-messages"} else 0),
        "shopify": len(sig.get("shopify_markers") or []) * 2
        + (3 if c_low & {"_shopify_s", "_shopify_y", "_shopify_essential", "_shopify_cmp", "shopify_pay"} else 0),
        "woocommerce": len(sig.get("woocommerce_markers") or []) * 2
        + (3 if any(k == "woocommerce_cart_hash" or k.startswith("wp_woocommerce_session_") for k in c_low) else 0),
        "shopware": len(sig.get("shopware_markers") or []) * 2
        + (3 if c_low & {"sw-cache-hash", "sw-states", "sw-currency"} else 0),
        "jtl": len(sig.get("jtl_markers") or []) * 2 + (3 if "jtlshop" in c_low else 0),
        "prestashop": len(sig.get("prestashop_markers") or []) * 2
        + (3 if any(k.startswith("prestashop-") for k in c_low) else 0),
        "oxid": len(sig.get("oxid_markers") or []) * 2,
    }
    best, score = max(scores.items(), key=lambda kv: kv[1])
    if score > 0:
        return best

    if agent_text:
        m = re.search(r"\bplatform\s*[:=]\s*([a-zA-Z0-9_-]+)", agent_text, re.IGNORECASE)
        if m:
            rep = m.group(1).strip().lower()
            aliases = {"magento2": "magento", "wordpress": "woocommerce", "jtl-shop": "jtl"}
            rep = aliases.get(rep, rep)
            if rep not in ("unknown", "none", "other", "blocked", "cloudflare"):
                return rep
    return "unknown"


def score_checkout_page(page_url: str, target_url: str) -> int:
    if not page_url or not page_url.startswith(("http://", "https://")):
        return -1
    score = 100 if hosts_match(page_url, target_url) else 0
    parsed = urlsplit(page_url)
    path = parsed.path.lower().rstrip("/")
    tail = f"{path}#{parsed.fragment.lower()}" if parsed.fragment else path

    if re.search(r"/(checkout/cart|cart|warenkorb|basket|panier|carrello)$", path):
        return score + 15
    if any(k in tail for k in ("checkout", "onepage", "onestepcheckout", "firecheckout", "kasse", "cassa", "bestellen")):
        return score + 50 + (10 if any(s in tail for s in ("shipping", "address", "delivery", "versand", "onepage", "kasse")) else 0)
    return score + (5 if score > 0 else 0)


def determine_url_status(*, cloudflare: bool, platform: str, cart: dict, agent_status: str | None, error: str | None) -> str:
    if cloudflare:
        return "blocked_cloudflare"
    if cart.get("in_cart") is True:
        return "success"
    if platform not in ("magento", "unknown"):
        return "platform_mismatch"
    if agent_status == "timeout":
        return "timeout"
    if error or agent_status == "error":
        return "error"
    return "cart_not_verified"


# === BROWSER & CDP ===


def parse_proxy(proxy_url: str) -> dict[str, str]:
    p = urlsplit(proxy_url.strip())
    if not p.scheme or not p.hostname:
        raise ValueError(f"Invalid proxy URL: {proxy_url!r}")
    res = {"server": f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")}
    if p.username is not None:
        res["username"] = unquote(p.username)
    if p.password is not None:
        res["password"] = unquote(p.password)
    return res


def load_cookies_file(path: str | Path) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw["cookies"] if isinstance(raw, dict) and isinstance(raw.get("cookies"), list) else raw
    if not isinstance(items, list):
        raise ValueError(f"Cookies file {path} must contain a JSON list")

    ss_map = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None", "unspecified": "Lax"}
    out = []
    for item in items:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        c = {"name": str(item["name"]), "value": str(item.get("value", ""))}
        if item.get("url"):
            c["url"] = str(item["url"])
        else:
            if item.get("domain"):
                c["domain"] = str(item["domain"])
            c["path"] = str(item.get("path") or "/")
        exp = item.get("expires", item.get("expirationDate"))
        if isinstance(exp, (int, float)) and exp > 0:
            c["expires"] = float(exp)
        if "httpOnly" in item:
            c["httpOnly"] = bool(item["httpOnly"])
        if "secure" in item:
            c["secure"] = bool(item["secure"])
        ss = ss_map.get(str(item.get("sameSite", "")).strip().lower())
        if ss:
            c["sameSite"] = ss
        out.append(c)
    return out


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _probe_cdp(port: int) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=2.0) as r:
            if r.status == 200:
                data = json.loads(r.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                    return data
    except (OSError, urllib.error.URLError, ValueError):
        return None
    return None


async def wait_for_cdp(port: int, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = await asyncio.to_thread(_probe_cdp, port)
        if info:
            return info
        await asyncio.sleep(0.25)
    raise TimeoutError(f"CDP endpoint not ready on http://127.0.0.1:{port}/json/version")


async def launch_browser_context(
    *,
    cdp_port: int,
    profile_dir: str | Path | None = None,
    channel: str | None = None,
    executable_path: str | Path | None = None,
    headless: bool = False,
    proxy: str | None = None,
    user_agent: str | None = None,
    cookies_file: str | Path | None = None,
    stealth_js_path: str | Path | None = None,
    enable_stealth: bool = True,
    record_video_dir: str | Path | None = None,
    cdp_timeout: float = 20.0,
):
    temp_dir = None if profile_dir else Path(tempfile.mkdtemp(prefix="magento-agent-profile-"))
    data_dir = Path(profile_dir).expanduser().resolve() if profile_dir else temp_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    # без --remote-allow-origins=* новый Chromium режет подключение по CDP
    kwargs = {
        "headless": headless,
        "args": [
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ],
        "viewport": {"width": 1366, "height": 900},
        "user_agent": user_agent or DEFAULT_UA,
        "extra_http_headers": {"Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"},
    }
    if channel:
        kwargs["channel"] = channel
    if executable_path:
        kwargs["executable_path"] = str(executable_path)
    if proxy:
        kwargs["proxy"] = parse_proxy(proxy)
    if record_video_dir:
        Path(record_video_dir).mkdir(parents=True, exist_ok=True)
        kwargs["record_video_dir"] = str(record_video_dir)
        kwargs["record_video_size"] = {"width": 1366, "height": 900}

    pw = await async_playwright().start()
    context = None
    try:
        # user_data_dir обязателен первым аргументом
        context = await pw.chromium.launch_persistent_context(str(data_dir), **kwargs)
        if enable_stealth:
            script = Path(stealth_js_path).read_text(encoding="utf-8") if stealth_js_path else DEFAULT_STEALTH_JS
            await context.add_init_script(script)
        if cookies_file:
            cookies = load_cookies_file(cookies_file)
            if cookies:
                await context.add_cookies(cookies)
        await wait_for_cdp(cdp_port, timeout=cdp_timeout)
        return pw, context, temp_dir
    except Exception:
        await close_browser_context(pw, context, temp_dir)
        raise


async def close_browser_context(pw, context, temp_dir: Path | None):
    for obj, method in ((context, "close"), (pw, "stop")):
        if obj is not None:
            try:
                await getattr(obj, method)()
            except Exception:
                pass
    if temp_dir is not None:
        shutil.rmtree(temp_dir, ignore_errors=True)


# === CUSTOM TOOL & CDP INSPECTOR ===


def _cdp_pages(cdp_browser):
    return [p for ctx in cdp_browser.contexts for p in ctx.pages if not p.is_closed()]


async def read_magento_cart_over_cdp(cdp_url: str | None, target_url: str | None, extra_urls: set[str] | None = None) -> dict:
    if not cdp_url or not target_url:
        return parse_magento_cart(None)

    async with async_playwright() as pw:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            best_found = last_parsed = None
            for page in reversed(_cdp_pages(cdp_browser)):
                if not _matches_current(page.url, target_url, extra_urls):
                    continue
                try:
                    parsed = parse_magento_cart(await page.evaluate(MAGE_CART_JS), page_url=page.url)
                except Exception:
                    continue
                if parsed["in_cart"]:
                    return parsed
                best_found = best_found or (parsed if parsed["found"] else None)
                last_parsed = last_parsed or parsed
            return best_found or last_parsed or parse_magento_cart(None)
        finally:
            # отключаемся от CDP, сам браузер остаётся жить
            await cdp_browser.close()


async def verify_magento_cart_tool() -> str:
    cart = await read_magento_cart_over_cdp(_CURRENT_CDP_URL, _CURRENT_URL, _CURRENT_REDIRECT_URLS)
    return json.dumps(cart, ensure_ascii=False)


def build_tools():
    from browser_use import Tools

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
        "page's localStorage and reports whether an item is actually in the cart. Call this "
        "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
        "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
    )
    async def verify_magento_cart() -> str:
        return await verify_magento_cart_tool()

    return tools


async def inspect_site_over_cdp(
    cdp_url: str,
    target_url: str,
    http_responses: list[dict],
    agent_text: str | None = None,
    extra_urls: set[str] | None = None,
) -> dict:
    async with async_playwright() as pw:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            best_cart = parse_magento_cart(None)
            merged: dict = {}
            cookies: list[dict] = []

            for page in reversed(_cdp_pages(cdp_browser)):
                if not _matches_current(page.url, target_url, extra_urls):
                    continue
                try:
                    parsed = parse_magento_cart(await page.evaluate(MAGE_CART_JS), page_url=page.url)
                    if parsed["in_cart"] or (parsed["found"] and not best_cart["found"]):
                        best_cart = parsed
                except Exception:
                    pass
                try:
                    sig = await page.evaluate(SITE_SIGNALS_JS)
                    if isinstance(sig, dict):
                        if not merged:
                            merged = dict(sig)
                        else:
                            for k in ("cf_selectors", "magento_markers", "shopify_markers", "woocommerce_markers", "shopware_markers", "jtl_markers", "prestashop_markers", "oxid_markers"):
                                merged[k] = list(dict.fromkeys(list(merged.get(k) or []) + list(sig.get(k) or [])))
                            merged["has_cf_challenge_script"] = bool(merged.get("has_cf_challenge_script") or sig.get("has_cf_challenge_script"))
                except Exception:
                    pass
                try:
                    cookies.extend(await page.context.cookies([page.url]))
                except Exception:
                    pass

            matched_resp = [r for r in http_responses if _matches_current(str(r.get("url") or ""), target_url, extra_urls)]
            cf_blocked, cf_markers = detect_cloudflare(merged, cookies, matched_resp, agent_text=agent_text, cart=best_cart)
            platform = detect_platform(merged, cookies, cart=best_cart, agent_text=agent_text)
            return {"cart": best_cart, "platform": platform, "cloudflare": cf_blocked, "cloudflare_markers": cf_markers}
        finally:
            await cdp_browser.close()


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    screenshot_dir: str | Path,
    index: int,
    extra_urls: set[str] | None = None,
) -> str | None:
    out_dir = Path(screenshot_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{index:02d}_{domain_from_url(target_url)}.png"

    async with async_playwright() as pw:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            best_page, best_score = None, -1
            for page in _cdp_pages(cdp_browser):
                score = score_checkout_page(page.url, target_url)
                if score < 100 and extra_urls and any(hosts_match(page.url, u) for u in extra_urls):
                    score += 100
                if score >= best_score and score >= 0:
                    best_page, best_score = page, score
            if best_page is None:
                return None
            try:
                await best_page.bring_to_front()
                await best_page.wait_for_timeout(300)
            except Exception:
                pass
            await best_page.screenshot(path=str(out_path))
            return str(out_path)
        finally:
            await cdp_browser.close()


# === LLM & PROMPT ===


def resolve_llm_config(*, llm: str = "auto", model: str | None = None, api_key: str | None = None, env: dict[str, str] | None = None) -> tuple[str, str, str]:
    env_map = env if env is not None else os.environ
    provider = (llm or "auto").strip().lower()
    explicit_model = (model or "").strip() or None

    if provider == "auto":
        if explicit_model and ":" in explicit_model:
            pref = explicit_model.split(":", 1)[0].lower()
            provider = "google" if pref in ("google", "google-gla", "google-vertex") else pref
        else:
            provider = next(
                (name for name, (_, _, keys) in PROVIDERS.items() if any((env_map.get(k) or "").strip() for k in keys)),
                "deepseek" if api_key else "",
            )
            if not provider:
                raise ValueError("No API key found. Set DEEPSEEK_API_KEY in .env/env or pass --api-key.")

    if provider not in PROVIDERS:
        raise ValueError(f"Unsupported --llm provider: {provider!r}")

    # используем формат deepseek:<model> (pydantic-ai), иначе thinking mode валится на tool_choice
    prefix, default_model, keys = PROVIDERS[provider]
    model_str = explicit_model if (explicit_model and ":" in explicit_model) else f"{prefix}:{explicit_model or default_model}"
    if not ((api_key or "").strip() or any((env_map.get(k) or "").strip() for k in keys)):
        raise ValueError(f"Missing API key for '{provider}'. Set {keys[0]} or pass --api-key.")
    return provider, model_str, keys[0]


def build_task_prompt(url: str) -> str:
    return f"""Open {url} and complete this workflow cleanly (combine DOM checks into one JS call, avoid extra screenshots):

1. Detect & inspect: open {url}. Check Cloudflare block ("Just a moment...", "Nur einen Moment", "Attention Required", #challenge-form/#challenge-running, CAPTCHA, __cf_bm cookie, HTTP 403), shop platform (Magento vs Shopify/WooCommerce/Shopware/JTL/etc.), page type (homepage/category/product/other), and overlays.
   - If blocked by Cloudflare, stop immediately and finish with "BLOCKED BY CLOUDFLARE" and the marker seen (do not retry).
   - If NOT Magento, call `verify_magento_cart` once as a tool/function call (NOT as Python code), report `PLATFORM: <platform>` and finish immediately.

2. Overlays: dismiss cookie/consent banners (Usercentrics / CookieFirst / eRecht24 / etc., including shadow DOM), newsletter popups, age/region gates, chat widgets. Prefer "Accept all"/"Alle akzeptieren"/"Alles akzeptieren". Re-check after navigation. Report hard CAPTCHA or login wall as a blocker.

3. Add to cart: on a product page select required options (size/color/etc.) and click "Add to Cart"/"In den Warenkorb". From a homepage/category open a simple in-stock product first, then add it and wait ~2s.

4. Verify: call `verify_magento_cart` as a tool / function call, NOT as Python code. Proceed only after `in_cart: true` (if false on Magento, check overlays/options/stock or try another product and verify again).

5. Checkout: open cart and click "Proceed to Checkout"/"Zur Kasse"/"Checkout"/"Kasse" (use guest checkout if asked). Reach the delivery/shipping address form (email, name, street, ZIP, city, country, phone). Do NOT fill it and do NOT submit. Scroll it into view, leave the browser on that page, and finish.

End with:
PLATFORM: <magento|shopify|woocommerce|shopware|jtl|other>
CLOUDFLARE: <blocked|none>
PAGE_TYPE: <homepage|category|product|other>
IN_CART: <true|false>
CHECKOUT_URL: <url or none>
"""


# === ORCHESTRATION LOOP ===


async def process_url_list(*, urls: list[str], run_agent_fn, inspect_fn, screenshot_fn, stop_on_success: bool = False, output_path: str | Path | None = None) -> list[dict]:
    results = []
    for idx, url in enumerate(urls, start=1):
        logger.info("[%d/%d] %s", idx, len(urls), url)
        try:
            agent_info = await run_agent_fn(url)
        except Exception as exc:
            logger.exception("Agent failed on %s", url)
            agent_info = {"agent_status": "error", "agent_success": False, "final_result": None, "steps": 0, "duration_s": 0.0, "error": f"{type(exc).__name__}: {exc}"}

        final_result = agent_info.get("final_result")
        try:
            truth = await inspect_fn(url, final_result)
        except Exception:
            logger.exception("Inspection failed on %s", url)
            truth = {"platform": "unknown", "cloudflare": False, "cloudflare_markers": [], "cart": parse_magento_cart(None)}

        cart = truth.get("cart") or parse_magento_cart(None)
        platform = str(truth.get("platform") or "unknown")
        cloudflare = bool(truth.get("cloudflare"))
        status = determine_url_status(
            cloudflare=cloudflare, platform=platform, cart=cart,
            agent_status=agent_info.get("agent_status"), error=agent_info.get("error"),
        )

        screenshot = None
        if cart.get("in_cart") is True and not cloudflare:
            try:
                screenshot = await screenshot_fn(url, idx)
            except Exception as exc:
                logger.warning("Screenshot failed for %s: %s", url, exc)

        rec = {
            "url": url,
            "platform": platform,
            "cloudflare": cloudflare,
            "cloudflare_markers": list(truth.get("cloudflare_markers") or []),
            "status": status,
            "agent_success": agent_info.get("agent_success"),
            "agent_status": agent_info.get("agent_status"),
            "steps": agent_info.get("steps"),
            "duration_s": agent_info.get("duration_s"),
            "error": agent_info.get("error"),
            "final_result": final_result,
            "cart": cart,
            "screenshot": screenshot,
        }
        results.append(rec)
        logger.info("[%d/%d] %s -> %s (%s, cf=%s, in_cart=%s, shot=%s)", idx, len(urls), url, status, platform, cloudflare, cart.get("in_cart"), screenshot)

        if output_path:
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

        if stop_on_success and status == "success":
            break
    return results


async def run_batch(args: argparse.Namespace) -> list[dict]:
    from browser_use import Agent, Browser

    urls = load_urls(args.urls)
    if not urls:
        logger.warning("No URLs in %s", args.urls)
        return []

    provider, model_str, key_env = resolve_llm_config(llm=args.llm, model=args.model, api_key=args.api_key)
    if args.api_key:
        os.environ[key_env] = args.api_key
    logger.info("LLM=%s (%s), urls=%d", model_str, provider, len(urls))

    cdp_port = args.cdp_port if args.cdp_port and args.cdp_port > 0 else find_free_port()
    cdp_url = f"http://127.0.0.1:{cdp_port}"
    headless = args.headless if args.headless is not None else (
        sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    )

    pw = context = temp_dir = browser = None
    video_tmp = Path(tempfile.mkdtemp(prefix="magento-agent-video-")) if args.record_video else None
    responses: list[dict] = []
    prev_hosts: set[str] = set()

    def on_response(resp):
        try:
            req = resp.request
            if not req.is_navigation_request() or resp.frame is None or resp.frame != resp.frame.page.main_frame:
                return
            h = resp.headers
            responses.append({
                "url": resp.url, "host": _host(resp.url), "status": resp.status,
                "server": h.get("server", ""), "cf_ray": h.get("cf-ray", ""), "cf_mitigated": h.get("cf-mitigated", ""),
            })
            if _CURRENT_URL and req.redirected_from and hosts_match(req.redirected_from.url, _CURRENT_URL):
                dest = _host(resp.url)
                if dest and dest not in prev_hosts:
                    _CURRENT_REDIRECT_URLS.add(resp.url)
        except Exception:
            pass

    try:
        pw, context, temp_dir = await launch_browser_context(
            cdp_port=cdp_port, profile_dir=args.profile_dir, channel=args.channel,
            executable_path=args.executable_path, headless=headless, proxy=args.proxy,
            user_agent=args.user_agent, cookies_file=args.cookies,
            stealth_js_path=args.stealth_js, enable_stealth=not args.no_stealth,
            record_video_dir=video_tmp,
        )
        context.on("response", on_response)
        browser = Browser(cdp_url=cdp_url, keep_alive=True)
        tools = build_tools()

        async def run_one(url: str) -> dict:
            responses.clear()
            set_current_context(cdp_url, url)
            agent = Agent(task=build_task_prompt(url), llm=model_str, browser=browser, tools=tools, judge=args.judge)
            res = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
            return {
                "agent_status": res.status, "agent_success": res.success,
                "final_result": res.final_result(), "steps": res.steps,
                "duration_s": round(float(res.duration_s), 2), "error": res.error,
            }

        async def inspect_one(url: str, final_result: str | None) -> dict:
            truth = await inspect_site_over_cdp(cdp_url, url, list(responses), agent_text=final_result, extra_urls=set(_CURRENT_REDIRECT_URLS))
            prev_hosts.add(_host(url))
            prev_hosts.update(_host(u) for u in _CURRENT_REDIRECT_URLS)
            return truth

        async def shoot_one(url: str, idx: int) -> str | None:
            return await capture_checkout_screenshot(cdp_url, url, args.screenshot_dir, idx, extra_urls=set(_CURRENT_REDIRECT_URLS))

        results = await process_url_list(
            urls=urls, run_agent_fn=run_one, inspect_fn=inspect_one, screenshot_fn=shoot_one,
            stop_on_success=args.stop_on_success, output_path=args.output,
        )
        if video_tmp is not None:
            await asyncio.sleep(1.5)
        return results
    finally:
        set_current_context(None, None)
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                pass
        await close_browser_context(pw, context, temp_dir)
        if video_tmp is not None:
            try:
                webms = sorted(video_tmp.glob("*.webm"), key=lambda p: p.stat().st_size, reverse=True)
                if webms:
                    dest = Path(args.record_video)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(webms[0], dest)
                    logger.info("Saved video: %s", dest)
            finally:
                shutil.rmtree(video_tmp, ignore_errors=True)


# === CLI ===


def _env_bool(name: str, default: bool | None = None) -> bool | None:
    raw = os.environ.get(name, "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


def _env_num(name: str, cast, default):
    try:
        return cast(os.environ[name].strip())
    except (KeyError, ValueError):
        return default


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]

    # сначала подгружаем .env, чтобы дефолты argparse уже видели переменные окружения
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    pre_args, _ = pre.parse_known_args(raw_argv)

    env_file = pre_args.env_file or ".env"
    if pre_args.env_file:
        load_dotenv(env_file, override=True)
    elif Path(env_file).is_file():
        load_dotenv(env_file, override=False)

    p = argparse.ArgumentParser(description="AI browser agent for Magento cart & checkout form capture")
    p.add_argument("--env-file", default=env_file)
    p.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"))
    p.add_argument("--llm", choices=("auto", "deepseek", "openai", "anthropic", "google"), default=os.environ.get("MAGENTO_LLM", "auto"))
    p.add_argument("--model", default=os.environ.get("MAGENTO_MODEL") or None)
    p.add_argument("--api-key", default=os.environ.get("MAGENTO_API_KEY") or None)
    p.add_argument("--cdp-port", type=int, default=_env_num("MAGENTO_CDP_PORT", int, 0))
    p.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR") or None)
    p.add_argument("--channel", default=os.environ.get("MAGENTO_CHANNEL") or None)
    p.add_argument("--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH") or None)
    p.add_argument("--headless", action=argparse.BooleanOptionalAction, default=_env_bool("MAGENTO_HEADLESS", None))
    p.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY") or None)
    p.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT") or None)
    p.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES") or None)
    p.add_argument("--stealth-js", default=os.environ.get("MAGENTO_STEALTH_JS") or None)
    p.add_argument("--no-stealth", action="store_true", default=bool(_env_bool("MAGENTO_NO_STEALTH", False)))
    p.add_argument("--max-steps", type=int, default=_env_num("MAGENTO_MAX_STEPS", int, 30))
    p.add_argument("--timeout", type=float, default=_env_num("MAGENTO_TIMEOUT", float, 240.0))
    p.add_argument("--stop-on-success", action="store_true", default=bool(_env_bool("MAGENTO_STOP_ON_SUCCESS", False)))
    p.add_argument("--screenshot-dir", default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"))
    p.add_argument("--record-video", default=os.environ.get("MAGENTO_RECORD_VIDEO") or None)
    p.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", "magento_cart_results.json"))
    p.add_argument("--judge", action="store_true", default=bool(_env_bool("MAGENTO_JUDGE", False)))
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(raw_argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    try:
        results = asyncio.run(run_batch(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logger.error("%s", exc)
        return 1

    print("\n=== Summary ===")
    for r in results:
        cart = r.get("cart") or {}
        print(f"- {r['url']} | {r['status']} | {r['platform']} | cf={r['cloudflare']} | in_cart={cart.get('in_cart')} ({cart.get('summary_count')}) | {r.get('screenshot')}")
    print(f"Saved: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
