from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

import address_entry
import capture_address_video
import enrich_companies
import impressum
from impressum import CompanyStatus

MOCK_FORM_HTML = """<!doctype html><html><body>
  <form class="form-shipping-address" onsubmit="window.__submitted = true; return false;">
    <input id="email" name="username" type="email">
    <select id="country" name="country_id">
      <option value="AT">Österreich</option>
      <option value="DE">Deutschland</option>
    </select>
    <input id="pc" name="postcode">
    <input id="city" name="city">
    <input id="street" name="street[0]">
    <div class="field"><label for="st1">Adresszusatz</label><input id="st1" name="street[1]"></div>
    <button type="submit">Bestellen</button>
  </form>
  <div class="q-autocomplete-suggestions" style="display:none;"><div class="q-autocomplete-container">
    <div class="q-autocomplete-suggestion" val="Am Mittelhafen">Am Mittelhafen</div>
  </div></div>
  <div class="q-autocomplete-suggestions" id="sugg" style="display:none;"><div class="q-autocomplete-container" id="list"></div></div>
  <script>
    window.__submitted = false; window.__clicks = [];
    const pc = document.getElementById('pc'), city = document.getElementById('city'), st = document.getElementById('street');
    const sugg = document.getElementById('sugg'), list = document.getElementById('list');
    function show(items, inp) {
      list.innerHTML = '';
      for (const it of items) {
        const d = document.createElement('div');
        d.className = 'q-autocomplete-suggestion'; d.setAttribute('val', it.v); d.innerHTML = it.l;
        d.addEventListener('mousedown', e => { e.preventDefault(); inp.value = it.v; window.__clicks.push(it.v); sugg.style.display = 'none'; });
        list.appendChild(d);
      }
      sugg.style.display = items.length ? 'inline-block' : 'none';
    }
    pc.addEventListener('input', () => { if (pc.value === '48155') setTimeout(() => { city.value = 'Münster'; }, 80); });
    city.addEventListener('input', () => {
      if (pc.value === '88045' && city.value.toLowerCase().startsWith('fr'))
        show([{v: 'Friedrichshafen', l: '<b>Fr</b>iedrichshafen'}], city);
    });
    st.addEventListener('input', () => {
      if (st.value.toLowerCase().startsWith('am m')) show([{v: 'Am Mittelhafen', l: '<b>Am M</b>ittelhafen, Münster'}], st);
      if (st.value.toLowerCase().startsWith('ha')) show([{v: 'Hauptstr.', l: '<b>Ha</b>uptstr.'}], st);
    });
  </script>
</body></html>"""


def test_option_matches():
    assert address_entry.option_matches("Münster", "münster")
    assert address_entry.option_matches("48155 Münster", "Münster")
    assert address_entry.option_matches("Am Mittelhafen, Münster", "Am Mittelhafen", is_street=True)
    assert address_entry.option_matches("Hauptstr.", "Hauptstraße", is_street=True)
    assert not address_entry.option_matches("Other", "Am Mittelhafen", is_street=True)


def test_address_entry_autofill_and_append_house_no():
    pauses = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(MOCK_FORM_HTML)
            res = address_entry.run_address_entry(
                page,
                postcode="48155",
                city="Münster",
                street="Am Mittelhafen",
                house_no="56",
                autofill_wait_s=0.6,
                sleep_fn=lambda s: (pauses.append(s), page.wait_for_timeout(120)),
                rng=random.Random(1),
            )
            assert res["city_autofilled"] is True
            assert res["street_suggested"] is True
            assert page.locator("#street").input_value() == "Am Mittelhafen 56"
            assert page.locator("#email").input_value() == ""
            assert page.evaluate("() => window.__submitted") is False
            assert page.evaluate("() => window.__clicks") == ["Am Mittelhafen"]
            assert len([s for s in pauses if 0.5 <= s <= 0.7]) == 4
        finally:
            browser.close()


def test_address_entry_manual_city_and_separate_house_no():
    pauses = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(MOCK_FORM_HTML.replace("Adresszusatz", "Hausnummer"))
            res = address_entry.run_address_entry(
                page,
                postcode="88045",
                city="Friedrichshafen",
                street="Hauptstraße",
                house_no="12a",
                autofill_wait_s=0.2,
                sleep_fn=lambda s: pauses.append(s),
                rng=random.Random(2),
            )
            assert res["city_autofilled"] is False
            assert res["city_suggested"] is True
            assert res["street_suggested"] is True
            assert page.locator("#street").input_value() == "Hauptstr."
            assert page.locator("#st1").input_value() == "12a"
            assert page.evaluate("() => window.__clicks") == ["Friedrichshafen", "Hauptstr."]
            assert len([s for s in pauses if 0.5 <= s <= 0.7]) == 4
        finally:
            browser.close()


