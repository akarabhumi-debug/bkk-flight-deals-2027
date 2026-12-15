#!/usr/bin/env python3
"""Daily automated updater for ทริปไม่ต้องลางาน & หยุดยาว 2027 (BKK/DMK Direct).

Uses the Gemini API (google-genai SDK) with Google Search Grounding to scan
direct round-trip flights from BKK/DMK to Japan, South Korea, Taiwan, and China
across ALL 13 Thai 2027 long weekends in data/thai_holidays_2027.json.

API efficiency & rate-limit safety:
- Splits all 13 long weekends into 2 concise API calls (Batch 1: Jan-Jun,
  Batch 2: Jul-Dec) instead of scanning unused city/hotel sections.
- Sleeps GEMINI_CALL_DELAY seconds (default 18s) between calls.
- Uses 429 exponential backoff (20s -> 45s) on RESOURCE_EXHAUSTED errors.
- Generates deterministic Deep Links (Google Flights, Skyscanner, Kayak, Trip.com).
- Validates JSON Schema + semantic checks and writes atomically to data/deals.json.
  If anything fails, exits non-zero and NEVER modifies the existing data/deals.json.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
HOLIDAYS_PATH = DATA_DIR / "thai_holidays_2027.json"
DEALS_PATH = DATA_DIR / "deals.json"

BKK_TZ = dt.timezone(dt.timedelta(hours=7))
DEFAULT_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
DEFAULT_CALL_DELAY = float(os.environ.get("GEMINI_CALL_DELAY", "18"))
RATE_LIMIT_BACKOFF_SECONDS = (20, 45)
TRANSIENT_BACKOFF_SECONDS = (4, 10)

COUNTRIES_META = [
    {"id": "japan", "name_th": "ญี่ปุ่น", "name_en": "Japan", "flag": "🇯🇵"},
    {"id": "korea", "name_th": "เกาหลีใต้", "name_en": "South Korea", "flag": "🇰🇷"},
    {"id": "taiwan", "name_th": "ไต้หวัน", "name_en": "Taiwan", "flag": "🇹🇼"},
    {"id": "china", "name_th": "จีน", "name_en": "China", "flag": "🇨🇳"},
]
REQUIRED_COUNTRY_IDS = {c["id"] for c in COUNTRIES_META}
COUNTRY_ALIASES = {
    "jp": "japan",
    "japan": "japan",
    "ญี่ปุ่น": "japan",
    "kr": "korea",
    "korea": "korea",
    "south_korea": "korea",
    "south-korea": "korea",
    "south korea": "korea",
    "republic of korea": "korea",
    "เกาหลี": "korea",
    "เกาหลีใต้": "korea",
    "tw": "taiwan",
    "taiwan": "taiwan",
    "ไต้หวัน": "taiwan",
    "cn": "china",
    "china": "china",
    "จีน": "china",
}
IATA_RE = re.compile(r"^[A-Z]{3}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


DEFAULT_TARGET_CITIES = [
    {"country": "china", "city_th": "กวางโจว", "city_en": "Guangzhou", "airports": ["CAN"]},
    {"country": "taiwan", "city_th": "ไทเป", "city_en": "Taipei", "airports": ["TPE"]},
    {"country": "taiwan", "city_th": "เกาสง", "city_en": "Kaohsiung", "airports": ["KHH"]},
    {"country": "korea", "city_th": "โซล (อินชอน)", "city_en": "Seoul", "airports": ["ICN"]},
    {"country": "korea", "city_th": "ปูซาน", "city_en": "Busan", "airports": ["PUS"]},
    {"country": "japan", "city_th": "โตเกียว", "city_en": "Tokyo", "airports": ["NRT", "HND"]},
    {"country": "japan", "city_th": "โอซาก้า", "city_en": "Osaka", "airports": ["KIX"]},
]


def normalize_country_id(raw_value: Any) -> str:
    """Normalize country identifiers and common aliases to japan/korea/taiwan/china."""
    key = str(raw_value or "").strip().lower()
    return COUNTRY_ALIASES.get(key, key)


def get_target_cities(holidays_ref: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return configured target cities (defaults to the 7 required cities)."""
    raw = (holidays_ref or {}).get("target_cities")
    return raw if isinstance(raw, list) and raw else DEFAULT_TARGET_CITIES


