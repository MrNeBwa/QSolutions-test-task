import asyncio
import http.server
import json
import threading
from pathlib import Path

import pytest

import magento_cart_agent as mod


def test_urls_and_hosts(tmp_path):
    assert mod.normalize_url("raumluft-shop.de") == "https://raumluft-shop.de"
    assert mod.normalize_url("  rupp-onlineshop.de/cat ") == "https://rupp-onlineshop.de/cat"
    assert mod.normalize_url("http://shop.de") == "http://shop.de"

    f = tmp_path / "urls.txt"
    f.write_text("\n# comment\nrupp-onlineshop.de\n\nhttps://samenfest.de/shop\n", encoding="utf-8")
    assert mod.load_urls(f) == ["https://rupp-onlineshop.de", "https://samenfest.de/shop"]

    assert mod.hosts_match("https://www.shop.de/checkout", "https://shop.de") is True
    assert mod.hosts_match("https://checkout.shop.de/", "https://shop.de") is True
    assert mod.hosts_match("https://checkout.shop.co.uk/", "https://www.shop.co.uk/") is True
    assert mod.hosts_match("https://evil-shop.de/", "https://shop.de") is False
    assert mod.hosts_match("https://samenfest.de/", "https://rupp-onlineshop.de") is False
    assert mod.hosts_match("about:blank", "https://shop.de") is False
    assert mod.hosts_match("http://localhost:8000/", "http://127.0.0.1:8000/") is False
    assert mod.domain_from_url("https://www.rupp-onlineshop.de/checkout/") == "rupp-onlineshop.de"


def test_parse_magento_cart():
    raw = {
        "found": True,
        "cart": {
            "summary_count": 2,
            "subtotalAmount": "39.98",
            "items": [{"product_sku": "SKU-1"}, {"sku": "SKU-2"}],
        },
    }
    parsed = mod.parse_magento_cart(raw, page_url="https://shop.de/checkout/")
    assert parsed["in_cart"] is True
    assert parsed["summary_count"] == 2
    assert parsed["items_count"] == 2
    assert parsed["subtotal"] == pytest.approx(39.98)
    assert parsed["skus"] == ["SKU-1", "SKU-2"]

    only_items = mod.parse_magento_cart({"found": True, "cart": {"summary_count": 0, "items": [{"sku": "A1"}]}})
    assert only_items["in_cart"] is True

    missing = mod.parse_magento_cart({"found": False})
    assert missing["found"] is False and missing["in_cart"] is False and missing["skus"] == []

    empty = mod.parse_magento_cart({"found": True, "cart": {"summary_count": 0, "items": []}})
    assert empty["found"] is True and empty["in_cart"] is False


def test_cloudflare_detection():
    blocked, markers = mod.detect_cloudflare(
        {"title": "Just a moment...", "cf_selectors": ["#challenge-running"], "has_cf_challenge_script": True, "body_len": 150},
        [{"name": "__cf_bm"}],
        [{"status": 403, "server": "cloudflare", "cf_ray": "abc", "cf_mitigated": "challenge"}],
    )
    assert blocked is True
    assert any("Just a moment" in m for m in markers)
    assert any("403" in m for m in markers)
    assert "cookie:__cf_bm" in markers

    blocked_de, markers_de = mod.detect_cloudflare({"title": "Nur einen Moment…", "body_len": 200}, [], [])
    assert blocked_de is True
    assert any("Nur einen Moment" in m for m in markers_de)

    shopify_cdn, _ = mod.detect_cloudflare(
        {"title": "Shop", "cf_selectors": [], "has_cf_challenge_script": False, "body_len": 30000},
        [{"name": "_shopify_essential"}, {"name": "__cf_bm"}],
        [{"status": 200, "server": "cloudflare", "cf_ray": "xyz", "cf_mitigated": ""}],
    )
    assert shopify_cdn is False

    negated, markers_neg = mod.detect_cloudflare(
        {"title": "Kasse", "cf_selectors": [], "has_cf_challenge_script": False, "body_len": 800},
        [{"name": "PHPSESSID"}],
        [{"status": 200, "server": "nginx", "cf_ray": "", "cf_mitigated": ""}],
        agent_text="No Cloudflare challenge markers.\nCLOUDFLARE: none\nIN_CART: true",
    )
    assert negated is False and markers_neg == []

    passed_chl, _ = mod.detect_cloudflare(
        {"title": "Storefront", "cf_selectors": [], "has_cf_challenge_script": False, "body_len": 20000},
        [{"name": "cf_clearance"}],
        [
            {"status": 403, "server": "cloudflare", "cf_ray": "a", "cf_mitigated": "challenge"},
            {"status": 200, "server": "cloudflare", "cf_ray": "b", "cf_mitigated": ""},
        ],
    )
    assert passed_chl is False


