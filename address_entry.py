from __future__ import annotations

import logging
import random
import re
import time

logger = logging.getLogger(__name__)

# QWFV extension DOM selectors (inspected from qAutocomplete.css / content.bundle.js)
SUGGESTION_CONTAINER_SEL = ".q-autocomplete-suggestions"
SUGGESTION_ITEM_SEL = ".q-autocomplete-suggestion"
GENERIC_SUGGESTION_SELS = (
    '[role="option"]',
    '[role="listbox"] li',
    "ul.ui-autocomplete li",
)

COUNTRY_SELS = (
    'form.form-shipping-address select[name="country_id"]',
    'select[name="country_id"]',
    'select[name*="country" i]',
)
POSTCODE_SELS = (
    'form.form-shipping-address input[name="postcode"]',
    'input[name="postcode"]',
    'input[name*="zip" i]',
)
CITY_SELS = (
    'form.form-shipping-address input[name="city"]',
    'input[name="city"]',
)
STREET_SELS = (
    'form.form-shipping-address input[name="street[0]"]',
    'input[name="street[0]"]',
    'input[name="street[]"]',
    'input[name="street"]',
)
HOUSE_NO_SELS = (
    'form.form-shipping-address input[name*="house" i]',
    'form.form-shipping-address input[name*="hausnummer" i]',
    'input[name*="housenumber" i]',
    'input[name*="house_no" i]',
)
HOUSE_NO_LABEL_RE = re.compile(r"(?i)\b(?:hausnummer|haus-?nr\.?|house\s*(?:no\.?|number)|hnr\.?)\b")

LETTER_PAUSE_RANGE = (0.5, 0.7)  # 500-700 ms pause after each letter
AUTOFILL_WAIT_S = 2.5


def normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def normalize_street(text: str | None) -> str:
    s = normalize_text(text)
    s = re.sub(r"stra(?:ß|ss)e\b", "str.", s)
    s = re.sub(r"str\b(?!\.)", "str.", s)
    return re.sub(r"\s*-\s*", "-", s)


def option_matches(option_text: str, target: str, option_val: str | None = None, is_street: bool = False) -> bool:
    wanted = normalize_text(target)
    if not wanted:
        return False

    candidates = []
    for raw in (option_val, option_text):
        if not raw:
            continue
        txt = raw.strip()
        candidates.append(txt)
        if "," in txt:
            candidates.append(txt.split(",", 1)[0].strip())
        m = re.match(r"^\d{4,6}\s+(.+)$", txt)
        if m:
            candidates.append(m.group(1).strip())

    if any(normalize_text(c) == wanted for c in candidates):
        return True
    if is_street:
        wanted_st = normalize_street(target)
        return any(normalize_street(c) == wanted_st for c in candidates)
    return False


def first_visible(page, selectors):
    for sel in selectors:
        loc = page.locator(sel)
        for i in range(loc.count()):
            item = loc.nth(i)
            try:
                if item.is_visible():
                    return item
            except Exception:
                pass
    return None


def find_house_no_input(page):
    explicit = first_visible(page, HOUSE_NO_SELS)
    if explicit is not None:
        return explicit

    # Some German Magento themes label street[1] as "Hausnummer"
    for sel in ('form.form-shipping-address input[name="street[1]"]', 'input[name="street[1]"]'):
        loc = page.locator(sel).first
        if loc.count() == 0 or not loc.is_visible():
            continue
        label_text = loc.evaluate(
            """(el) => {
                const lbl = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
                const wrap = el.closest('.field')?.querySelector('label');
                return [el.placeholder, el.getAttribute('aria-label'), lbl?.textContent, wrap?.textContent].join(' ');
            }"""
        )
        if label_text and HOUSE_NO_LABEL_RE.search(label_text):
            return loc
    return None


def find_suggestion(
    page,
    target: str,
    *,
    is_street: bool = False,
    container_sel: str = SUGGESTION_CONTAINER_SEL,
    item_sel: str = SUGGESTION_ITEM_SEL,
):
    # 1. Active (visible) QWFV suggestion container
    containers = page.locator(container_sel)
    for i in range(containers.count()):
        box = containers.nth(i)
        if not box.is_visible():
            continue
        items = box.locator(item_sel)
        for j in range(items.count()):
            item = items.nth(j)
            if not item.is_visible():
                continue
            if option_matches(item.inner_text(), target, item.get_attribute("val"), is_street=is_street):
                return item

    # 2. Fallback: generic dropdown options
    for sel in GENERIC_SUGGESTION_SELS:
        items = page.locator(sel)
        for i in range(items.count()):
            item = items.nth(i)
            if not item.is_visible():
                continue
            val = item.get_attribute("data-value") or item.get_attribute("val")
            if option_matches(item.inner_text(), target, val, is_street=is_street):
                return item
    return None