def get_airport_map(holidays_ref: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Map each allowed IATA destination airport code to its target city record."""
    amap: dict[str, dict[str, Any]] = {}
    for city in get_target_cities(holidays_ref):
        for code in city.get("airports", []):
            amap[str(code).upper()] = city
    return amap


def split_holiday_batches(holidays_ref: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Return batches covering EVERY long_weekend in thai_holidays_2027.json."""
    all_lw = holidays_ref.get("long_weekends", [])
    by_id = {h["id"]: h for h in all_lw}
    batches: list[tuple[str, list[dict[str, Any]]]] = []
    used: set[str] = set()

    for b in holidays_ref.get("scan_batches", []):
        label = str(b.get("label") or f"Batch {b.get('batch', len(batches) + 1)}").strip()
        items = [by_id[hid] for hid in b.get("holiday_ids", []) if hid in by_id and hid not in used]
        if items:
            used.update(h["id"] for h in items)
            batches.append((label, items))

    # Any newly added long_weekends not listed in scan_batches get appended automatically
    remaining = [h for h in all_lw if h["id"] not in used]
    if remaining:
        if len(batches) >= 2:
            batches[-1][1].extend(remaining)
        elif len(batches) == 1:
            batches.append(("ช่วงวันหยุดเพิ่มเติม", remaining))
        else:
            mid = (len(remaining) + 1) // 2
            batches = [("ครึ่งปีแรก 2027", remaining[:mid]), ("ครึ่งปีหลัง 2027", remaining[mid:])]

    return [(label, items) for label, items in batches if items]


# ---------------------------------------------------------------------------
# Deterministic Deep Links
# ---------------------------------------------------------------------------
def build_flight_links(origin: str, destination: str, depart: str, ret: str) -> dict[str, Any]:
    """Build exact deep links to Google Flights, Skyscanner, Kayak, and Trip.com."""
    o = origin.strip().upper()
    d = destination.strip().upper()
    if not (IATA_RE.match(o) and IATA_RE.match(d)):
        raise ValueError(f"Invalid IATA code pair: {origin!r} -> {destination!r}")
    dep_d = dt.date.fromisoformat(depart)
    ret_d = dt.date.fromisoformat(ret)
    if ret_d <= dep_d:
        raise ValueError(f"Return date {ret} must be after depart date {depart}")

    dd_sky = dep_d.strftime("%y%m%d")
    rr_sky = ret_d.strftime("%y%m%d")
    gf_q = quote(f"Flights from {o} to {d} on {depart} through {ret} nonstop")
    return {
        "google_flights": f"https://www.google.com/travel/flights?q={gf_q}&curr=THB&hl=th",
        "skyscanner": (
            f"https://www.skyscanner.co.th/transport/flights/"
            f"{o.lower()}/{d.lower()}/{dd_sky}/{rr_sky}/"
            f"?adultsv2=1&cabinclass=economy&preferdirects=true&currency=THB"
        ),
        "kayak": f"https://www.kayak.co.th/flights/{o}-{d}/{depart}/{ret}?sort=price_a&fs=stops=0",
        "ota": {
            "name": "Trip.com",
            "url": (
                f"https://th.trip.com/flights/showfarefirst?"
                f"dcity={o.lower()}&acity={d.lower()}&ddate={depart}&rdate={ret}"
                f"&triptype=rt&class=y&quantity=1&curr=THB"
            ),
        },
    }


# ---------------------------------------------------------------------------
# JSON Schema (All 13 Long Weekends)
# ---------------------------------------------------------------------------
LINKS_SCHEMA = {
    "type": "object",
    "required": ["google_flights", "skyscanner", "kayak", "ota"],
    "properties": {
        "google_flights": {"type": "string", "pattern": r"^https://www\.google\.com/travel/flights"},
        "skyscanner": {"type": "string", "pattern": r"^https://www\.skyscanner\.co\.th/transport/flights/"},
        "kayak": {"type": "string", "pattern": r"^https://www\.kayak\.co\.th/flights/"},
        "ota": {
            "type": "object",
            "required": ["name", "url"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "url": {"type": "string", "pattern": r"^https://"},
            },
        },
    },
}

DEALS_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["title", "last_updated", "currency", "countries", "holiday_trips"],
    "properties": {
        "title": {"type": "string", "minLength": 3},
        "last_updated": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+07:00$"},
        "currency": {"type": "string", "const": "THB"},
        "data_note": {"type": "string"},
        "countries": {
            "type": "array",
            "minItems": 4,
            "maxItems": 4,
            "items": {
                "type": "object",
                "required": ["id", "name_th", "name_en", "flag"],
                "properties": {
                    "id": {"type": "string", "enum": ["japan", "korea", "taiwan", "china"]},
                    "name_th": {"type": "string", "minLength": 1},
                    "name_en": {"type": "string", "minLength": 1},
                    "flag": {"type": "string", "minLength": 1},
                },
            },
        },
        "holiday_trips": {
            "type": "array",
            "minItems": 8,
            "items": {
                "type": "object",
                "required": [
                    "id", "name", "start", "end", "days_off", "leave_days",
                    "leave_detail", "holiday_type", "flight_plan", "peak_level", "routes",
                ],
                "properties": {
                    "id": {"type": "string", "minLength": 2},
                    "name": {"type": "string", "minLength": 2},
                    "start": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                    "end": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                    "days_off": {"type": "integer", "minimum": 3, "maximum": 14},
                    "leave_days": {"type": "integer", "minimum": 0, "maximum": 4},
                    "leave_detail": {"type": "string", "minLength": 2},
                    "holiday_type": {"type": "string", "minLength": 2},
                    "flight_plan": {"type": "string", "minLength": 5},
                    "peak_level": {"type": "string", "enum": ["low", "mid", "high"]},
                    "note": {"type": "string"},
                    "routes": {
                        "type": "array",
                        "minItems": 2,
                        "items": {
                            "type": "object",
                            "required": [
                                "country", "origin", "destination", "city_th", "city_en",
                                "airline", "airline_code", "airline_type", "est_price_thb",
                                "baggage", "depart", "return", "links",
                            ],
                            "properties": {
                                "country": {"type": "string", "enum": ["japan", "korea", "taiwan", "china"]},
                                "origin": {"type": "string", "enum": ["BKK", "DMK"]},
                                "destination": {"type": "string", "pattern": r"^[A-Z]{3}$"},
                                "city_th": {"type": "string", "minLength": 1},
                                "city_en": {"type": "string", "minLength": 1},
                                "airline": {"type": "string", "minLength": 2},
                                "airline_code": {"type": "string", "pattern": r"^[A-Z0-9]{2}$"},
                                "airline_type": {"type": "string", "enum": ["lowcost", "full"]},
                                "est_price_thb": {"type": "integer", "minimum": 1500, "maximum": 150000},
                                "baggage": {
                                    "type": "object",
                                    "required": ["carry_on", "checked", "checked_included"],
                                    "properties": {
                                        "carry_on": {"type": "string", "minLength": 2},
                                        "checked": {"type": "string", "minLength": 2},
                                        "checked_included": {"type": "boolean"},
                                    },
                                },
                                "depart": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                "return": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                "links": LINKS_SCHEMA,
                            },
                        },
                    },
                },
            },
        },
    },
}


