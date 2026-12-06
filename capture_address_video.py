#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor

import address_entry
import enrich_companies
import impressum
from impressum import CompanyStatus
import magento_cart_agent
import qscript
import video_client

logger = logging.getLogger("capture_address_video")

BASE_DIR = Path(__file__).resolve().parent
ADDR_COLS = ("postcode", "city", "street", "house_no")

DISMISS_OVERLAYS_JS = r"""
(() => {
  const acceptRe = /^(?:alle akzeptieren|alles akzeptieren|alle cookies akzeptieren|accept all|allow all|akzeptieren|zustimmen|einverstanden|verstanden)$/i;
  const isVis = (el) => {
    if (!el) return false;
    const s = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 4 && r.height > 4;
  };
  const scan = (root) => {
    for (const el of root.querySelectorAll('button, a, [role="button"]')) {
      const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (isVis(el) && acceptRe.test(t)) { el.click(); return t; }
    }
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { const r = scan(el.shadowRoot); if (r) return r; }
    }
    return null;
  };
  return scan(document);
})()
"""


# === Extension & profile ===


def resolve_extension_dir(path: str | Path) -> Path:
    p = Path(path).expanduser().resolve()
    if (p / "manifest.json").is_file():
        return p
    if p.is_dir():
        for child in sorted(p.iterdir()):
            if child.is_dir() and (child / "manifest.json").is_file():
                return child
    raise FileNotFoundError(f"manifest.json not found in {p}")


def _ext_id_from_url(url: str) -> str | None:
    m = re.match(r"^chrome-extension://([^/]+)/", str(url or ""))
    return m.group(1) if m else None


def verify_extension_loaded(context, page, ext_path: Path) -> str:
    # 1. MV3 service worker (if manifest declares background.service_worker)
    for sw in getattr(context, "service_workers", []) or []:
        ext_id = _ext_id_from_url(getattr(sw, "url", ""))
        if ext_id:
            logger.info("Extension loaded (service worker): chrome-extension://%s", ext_id)
            return ext_id

    try:
        manifest = json.loads((ext_path / "manifest.json").read_text(encoding="utf-8"))
        if isinstance(manifest.get("background"), dict) and manifest["background"].get("service_worker"):
            sw = context.wait_for_event("serviceworker", timeout=5000)
            ext_id = _ext_id_from_url(getattr(sw, "url", ""))
            if ext_id:
                logger.info("Extension loaded (service worker): chrome-extension://%s", ext_id)
                return ext_id
    except Exception:
        pass

    # 2. Content-script-only MV3 extension (qwfv 1.0.0 injects chrome-extension://<id>/css/*.css)
    if page is not None:
        hrefs = page.evaluate(
            "() => Array.from(document.querySelectorAll('link[rel=\"stylesheet\"]')).map(l => l.href)"
        )
        for href in hrefs or []:
            ext_id = _ext_id_from_url(href)
            if ext_id:
                logger.info("Extension loaded (content script): chrome-extension://%s", ext_id)
                return ext_id

    raise RuntimeError("QWFV Chrome extension did not load (check bundled Chromium, headless=False, --extension-dir)")


# === DB & Impressum fallback ===