def test_extension_dir_and_verification(tmp_path):
    with pytest.raises(FileNotFoundError):
        capture_address_video.resolve_extension_dir(tmp_path / "nope")

    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"manifest_version": 3, "name": "qWFV"}', encoding="utf-8")
    assert capture_address_video.resolve_extension_dir(ext) == ext.resolve()

    sw_ctx = SimpleNamespace(service_workers=[SimpleNamespace(url="chrome-extension://abcdefghijklmnopabcdefghijklmnop/sw.js")])
    assert capture_address_video.verify_extension_loaded(sw_ctx, None, ext) == "abcdefghijklmnopabcdefghijklmnop"

    css_page = SimpleNamespace(evaluate=lambda _js: ["chrome-extension://cilfagaehjdgfnfdpkeligmeoepkmnkn/css/qAutocomplete.css"])
    assert capture_address_video.verify_extension_loaded(SimpleNamespace(service_workers=[]), css_page, ext) == "cilfagaehjdgfnfdpkeligmeoepkmnkn"

    with pytest.raises(RuntimeError):
        capture_address_video.verify_extension_loaded(SimpleNamespace(service_workers=[]), SimpleNamespace(evaluate=lambda _js: []), ext)


def test_select_companies_and_impressum_fallback(monkeypatch):
    seen_sql = []

    class FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params=None): seen_sql.append((sql, list(params or [])))
        def fetchall(self): return [{"id": 1, "company_name": "ACME GmbH"}]

    monkeypatch.setattr(enrich_companies, "connect_db", lambda: SimpleNamespace(cursor=lambda cursor_factory=None: FakeCur(), close=lambda: None))
    rows = capture_address_video.select_companies_without_video(company="ACME GmbH", limit=2)
    assert len(rows) == 1
    assert "LEFT JOIN videos v" in seen_sql[0][0] and seen_sql[0][1] == ["ACME GmbH", 2]

    # Impressum fallback: fills missing fields, does NOT overwrite existing city, marks 3 on incomplete
    updates = []
    monkeypatch.setattr(enrich_companies, "REQUEST_DELAY", 0)
    monkeypatch.setattr(enrich_companies, "save_extraction", lambda *a: None)
    monkeypatch.setattr(capture_address_video, "update_company_address", lambda cid, addr, status=None: updates.append((cid, dict(addr), status)))
    monkeypatch.setattr(
        impressum,
        "fetch_page",
        lambda u: (u, '<a href="/impressum">Impressum</a>') if "impressum" not in u else (u, "<html>Impressum</html>"),
    )
    monkeypatch.setattr(
        impressum,
        "extract_stub",
        lambda _t: {"company_name": "ACME", "postal_address": {"postcode": "48155", "city": "Other", "street": "Main St", "house_no": "5"}},
    )

    addr, src, err = capture_address_video.ensure_address(
        {"id": 1, "company_name": "ACME", "web": "acme.de", "postcode": None, "city": "Münster", "street": "", "house_no": None},
        use_stub=True,
    )
    assert src == "Impressum" and err is None
    assert addr == {"postcode": "48155", "city": "Münster", "street": "Main St", "house_no": "5"}
    assert updates[-1][2] == CompanyStatus.OK

    monkeypatch.setattr(impressum, "extract_stub", lambda _t: {"company_name": "ACME", "postal_address": {"city": "Berlin"}})
    _, _, err2 = capture_address_video.ensure_address(
        {"id": 2, "company_name": "Bad", "web": "bad.de", "postcode": None, "city": None, "street": None, "house_no": None},
        use_stub=True,
    )
    assert err2 is not None and updates[-1][2] == CompanyStatus.ADDRESS_INCOMPLETE


def test_process_company_records_uploads_and_updates_db(monkeypatch, tmp_path):
    log = []

    class FakeScreencast:
        def show_actions(self, **kw): log.append(("show_actions", kw))
        def start(self, **kw): log.append(("start", Path(kw["path"]).name)); Path(kw["path"]).write_bytes(b"webm")
        def stop(self): log.append(("stop",))
        def hide_actions(self): log.append(("hide_actions",))

    page = SimpleNamespace(screencast=FakeScreencast(), close=lambda: log.append(("close",)))
    ctx = SimpleNamespace(new_page=lambda: page, service_workers=[])

    monkeypatch.setattr(capture_address_video, "open_checkout_address_form", lambda *a, **kw: "https://shop.de/checkout/#shipping")
    monkeypatch.setattr(capture_address_video, "verify_extension_loaded", lambda *a, **kw: "extid123")
    monkeypatch.setattr(address_entry, "run_address_entry", lambda *a, **kw: {"country": "Deutschland", "city_autofilled": True, "street_suggested": True})
    monkeypatch.setattr(capture_address_video.video_client, "UploadVideo", lambda srv, p, n: f"{srv}/media/{Path(p).name}")
    db_calls = []
    monkeypatch.setattr(capture_address_video, "update_company_address", lambda *a, **kw: db_calls.append((a, kw)))

    args = capture_address_video.parse_args(["--video-dir", str(tmp_path), "--server", "http://127.0.0.1:8000"])
    row = {"id": 5, "company_name": "ACME GmbH", "web": "shop.de", "postcode": "48155", "city": "Münster", "street": "Main St", "house_no": "5"}
    res = capture_address_video.process_company(row, ctx, tmp_path, args)

    assert res["status"] == "ok" and res["address_source"] == "DB"
    assert res["video_url"] == "http://127.0.0.1:8000/media/ACME GmbH_address.webm"
    assert [x[0] for x in log] == ["show_actions", "start", "stop", "hide_actions", "close"]
    assert db_calls[-1][1]["status"] == CompanyStatus.OK