def validate_deals(payload: dict[str, Any], holidays_ref: dict[str, Any] | None = None) -> list[str]:
    """Return a list of schema and semantic validation errors (empty if valid)."""
    errors: list[str] = []
    if Draft202012Validator is None:
        return ["Missing dependency: jsonschema (run `pip install -r scripts/requirements.txt`)"]

    validator = Draft202012Validator(DEALS_SCHEMA)
    for err in sorted(validator.iter_errors(payload), key=lambda e: list(e.path)):
        loc = ".".join(str(p) for p in err.path) or "<root>"
        errors.append(f"Schema error at {loc}: {err.message}")
    if errors:
        return errors

    got_countries = {c["id"] for c in payload["countries"]}
    if got_countries != REQUIRED_COUNTRY_IDS:
        errors.append(f"Expected countries {sorted(REQUIRED_COUNTRY_IDS)}, got {sorted(got_countries)}")

    if holidays_ref:
        expected_hids = {h["id"] for h in holidays_ref.get("long_weekends", [])}
        got_hids = {h["id"] for h in payload["holiday_trips"]}
        missing = expected_hids - got_hids
        if missing:
            errors.append(f"Missing holiday_trips from thai_holidays_2027.json: {sorted(missing)}")

    for h in payload["holiday_trips"]:
        route_countries = {r["country"] for r in h["routes"]}
        if len(route_countries) < 2:
            errors.append(f"Holiday {h['id']}: expected routes for at least 2 countries, got {sorted(route_countries)}")
        for r in h["routes"]:
            dep = dt.date.fromisoformat(r["depart"])
            ret = dt.date.fromisoformat(r["return"])
            if ret <= dep:
                errors.append(f"Holiday {h['id']} route {r['destination']}: return {ret} <= depart {dep}")
            if not (dt.date(2026, 12, 1) <= dep <= dt.date(2028, 1, 15)):
                errors.append(f"Holiday {h['id']} route {r['destination']}: depart {dep} outside 2027 range")

    return errors