def select_deutschland(page) -> str:
    ctrl = first_visible(page, COUNTRY_SELS)
    if ctrl is None:
        raise RuntimeError("Country select not found on checkout form")

    ctrl.scroll_into_view_if_needed()
    ctrl.click()
    for opt in ({"value": "DE"}, {"label": "Deutschland"}, {"label": "Germany"}):
        try:
            if ctrl.select_option(**opt):
                break
        except Exception:
            continue
    ctrl.evaluate("el => el.dispatchEvent(new Event('change', {bubbles: true}))")

    info = ctrl.evaluate(
        "el => ({val: el.value || '', label: (el.options[el.selectedIndex]?.textContent || '').trim()})"
    )
    ok = info["val"].lower() in ("de", "deu") or any(
        w in info["label"].lower() for w in ("deutschland", "germany")
    )
    if not ok:
        raise RuntimeError(f"Could not confirm country=Deutschland (got {info})")
    logger.info("Country confirmed: %s (%s)", info["label"], info["val"])
    return info["label"] or "Deutschland"


def _focus_and_clear(page, field):
    field.scroll_into_view_if_needed()
    field.click()
    if field.input_value():
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")


def _wait_for_city_autofill(city_input, timeout_s: float = AUTOFILL_WAIT_S, sleep_fn=time.sleep) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout_s
    while True:
        val = (city_input.input_value() or "").strip()
        if val:
            return True, val
        if time.monotonic() >= deadline:
            return False, ""
        sleep_fn(0.2)


def _type_letters_and_click_suggestion(
    page,
    field,
    target: str,
    *,
    is_street: bool = False,
    sleep_fn=time.sleep,
    rng=None,
) -> tuple[bool, str]:
    rand = rng or random
    _focus_and_clear(page, field)

    for ch in target:
        page.keyboard.type(ch)
        sleep_fn(rand.uniform(*LETTER_PAUSE_RANGE))
        match = find_suggestion(page, target, is_street=is_street)
        if match is not None:
            match.click()
            sleep_fn(0.4)
            return True, (field.input_value() or "").strip()

    return False, (field.input_value() or "").strip()


def run_address_entry(
    page,
    *,
    postcode: str,
    city: str,
    street: str,
    house_no: str,
    autofill_wait_s: float = AUTOFILL_WAIT_S,
    sleep_fn=time.sleep,
    rng=None,
) -> dict:
    """Fill Deutschland -> postcode -> city (autofill or letters+click) -> street (letters+click) -> house_no."""
    postcode, city, street, house_no = (
        str(postcode).strip(),
        str(city).strip(),
        str(street).strip(),
        str(house_no).strip(),
    )

    country_label = select_deutschland(page)
    sleep_fn(0.4)

    pc_in = first_visible(page, POSTCODE_SELS)
    city_in = first_visible(page, CITY_SELS)
    street_in = first_visible(page, STREET_SELS)
    if not (pc_in and city_in and street_in):
        raise RuntimeError("Required address inputs (postcode/city/street) not visible on checkout form")

    # 1. Postcode
    _focus_and_clear(page, pc_in)
    page.keyboard.type(postcode, delay=100)

    # 2. Check city autofill; if empty, type letter-by-letter (500-700 ms) and click suggestion
    city_autofilled, city_val = _wait_for_city_autofill(city_in, timeout_s=autofill_wait_s, sleep_fn=sleep_fn)
    city_suggested = False
    if city_autofilled:
        logger.info("City autofilled: %s", city_val)
        sleep_fn(0.4)
    else:
        city_suggested, city_val = _type_letters_and_click_suggestion(
            page, city_in, city, is_street=False, sleep_fn=sleep_fn, rng=rng
        )

    # 3. Street letter-by-letter (500-700 ms) + click suggestion
    street_suggested, street_val = _type_letters_and_click_suggestion(
        page, street_in, street, is_street=True, sleep_fn=sleep_fn, rng=rng
    )

    # 4. House number: separate field if present, else append " " + house_no to street
    hno_in = find_house_no_input(page)
    if hno_in is not None:
        _focus_and_clear(page, hno_in)
        page.keyboard.type(house_no, delay=90)
        sleep_fn(0.4)
    else:
        street_in.click()
        page.keyboard.press("End")
        street_in.evaluate("el => el.setSelectionRange(el.value.length, el.value.length)")
        cur = (street_in.input_value() or "").rstrip()
        if house_no and not cur.lower().endswith(house_no.lower()):
            page.keyboard.type(f" {house_no}", delay=90)
            sleep_fn(0.4)
        street_val = (street_in.input_value() or "").strip()

    sleep_fn(1.0)
    return {
        "country": country_label,
        "city_autofilled": city_autofilled,
        "city_suggested": city_suggested,
        "city_value": city_val,
        "street_suggested": street_suggested,
        "street_value": street_val,
    }