def test_platform_detection():
    assert mod.detect_platform({"magento_markers": ["script:text/x-magento-init"]}, []) == "magento"
    assert mod.detect_platform({"magento_markers": ["window.hyva"]}, [{"name": "mage-cache-sessid"}]) == "magento"
    assert mod.detect_platform({"shopify_markers": ["window.Shopify"]}, [{"name": "_shopify_essential"}]) == "shopify"
    assert mod.detect_platform({"woocommerce_markers": ["html:wp_woocommerce"]}, []) == "woocommerce"
    assert mod.detect_platform({"shopware_markers": ["window.shopware"]}, [{"name": "sw-cache-hash"}]) == "shopware"
    assert mod.detect_platform({"jtl_markers": ["dom:jtl-"]}, [{"name": "JTLSHOP"}]) == "jtl"
    assert mod.detect_platform({}, [], agent_text="PLATFORM: shopify") == "shopify"


def test_checkout_page_scoring():
    target = "https://rupp-onlineshop.de"
    stale = mod.score_checkout_page("https://other.de/checkout/#shipping", target)
    home = mod.score_checkout_page("https://rupp-onlineshop.de/", target)
    cart = mod.score_checkout_page("https://rupp-onlineshop.de/checkout/cart/", target)
    checkout = mod.score_checkout_page("https://rupp-onlineshop.de/checkout/#shipping", target)
    kasse = mod.score_checkout_page("https://www.rupp-onlineshop.de/kasse/", target)

    assert checkout > cart > home > stale
    assert kasse > cart
    assert mod.score_checkout_page("about:blank", target) < 0


def test_proxy_and_cookies(tmp_path):
    assert mod.parse_proxy("http://user:pass@proxy.local:8080") == {
        "server": "http://proxy.local:8080",
        "username": "user",
        "password": "pass",
    }
    assert mod.parse_proxy("socks5://127.0.0.1:1080") == {"server": "socks5://127.0.0.1:1080"}

    cf = tmp_path / "cookies.json"
    cf.write_text(json.dumps([{
        "name": "sid", "value": "123", "domain": ".shop.de", "path": "/",
        "expirationDate": 1893456000.5, "sameSite": "no_restriction", "secure": True,
    }]), encoding="utf-8")
    loaded = mod.load_cookies_file(cf)
    assert loaded[0]["expires"] == 1893456000.5
    assert loaded[0]["sameSite"] == "None"
    assert "expirationDate" not in loaded[0]


def test_llm_config_and_env_preparse(tmp_path, monkeypatch):
    prov, model_str, key_env = mod.resolve_llm_config(
        llm="auto", model=None, api_key=None,
        env={"DEEPSEEK_API_KEY": "test-key", "DEEPSEEK_MODEL": "deepseek-chat"},
    )
    assert (prov, model_str, key_env) == ("deepseek", "deepseek:deepseek-flash", "DEEPSEEK_API_KEY")

    assert mod.resolve_llm_config(llm="deepseek", model="deepseek-v4-pro", api_key="k", env={})[1] == "deepseek:deepseek-v4-pro"
    assert mod.resolve_llm_config(llm="auto", env={"OPENAI_API_KEY": "k"})[0] == "openai"
    assert mod.resolve_llm_config(llm="google", env={"GOOGLE_API_KEY": "k"})[1] == "google:gemini-2.5-flash"

    monkeypatch.delenv("MAGENTO_MAX_STEPS", raising=False)
    monkeypatch.delenv("MAGENTO_CDP_PORT", raising=False)
    monkeypatch.delenv("MAGENTO_CHANNEL", raising=False)
    env_file = tmp_path / "test.env"
    env_file.write_text("MAGENTO_MAX_STEPS=42\nMAGENTO_CDP_PORT=9333\nMAGENTO_CHANNEL=chrome\n", encoding="utf-8")
    args = mod.parse_args(["--env-file", str(env_file), "--urls", "urls.txt"])
    assert (args.max_steps, args.cdp_port, args.channel) == (42, 9333, "chrome")