# ---------------------------------------------------------------------------
# JSON Extraction & Normalization
# ---------------------------------------------------------------------------
def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from raw model output (handles markdown fences)."""
    if not raw_text or not raw_text.strip():
        raise ValueError("Empty response from Gemini API")

    text = raw_text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fenced:
        return json.loads(fenced.group(1))

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(text[start : end + 1])

    raise ValueError("Could not locate a JSON object in Gemini response")


def sanitize_date_pair(depart: str, ret: str, fallback_depart: str, fallback_ret: str) -> tuple[str, str]:
    """Ensure ISO dates are valid and depart < return."""
    try:
        if ISO_DATE_RE.match(str(depart)) and ISO_DATE_RE.match(str(ret)):
            d0 = dt.date.fromisoformat(depart)
            r0 = dt.date.fromisoformat(ret)
            if dt.date(2026, 12, 1) <= d0 <= dt.date(2027, 12, 31) and r0 > d0:
                return depart, ret
    except ValueError:
        pass
    return fallback_depart, fallback_ret


def normalize_holiday_batch(
    raw: dict[str, Any],
    batch_holidays: list[dict[str, Any]],
    holidays_ref: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Merge Gemini route picks onto authoritative thai_holidays_2027.json dates + build Deep Links."""
    airport_map = get_airport_map(holidays_ref)
    city_order = {c["city_en"]: idx for idx, c in enumerate(get_target_cities(holidays_ref))}

    routes_by_hid: dict[str, list[dict[str, Any]]] = {}
    for item in raw.get("holiday_routes", []):
        hid = str(item.get("holiday_id", "")).strip()
        if hid:
            routes_by_hid[hid] = item.get("routes", [])

    holidays_out = []
    for h in batch_holidays:
        raw_routes = routes_by_hid.get(h["id"], [])
        # Keep cheapest route per (city_en, airline_type) across the 7 target cities
        best_by_slot: dict[tuple[str, str], dict[str, Any]] = {}
        for r in raw_routes:
            origin = str(r.get("origin", "BKK")).strip().upper()
            dest = str(r.get("destination", "")).strip().upper()
            city_meta = airport_map.get(dest)
            if not city_meta or origin not in {"BKK", "DMK"} or not IATA_RE.match(dest):
                continue
            cid = city_meta["country"]
            airline_type = "lowcost" if str(r.get("airline_type", "")).lower().startswith("low") else "full"
            airline_code = re.sub(r"[^A-Z0-9]", "", str(r.get("airline_code", "XX")).upper())[:2].ljust(2, "X")
            price = int(round(float(r.get("est_price_thb", 0))))
            if price < 1500 or price > 150000:
                continue
            dep, ret = sanitize_date_pair(
                str(r.get("depart", "")),
                str(r.get("return", "")),
                h["suggested_depart"],
                h["suggested_return"],
            )
            bag = r.get("baggage") or {}
            checked_included = bool(bag.get("checked_included", airline_type == "full"))
            entry = {
                "country": cid,
                "origin": origin,
                "destination": dest,
                "city_th": city_meta["city_th"],
                "city_en": city_meta["city_en"],
                "airline": str(r.get("airline", "Unknown Airline")).strip(),
                "airline_code": airline_code,
                "airline_type": airline_type,
                "est_price_thb": price,
                "source": "Trip.com",
                "baggage": {
                    "carry_on": str(bag.get("carry_on") or "7 กก.").strip(),
                    "checked": str(bag.get("checked") or ("23 กก." if checked_included else "ไม่รวม")).strip(),
                    "checked_included": checked_included,
                },
                "depart": dep,
                "return": ret,
                "links": build_flight_links(origin, dest, dep, ret),
            }
            slot = (city_meta["city_en"], airline_type)
            if slot not in best_by_slot or price < best_by_slot[slot]["est_price_thb"]:
                best_by_slot[slot] = entry

        clean_routes = sorted(
            best_by_slot.values(),
            key=lambda x: (city_order.get(x["city_en"], 99), 0 if x["airline_type"] == "lowcost" else 1, x["est_price_thb"]),
        )

        holidays_out.append({
            "id": h["id"],
            "name": h["name"],
            "start": h["start"],
            "end": h["end"],
            "days_off": int(h["days_off"]),
            "leave_days": int(h["leave_days"]),
            "leave_detail": h["leave_detail"],
            "holiday_type": h["holiday_type"],
            "flight_plan": h["flight_plan"],
            "note": h.get("note", ""),
            "peak_level": h["peak_level"],
            "routes": clean_routes,
        })

    return holidays_out