def ensure_tables():
    enrich_companies.ensure_schema()
    conn = enrich_companies.connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS videos (
                    id SERIAL PRIMARY KEY,
                    company_name TEXT NOT NULL UNIQUE,
                    file_path TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    processed_video_url TEXT,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


def select_companies_without_video(company: str | None = None, limit: int | None = None) -> list[dict]:
    sql = (
        "SELECT c.* FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "AND NULLIF(BTRIM(v.video_url), '') IS NOT NULL "
        "WHERE v.company_name IS NULL"
    )
    params: list = []
    if company:
        sql += " AND c.company_name = %s"
        params.append(company)
    sql += " ORDER BY c.id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    conn = enrich_companies.connect_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def update_company_address(company_id: int, addr: dict, status: CompanyStatus | int | None = None):
    conn = enrich_companies.connect_db()
    try:
        with conn.cursor() as cur:
            if status is not None:
                cur.execute(
                    """
                    UPDATE companies
                    SET postcode = COALESCE(NULLIF(BTRIM(postcode), ''), %s),
                        city     = COALESCE(NULLIF(BTRIM(city), ''), %s),
                        street   = COALESCE(NULLIF(BTRIM(street), ''), %s),
                        house_no = COALESCE(NULLIF(BTRIM(house_no), ''), %s),
                        status   = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (addr.get("postcode"), addr.get("city"), addr.get("street"), addr.get("house_no"), int(status), company_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE companies
                    SET postcode = COALESCE(NULLIF(BTRIM(postcode), ''), %s),
                        city     = COALESCE(NULLIF(BTRIM(city), ''), %s),
                        street   = COALESCE(NULLIF(BTRIM(street), ''), %s),
                        house_no = COALESCE(NULLIF(BTRIM(house_no), ''), %s),
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (addr.get("postcode"), addr.get("city"), addr.get("street"), addr.get("house_no"), company_id),
                )
        conn.commit()
    finally:
        conn.close()


def ensure_address(row: dict, use_stub: bool = False) -> tuple[dict, str, str | None]:
    addr = {k: impressum._clean_str(row.get(k)) for k in ADDR_COLS}
    if all(addr.values()):
        return addr, "DB", None

    cid, name = row["id"], row["company_name"]
    home_url = impressum.normalize_url(row.get("web") or "")
    if not home_url:
        update_company_address(cid, addr, status=CompanyStatus.ADDRESS_INCOMPLETE)
        return addr, "Impressum", "Missing website URL"

    logger.info("[%s] Missing address columns -> running Impressum extraction", name)
    extracted = None
    imp_url = None
    try:
        final_home, home_html = impressum.fetch_page(home_url)
        imp_url = impressum.find_impressum_url(home_html, final_home)
        if imp_url:
            time.sleep(enrich_companies.REQUEST_DELAY)
            imp_url, imp_html = impressum.fetch_page(imp_url)
            opt_text = impressum.optimize_text(impressum.extract_visible_text(imp_html))
            extracted = impressum.extract_stub(opt_text) if use_stub else impressum.extract_with_deepseek(opt_text)
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        logger.warning("[%s] Impressum error: %s", name, exc)
        if isinstance(row.get("raw_json"), dict):
            extracted = row["raw_json"]
        else:
            update_company_address(cid, addr, status=CompanyStatus.ADDRESS_INCOMPLETE)
            return addr, "Impressum", str(exc)

    if isinstance(extracted, dict):
        parsed_status, fields = impressum.parse_extraction(extracted, name)
        if imp_url:
            enrich_companies.save_extraction(cid, parsed_status, imp_url, fields)
        postal = extracted.get("postal_address") if isinstance(extracted.get("postal_address"), dict) else {}
        for k in ADDR_COLS:
            if not addr[k]:
                addr[k] = impressum._clean_str(postal.get(k))

    if all(addr.values()):
        update_company_address(cid, addr, status=CompanyStatus.OK)
        logger.info("[%s] Address filled from Impressum: %s", name, addr)
        return addr, "Impressum", None

    update_company_address(cid, addr, status=CompanyStatus.ADDRESS_INCOMPLETE)
    return addr, "Impressum", "Address incomplete after Impressum extraction"


# === Magento cart -> checkout ===


def _dismiss_overlays(page):
    for _ in range(2):
        try:
            if not page.evaluate(DISMISS_OVERLAYS_JS):
                break
            time.sleep(0.7)
        except Exception:
            break


def _is_in_cart(page) -> bool:
    try:
        cart = magento_cart_agent.parse_magento_cart(page.evaluate(magento_cart_agent.MAGE_CART_JS), page.url)
        if cart.get("in_cart"):
            return True
    except Exception:
        pass
    try:
        cnt = page.evaluate(
            "() => parseInt((document.querySelector('.showcart .counter-number')?.textContent || '0').replace(/\\D/g, ''), 10) || 0"
        )
        return cnt > 0
    except Exception:
        return False


def _try_add_product(page) -> bool:
    for i in range(page.locator(".swatch-attribute").count()):
        opt = page.locator(".swatch-attribute").nth(i).locator(".swatch-option:not(.disabled):visible").first
        if opt.count() > 0:
            try:
                opt.click(timeout=2000)
                time.sleep(0.3)
            except Exception:
                pass

    btn = address_entry.first_visible(
        page,
        (
            "#product-addtocart-button",
            "button.action.primary.tocart",
            'button:has-text("In den Warenkorb")',
            'button:has-text("Add to Cart")',
        ),
    )
    if btn is None:
        return False
    btn.scroll_into_view_if_needed()
    btn.click(timeout=8000)
    for _ in range(10):
        if _is_in_cart(page):
            return True
        time.sleep(0.5)
    return False


def open_checkout_address_form(page, site_url: str, timeout_ms: int = 45000) -> str:
    url = impressum.normalize_url(site_url)
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    time.sleep(1.5)
    _dismiss_overlays(page)

    # Reuse Task 4 platform & Cloudflare detectors
    signals = page.evaluate(magento_cart_agent.SITE_SIGNALS_JS) or {}
    cookies = page.context.cookies([page.url])
    cf_blocked, cf_markers = magento_cart_agent.detect_cloudflare(signals, cookies, [])
    if cf_blocked:
        raise RuntimeError(f"Blocked by Cloudflare: {cf_markers}")
    platform = magento_cart_agent.detect_platform(signals, cookies)
    if platform not in ("magento", "unknown"):
        raise RuntimeError(f"Non-Magento store: {platform}")

    if not _is_in_cart(page):
        links = page.evaluate(
            """() => [...new Set(Array.from(document.querySelectorAll('a.product-item-link, .product-item a[href]'))
                .map(a => a.href).filter(h => h && !h.startsWith('javascript:') && !h.endsWith('#')))]"""
        )
        added = False
        for prod_url in (links or [])[:5]:
            if not magento_cart_agent.hosts_match(prod_url, page.url):
                continue
            page.goto(prod_url, wait_until="domcontentloaded", timeout=timeout_ms)
            time.sleep(1.0)
            _dismiss_overlays(page)
            if _try_add_product(page):
                added = True
                break
        if not added and not _try_add_product(page):
            raise RuntimeError("Failed to add a product to the cart")

    origin = f"{urlsplit(page.url).scheme}://{urlsplit(page.url).netloc}"
    page.goto(urljoin(origin, "/checkout/#shipping"), wait_until="domcontentloaded", timeout=timeout_ms)
    time.sleep(1.5)
    _dismiss_overlays(page)

    guest = address_entry.first_visible(page, ('button:has-text("Als Gast")', 'button:has-text("Continue as Guest")'))
    if guest is not None:
        guest.click(timeout=4000)
        time.sleep(1.0)

    page.locator('form.form-shipping-address input[name="postcode"], input[name="postcode"]').first.wait_for(
        state="visible", timeout=min(25000, timeout_ms)
    )
    time.sleep(1.5)
    page.evaluate(
        "() => document.querySelector('form.form-shipping-address select[name=\"country_id\"], input[name=\"postcode\"]')?.scrollIntoView({block: 'center'})"
    )
    time.sleep(0.4)
    return page.url


# === Recording, upload & main loop ===


def process_company(row: dict, context, ext_path: Path, args: argparse.Namespace) -> dict:
    cid, name, web = row["id"], row["company_name"], row.get("web") or ""
    res = {
        "company_name": name,
        "web": web,
        "status": "error",
        "video_path": None,
        "video_url": None,
        "address_source": None,
        "country": "Deutschland",
        "city_autofilled": False,
        "street_suggested": False,
        "error": None,
    }

    addr, src, err = ensure_address(row, use_stub=enrich_companies.is_stub_mode(args.stub))
    res["address_source"] = src
    if err:
        res["status"] = "address_incomplete"
        res["error"] = err
        return res

    page = context.new_page()
    try:
        checkout_url = open_checkout_address_form(page, web, timeout_ms=int(args.timeout * 1000))
        verify_extension_loaded(context, page, ext_path)

        video_dir = Path(args.video_dir).expanduser().resolve()
        video_dir.mkdir(parents=True, exist_ok=True)
        video_path = video_dir / f"{qscript._safe_filename(name)}_address.webm"
        if video_path.exists():
            video_path.unlink()

        page.screencast.show_actions(cursor="pointer", duration=600)
        page.screencast.start(path=str(video_path), size={"width": args.width, "height": args.height})
        try:
            scenario = address_entry.run_address_entry(
                page,
                postcode=addr["postcode"],
                city=addr["city"],
                street=addr["street"],
                house_no=addr["house_no"],
            )
        finally:
            page.screencast.stop()
            try:
                page.screencast.hide_actions()
            except Exception:
                pass

        rel_video = os.path.relpath(video_path, Path.cwd()) if video_path.is_relative_to(Path.cwd()) else str(video_path)
        res.update(
            status="ok",
            video_path=rel_video,
            checkout_url=checkout_url,
            country=scenario["country"],
            city_autofilled=scenario["city_autofilled"],
            street_suggested=scenario["street_suggested"],
        )
        if not args.no_upload:
            res["video_url"] = video_client.UploadVideo(args.server, str(video_path), name)
            logger.info("[%s] Uploaded -> %s", name, res["video_url"])

        update_company_address(cid, addr, status=CompanyStatus.OK)
        return res
    except Exception as exc:
        logger.error("[%s] %s", name, exc)
        res["error"] = f"{type(exc).__name__}: {exc}"
        return res
    finally:
        page.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(argv) if argv is not None else sys.argv[1:]
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    pre_args, _ = pre.parse_known_args(raw)

    env_file = pre_args.env_file or ".env"
    if pre_args.env_file:
        load_dotenv(env_file, override=True)
    elif Path(env_file).is_file():
        load_dotenv(env_file, override=False)

    p = argparse.ArgumentParser(description="Record Magento checkout address entry with the QWFV extension.")
    p.add_argument("--env-file", default=env_file)
    p.add_argument("--company", default=os.environ.get("QWFV_COMPANY") or None)
    p.add_argument("--limit", type=int, default=int(os.environ["QWFV_LIMIT"]) if os.environ.get("QWFV_LIMIT") else None)
    p.add_argument("--extension-dir", default=os.environ.get("QWFV_EXTENSION_DIR", str(BASE_DIR / "extensions" / "qwfv-integration-chrome-extension-1.0.0")))
    p.add_argument("--profile-dir", default=os.environ.get("QWFV_PROFILE_DIR", str(BASE_DIR / ".chrome-profile")))
    p.add_argument("--clean-profile", action="store_true")
    p.add_argument("--server", default=os.environ.get("QWFV_SERVER", "http://127.0.0.1:8000"))
    p.add_argument("--video-dir", default=os.environ.get("QWFV_VIDEO_DIR", str(BASE_DIR / "video")))
    p.add_argument("--width", type=int, default=int(os.environ.get("QWFV_WIDTH", 1280)))
    p.add_argument("--height", type=int, default=int(os.environ.get("QWFV_HEIGHT", 720)))
    p.add_argument("--timeout", type=float, default=float(os.environ.get("QWFV_TIMEOUT", 45)))
    p.add_argument("--stop-on-first", action="store_true", default=os.environ.get("QWFV_STOP_ON_FIRST", "").lower() in ("1", "true", "yes"))
    p.add_argument("--output", default=os.environ.get("QWFV_OUTPUT", "address_video_results.json"))
    p.add_argument("--stub", action="store_true")
    p.add_argument("--no-upload", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(raw)


def main(argv: list[str] | None = None) -> int:
    from playwright.sync_api import sync_playwright

    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    ext_path = resolve_extension_dir(args.extension_dir)
    profile_dir = Path(args.profile_dir).expanduser().resolve()
    if args.clean_profile and profile_dir.exists():
        shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    ensure_tables()
    rows = select_companies_without_video(company=args.company, limit=args.limit)
    logger.info("Selected %d company row(s) without video", len(rows))

    results: list[dict] = []
    if rows:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
                args=[
                    f"--disable-extensions-except={ext_path}",
                    f"--load-extension={ext_path}",
                    "--disable-blink-features=AutomationControlled",
                ],
                viewport={"width": args.width, "height": args.height},
            )
            try:
                for row in rows:
                    rec = process_company(row, context, ext_path, args)
                    results.append(rec)
                    Path(args.output).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
                    if args.stop_on_first and rec["status"] == "ok":
                        break
            finally:
                context.close()
    else:
        Path(args.output).write_text("[]", encoding="utf-8")

    for r in results:
        print(f"- {r['company_name']} | {r['status']} | src={r['address_source']} | city_autofilled={r['city_autofilled']} | street_suggested={r['street_suggested']} | {r['video_url'] or r['error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