def test_prompt_and_status_rules():
    prompt = mod.build_task_prompt("https://shop.de")
    for token in ("https://shop.de", "Cloudflare", "Alle akzeptieren", "verify_magento_cart", "NOT as Python code"):
        assert token in prompt

    assert mod.determine_url_status(cloudflare=True, platform="unknown", cart={"in_cart": False}, agent_status="completed", error=None) == "blocked_cloudflare"
    assert mod.determine_url_status(cloudflare=False, platform="magento", cart={"in_cart": True}, agent_status="completed", error=None) == "success"
    assert mod.determine_url_status(cloudflare=False, platform="shopify", cart={"in_cart": False}, agent_status="completed", error=None) == "platform_mismatch"
    assert mod.determine_url_status(cloudflare=False, platform="magento", cart={"in_cart": False}, agent_status="completed", error=None) == "cart_not_verified"


def test_orchestration_loop_and_stop_on_success(tmp_path):
    urls = ["https://cf.de", "https://shopify.de", "https://m1.de", "https://m2.de"]
    seen = []

    async def fake_agent(url):
        seen.append(url)
        return {"agent_status": "completed", "agent_success": True, "final_result": url, "steps": 2, "duration_s": 1.0, "error": None}

    async def fake_inspect(url, _text):
        if "cf.de" in url:
            return {"platform": "unknown", "cloudflare": True, "cloudflare_markers": ["http_403_cloudflare"], "cart": mod.parse_magento_cart(None)}
        if "shopify.de" in url:
            return {"platform": "shopify", "cloudflare": False, "cloudflare_markers": [], "cart": mod.parse_magento_cart(None)}
        return {"platform": "magento", "cloudflare": False, "cloudflare_markers": [], "cart": {"in_cart": True, "summary_count": 1, "items_count": 1, "subtotal": 10.0, "skus": ["S1"], "found": True}}

    async def fake_shot(url, idx):
        return str(tmp_path / f"{idx:02d}_{mod.domain_from_url(url)}.png")

    all_res = asyncio.run(mod.process_url_list(urls=urls, run_agent_fn=fake_agent, inspect_fn=fake_inspect, screenshot_fn=fake_shot, stop_on_success=False))
    assert [r["status"] for r in all_res] == ["blocked_cloudflare", "platform_mismatch", "success", "success"]
    assert all_res[0]["screenshot"] is None and all_res[1]["screenshot"] is None
    assert all_res[2]["screenshot"] is not None and all_res[3]["screenshot"] is not None

    seen.clear()
    stop_res = asyncio.run(mod.process_url_list(urls=urls, run_agent_fn=fake_agent, inspect_fn=fake_inspect, screenshot_fn=fake_shot, stop_on_success=True))
    assert len(stop_res) == 3 and seen == urls[:3]


def test_cdp_bridge_tool_scoping_and_screenshot(tmp_path):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/checkout"):
                html = (
                    "<html><head><title>Checkout</title></head><body><h1>Shipping</h1>"
                    "<form><input name='email'/><input name='street'/></form>"
                    "<script>localStorage.setItem('mage-cache-storage', JSON.stringify("
                    "{cart:{summary_count:2,subtotalAmount:24.5,items:[{product_sku:'TEST-SKU'}]}}));</script>"
                    "</body></html>"
                )
            else:
                html = "<html><body><script>window.Shopify={};</script><h1>Shopify</h1></body></html>"
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def run():
        cdp_port = mod.find_free_port()
        pw, ctx, temp_dir = await mod.launch_browser_context(cdp_port=cdp_port, headless=True)
        try:
            cdp_url = f"http://127.0.0.1:{cdp_port}"
            p1 = await ctx.new_page()
            await p1.goto(f"http://127.0.0.1:{port}/checkout/#shipping", wait_until="load")
            p2 = await ctx.new_page()
            await p2.goto(f"http://localhost:{port}/", wait_until="load")

            tools = mod.build_tools()
            assert any(t.name == "verify_magento_cart" for t in tools.functions)

            mod.set_current_context(cdp_url, f"http://127.0.0.1:{port}/")
            res1 = json.loads(await mod.verify_magento_cart_tool())
            assert res1["in_cart"] is True and res1["summary_count"] == 2 and res1["skus"] == ["TEST-SKU"]

            mod.set_current_context(cdp_url, f"http://localhost:{port}/")
            res2 = json.loads(await mod.verify_magento_cart_tool())
            assert res2["in_cart"] is False and res2["found"] is False

            shot = await mod.capture_checkout_screenshot(cdp_url, f"http://127.0.0.1:{port}/", tmp_path / "shots", 1)
            assert shot and Path(shot).stat().st_size > 1000
            assert len(ctx.pages) >= 2
        finally:
            mod.set_current_context(None, None)
            await mod.close_browser_context(pw, ctx, temp_dir)

    try:
        asyncio.run(run())
    finally:
        srv.shutdown()
        srv.server_close()