# ---------------------------------------------------------------------------
# Gemini API Calls (with Google Search Grounding + 429 Backoff)
# ---------------------------------------------------------------------------
def is_rate_limit_error(exc: Exception) -> bool:
    """Return True if the exception represents HTTP 429 / RESOURCE_EXHAUSTED."""
    msg = str(exc).upper()
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code == 429 or "429" in msg or "RESOURCE_EXHAUSTED" in msg or "QUOTA" in msg


def parse_retry_delay_seconds(exc: Exception) -> float | None:
    """Extract server-suggested retry delay (if present in error message)."""
    m = re.search(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*s", str(exc), flags=re.IGNORECASE)
    return float(m.group(1)) if m else None


def call_gemini_grounded(
    client: Any,
    model: str,
    prompt: str,
    retries: int = 3,
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    """Call Gemini with Google Search Grounding enabled and 429 exponential backoff (20s, 45s)."""
    from google.genai import types

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.2,
                ),
            )
            return extract_json_object(response.text or "")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            rate_limited = is_rate_limit_error(exc)
            if attempt < retries:
                idx = min(attempt - 1, len(RATE_LIMIT_BACKOFF_SECONDS) - 1)
                if rate_limited:
                    wait_sec = float(RATE_LIMIT_BACKOFF_SECONDS[idx])
                    hint = parse_retry_delay_seconds(exc)
                    if hint is not None:
                        wait_sec = min(90.0, max(wait_sec, hint))
                    print(
                        f"[warn] Rate limit 429 (attempt {attempt}/{retries}) — waiting {wait_sec:.0f}s before retry: {exc}",
                        file=sys.stderr,
                    )
                else:
                    wait_sec = float(TRANSIENT_BACKOFF_SECONDS[min(attempt - 1, len(TRANSIENT_BACKOFF_SECONDS) - 1)])
                    print(
                        f"[warn] Gemini attempt {attempt}/{retries} failed — waiting {wait_sec:.0f}s before retry: {exc}",
                        file=sys.stderr,
                    )
                sleep_fn(wait_sec)
            else:
                print(f"[warn] Gemini attempt {attempt}/{retries} failed: {exc}", file=sys.stderr)
    raise RuntimeError(f"Gemini API failed after {retries} attempts: {last_err}")


def build_holiday_batch_prompt(
    batch_label: str,
    batch_holidays: list[dict[str, Any]],
    today_str: str,
    holidays_ref: dict[str, Any] | None = None,
) -> str:
    """Build a focused Trip.com-grounded prompt for 3-4 holidays × 7 cities × (lowcost + full)."""
    target_cities = get_target_cities(holidays_ref)
    city_lines = "\n".join(
        f"- `{c['country']}` · {c['city_th']} ({c['city_en']}): สนามบิน `{'/'.join(c['airports'])}` → ใส่ทั้ง `lowcost` และ `full`"
        for c in target_cities
    )
    compact_holidays = [
        {
            "holiday_id": h["id"],
            "name": h["name"],
            "start": h["start"],
            "end": h["end"],
            "suggested_depart": h["suggested_depart"],
            "suggested_return": h["suggested_return"],
        }
        for h in batch_holidays
    ]
    sample_h = compact_holidays[0]
    return f"""คุณคือผู้เชี่ยวชาญค้นหาตั๋วเครื่องบินจาก **Trip.com** สำหรับคนไทย (วันนี้คือ {today_str})
ใช้ Google Search ค้นหาเฉพาะข้อมูลและราคาประมาณการอ้างอิงจาก **th.trip.com / trip.com** (ใช้คำค้นอ้างอิง `site:trip.com` หรือ `Trip.com`) สำหรับเที่ยวบินไป-กลับ **บินตรงเท่านั้น** จากกรุงเทพฯ (`BKK` หรือ `DMK`) ใน **{batch_label}** ({len(compact_holidays)} ช่วงวันหยุด)

เมืองเป้าหมายที่บังคับแสดงทั้งหมด **7 เมือง** (ห้ามใส่เมืองอื่นนอกเหนือจาก 7 เมืองนี้ — จีนเอาเฉพาะกวางโจว `CAN` เท่านั้น):
{city_lines}

รายการวันหยุดยาว 2027 ที่ต้องจับคู่ครบทุก `holiday_id`:
{json.dumps(compact_holidays, ensure_ascii=False)}

ตอบกลับเป็น **JSON Object เพียงก้อนเดียวเท่านั้น** (ห้ามมีข้อความอื่นนอก JSON):
{{
  "holiday_routes": [
    {{
      "holiday_id": "{sample_h['holiday_id']}",
      "routes": [
        {{
          "country": "china",
          "origin": "DMK",
          "destination": "CAN",
          "city_th": "กวางโจว",
          "city_en": "Guangzhou",
          "airline": "Thai AirAsia",
          "airline_code": "FD",
          "airline_type": "lowcost",
          "est_price_thb": 6900,
          "baggage": {{"carry_on": "7 กก.", "checked": "ไม่รวม", "checked_included": false}},
          "depart": "{sample_h['suggested_depart']}",
          "return": "{sample_h['suggested_return']}"
        }},
        {{
          "country": "china",
          "origin": "BKK",
          "destination": "CAN",
          "city_th": "กวางโจว",
          "city_en": "Guangzhou",
          "airline": "China Southern",
          "airline_code": "CZ",
          "airline_type": "full",
          "est_price_thb": 9900,
          "baggage": {{"carry_on": "8 กก.", "checked": "23 กก.", "checked_included": true}},
          "depart": "{sample_h['suggested_depart']}",
          "return": "{sample_h['suggested_return']}"
        }}
      ]
    }}
  ]
}}

กติกาสำคัญ (ต้องทำตามทุกข้อ):
- `holiday_routes` ต้องครบทั้ง {len(compact_holidays)} `holiday_id` ด้านบน
- ใน **ทุก `holiday_id`** ต้องพยายามใส่ให้ครบทั้ง **7 เมืองเป้าหมาย** (`CAN`, `TPE`, `KHH`, `ICN`, `PUS`, `NRT`/`HND`, `KIX`) และในแต่ละเมืองให้ใส่ครบทั้ง **2 ประเภท**: `lowcost` 1 สาย + `full` 1 สาย (รวมสูงสุด 14 รายการ/วันหยุด; หากเมืองใดไม่มีบินตรงในประเภทนั้นจริงค่อยข้ามเฉพาะประเภทที่ไม่มี)
- ห้ามใส่เมืองอื่นนอกเหนือจาก 7 เมืองนี้ (เช่น ห้ามใส่ PVG, SZX, FUK, CTS)
- เน้นอ้างอิงราคาไป-กลับชั้นประหยัดจาก **Trip.com** เป็นจำนวนเต็ม THB, รหัสสนามบิน IATA 3 ตัวพิมพ์ใหญ่, `origin` เป็น `"BKK"` หรือ `"DMK"`, `airline_type` เป็น `"lowcost"` หรือ `"full"`"""


# ---------------------------------------------------------------------------
# Safe Atomic Save
# ---------------------------------------------------------------------------
def atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temp file in the same directory and atomically replace target."""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    json.loads(serialized)

    fd, tmp_name = tempfile.mkstemp(prefix=".deals.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Self-test (offline, zero API calls)
# ---------------------------------------------------------------------------
def run_self_test() -> int:
    print("[self-test] Checking thai_holidays_2027.json, 7 target cities & 4-batch split...")
    holidays_ref = json.loads(HOLIDAYS_PATH.read_text(encoding="utf-8"))
    assert holidays_ref["year"] == 2027
    assert len(holidays_ref["long_weekends"]) == 13
    cities = get_target_cities(holidays_ref)
    assert len(cities) == 7, f"Expected 7 target cities, got {len(cities)}"
    china_airports = [a for c in cities if c["country"] == "china" for a in c["airports"]]
    assert china_airports == ["CAN"], f"Expected China to have only CAN, got {china_airports}"
    batches = split_holiday_batches(holidays_ref)
    assert len(batches) == 4, f"Expected 4 batches, got {len(batches)}"
    total_batched = sum(len(items) for _, items in batches)
    assert total_batched == 13, f"Expected all 13 holidays in batches, got {total_batched}"

    print("[self-test] Checking Deep Links builder...")
    links = build_flight_links("BKK", "KIX", "2027-05-20", "2027-05-24")
    assert "Flights%20from%20BKK%20to%20KIX%20on%202027-05-20%20through%202027-05-24" in links["google_flights"]
    assert "/bkk/kix/270520/270524/" in links["skyscanner"]
    assert "/BKK-KIX/2027-05-20/2027-05-24" in links["kayak"]
    assert "dcity=bkk&acity=kix&ddate=2027-05-20&rdate=2027-05-24" in links["ota"]["url"]

    print("[self-test] Checking JSON extraction, country aliases & 429 backoff...")
    assert extract_json_object('Result:\n```json\n{"ok": true}\n```') == {"ok": True}
    assert normalize_country_id("south_korea") == "korea"
    assert normalize_country_id("เกาหลีใต้") == "korea"
    assert is_rate_limit_error(RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert not is_rate_limit_error(RuntimeError("500 INTERNAL"))
    assert parse_retry_delay_seconds(RuntimeError("Please retry in 32s.")) == 32.0
    assert RATE_LIMIT_BACKOFF_SECONDS == (20, 45)
    assert DEFAULT_CALL_DELAY >= 15

    bad_errors = validate_deals({"title": "broken"}, holidays_ref)
    assert len(bad_errors) > 0, "Invalid payload must be rejected"

    now_bkk = dt.datetime.now(BKK_TZ).replace(microsecond=0).isoformat()
    assert now_bkk.endswith("+07:00"), f"Expected +07:00 timestamp, got {now_bkk}"

    print("[self-test] All offline checks passed!")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Update data/deals.json for 13 Thai 2027 long weekends × 7 cities (LCC & Full, Trip.com).")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini model name (env: GEMINI_MODEL, default: {DEFAULT_MODEL})")
    parser.add_argument("--call-delay", type=float, default=DEFAULT_CALL_DELAY, help=f"Seconds to sleep between API calls (default: {DEFAULT_CALL_DELAY:.0f}s)")
    parser.add_argument("--dry-run", action="store_true", help="Run Gemini & validate without overwriting data/deals.json")
    parser.add_argument("--validate-file", type=Path, help="Validate an existing JSON file against the schema and exit")
    parser.add_argument("--self-test", action="store_true", help="Run offline self-tests without calling Gemini API")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not HOLIDAYS_PATH.exists():
        print(f"[error] Missing {HOLIDAYS_PATH}", file=sys.stderr)
        return 1
    holidays_ref = json.loads(HOLIDAYS_PATH.read_text(encoding="utf-8"))

    if args.validate_file:
        payload = json.loads(args.validate_file.read_text(encoding="utf-8"))
        errs = validate_deals(payload, holidays_ref)
        if errs:
            print(f"[error] Validation failed for {args.validate_file}:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            return 1
        print(f"[ok] {args.validate_file} passed schema & semantic validation ({len(payload['holiday_trips'])} holidays).")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[error] GEMINI_API_KEY environment variable is not set. Aborting without touching data/deals.json.", file=sys.stderr)
        return 1

    try:
        from google import genai
    except ImportError:
        print("[error] Missing google-genai SDK. Install with: pip install -r scripts/requirements.txt", file=sys.stderr)
        return 1

    batches = split_holiday_batches(holidays_ref)
    model_name = (args.model or "gemini-3.5-flash-lite").strip()
    call_delay = max(0.0, args.call_delay)
    now_bkk = dt.datetime.now(BKK_TZ).replace(microsecond=0)
    today_str = now_bkk.date().isoformat()
    print(
        f"[info] Starting Trip.com 7-city holiday scan ({now_bkk.isoformat()}) "
        f"model={model_name} batches={len(batches)} total_holidays={sum(len(b) for _, b in batches)} "
        f"delay={call_delay:.0f}s backoff_429={RATE_LIMIT_BACKOFF_SECONDS}"
    )

    try:
        client = genai.Client(api_key=api_key)
        all_holiday_trips: list[dict[str, Any]] = []

        for idx, (label, batch_holidays) in enumerate(batches, start=1):
            if idx > 1 and call_delay > 0:
                print(f"[info] Sleeping {call_delay:.0f}s before batch {idx}/{len(batches)} to avoid per-minute rate limits...")
                time.sleep(call_delay)
            print(f"[info] [{idx}/{len(batches)}] Scanning {label} ({len(batch_holidays)} holidays · 7 cities · LCC & Full · Trip.com)...")
            prompt = build_holiday_batch_prompt(label, batch_holidays, today_str, holidays_ref)
            raw_batch = call_gemini_grounded(client, model_name, prompt)
            all_holiday_trips.extend(normalize_holiday_batch(raw_batch, batch_holidays, holidays_ref))

        order = {h["id"]: i for i, h in enumerate(holidays_ref["long_weekends"])}
        all_holiday_trips.sort(key=lambda x: order.get(x["id"], 999))

        payload = {
            "title": "ทริปไม่ต้องลางาน & หยุดยาว 2027 · BKK/DMK Direct (Trip.com)",
            "last_updated": now_bkk.isoformat(),
            "currency": "THB",
            "data_note": (
                "อัปเดตอัตโนมัติอ้างอิงจาก Trip.com · ครบทั้ง 13 ช่วงวันหยุดยาว 2027 · "
                "7 เมือง (กวางโจว ไทเป เกาสง อินชอน ปูซาน โตเกียว โอซาก้า) ทั้ง Low-cost และ Full Service — "
                "ราคาไป-กลับบินตรงโดยประมาณ กรุณากดปุ่ม Trip.com เพื่อเช็กราคาจริงก่อนจอง"
            ),
            "countries": COUNTRIES_META,
            "holiday_trips": all_holiday_trips,
        }

        errors = validate_deals(payload, holidays_ref)
        if errors:
            print("[error] Validation failed — existing data/deals.json was NOT modified:", file=sys.stderr)
            for e in errors:
                print(f"  - {e}", file=sys.stderr)
            return 1

        if args.dry_run:
            total_routes = sum(len(h["routes"]) for h in all_holiday_trips)
            print(
                f"[dry-run] Validation passed! holidays={len(all_holiday_trips)}, "
                f"routes={total_routes} (data/deals.json not modified)"
            )
            return 0

        atomic_write_json(DEALS_PATH, payload)
        total_routes = sum(len(h["routes"]) for h in all_holiday_trips)
        print(
            f"[ok] Updated {DEALS_PATH} atomically at {payload['last_updated']} "
            f"(holidays={len(all_holiday_trips)}, routes={total_routes})"
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] Update failed — existing data/deals.json was NOT modified: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
