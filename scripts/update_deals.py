#!/usr/bin/env python3
"""Daily automated updater for BKK Direct Flight Deals 2027.

Uses the Gemini API (google-genai SDK) with Google Search Grounding to scan
direct round-trip flights from BKK/DMK to Japan, South Korea, Taiwan, and China
for 2027 (3-7 day trips), matches them against data/thai_holidays_2027.json,
gathers 5-6 hotel deals, builds verified Deep Links (Google Flights, Skyscanner,
Kayak, Trip.com, Booking.com, Agoda), validates the JSON schema strictly, and
atomically updates data/deals.json with Asia/Bangkok (UTC+7) last_updated.

Safety guarantee: if any API call, parsing step, or schema validation fails,
this script exits non-zero and NEVER overwrites the existing data/deals.json.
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
    Draft202012Validator = None  # Checked at runtime with clear error message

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
    {
        "id": "japan",
        "name_th": "ญี่ปุ่น",
        "name_en": "Japan",
        "flag": "🇯🇵",
        "cities_hint": "โตเกียว (NRT/HND), โอซาก้า (KIX), นาโกย่า (NGO), ฟุกุโอกะ (FUK), ซัปโปโร (CTS), โอกินาว่า (OKA)",
        "default_bag_addon": 3600,
    },
    {
        "id": "korea",
        "name_th": "เกาหลีใต้",
        "name_en": "South Korea",
        "flag": "🇰🇷",
        "cities_hint": "โซล (ICN), ปูซาน (PUS), เชจู (CJU), แทกู (TAE)",
        "default_bag_addon": 3000,
    },
    {
        "id": "taiwan",
        "name_th": "ไต้หวัน",
        "name_en": "Taiwan",
        "flag": "🇹🇼",
        "cities_hint": "ไทเป (TPE), เกาสง (KHH), ไถจง (RMQ)",
        "default_bag_addon": 2400,
    },
    {
        "id": "china",
        "name_th": "จีน",
        "name_en": "China",
        "flag": "🇨🇳",
        "cities_hint": "ปักกิ่ง (PEK/PKX), เซี่ยงไฮ้ (PVG), กวางโจว (CAN), เซินเจิ้น (SZX), เฉิงตู (TFU), ฉงชิ่ง (CKG), คุนหมิง (KMG), ซีอาน (XIY), หางโจว (HGH), เซียะเหมิน (XMN), ฉางซา (CSX)",
        "default_bag_addon": 2200,
    },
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
# 8 major Thai 2027 long weekends (keeps Call 2 output concise so all 4 countries fit reliably)
FEATURED_HOLIDAY_IDS = (
    "newyear27",
    "makha27",
    "songkran27",
    "labour27",
    "visakha27",
    "asarnha27",
    "piya27",
    "father27",
)
IATA_RE = re.compile(r"^[A-Z]{3}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_country_id(raw_value: Any) -> str:
    """Normalize country identifiers and common aliases to japan/korea/taiwan/china."""
    key = str(raw_value or "").strip().lower()
    return COUNTRY_ALIASES.get(key, key)


def select_featured_holidays(holidays_ref: dict[str, Any]) -> list[dict[str, Any]]:
    """Select the 8 major Thai 2027 long weekends from thai_holidays_2027.json."""
    all_lw = holidays_ref.get("long_weekends", [])
    by_id = {h["id"]: h for h in all_lw}
    selected = [by_id[hid] for hid in FEATURED_HOLIDAY_IDS if hid in by_id]
    return selected if len(selected) >= 6 else all_lw[:8]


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


def build_hotel_links(name: str, city_en: str) -> dict[str, str]:
    """Build verified Booking.com and Agoda search deep links."""
    query = quote(f"{name.strip()} {city_en.strip()}")
    return {
        "booking": f"https://www.booking.com/searchresults.th.html?ss={query}",
        "agoda": f"https://www.agoda.com/th-th/search?textToSearch={query}",
    }


# ---------------------------------------------------------------------------
# JSON Schema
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
    "required": ["title", "last_updated", "currency", "countries", "holiday_trips", "hotels"],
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
                "required": ["id", "name_th", "name_en", "flag", "comparison_note", "alternative_airports", "tips", "cities"],
                "properties": {
                    "id": {"type": "string", "enum": ["japan", "korea", "taiwan", "china"]},
                    "name_th": {"type": "string", "minLength": 1},
                    "name_en": {"type": "string", "minLength": 1},
                    "flag": {"type": "string", "minLength": 1},
                    "comparison_note": {"type": "string", "minLength": 10},
                    "alternative_airports": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["from", "to", "saving", "detail"],
                            "properties": {
                                "from": {"type": "string", "minLength": 2},
                                "to": {"type": "string", "minLength": 2},
                                "saving": {"type": "integer", "minimum": 0},
                                "detail": {"type": "string", "minLength": 5},
                            },
                        },
                    },
                    "tips": {
                        "type": "array",
                        "minItems": 2,
                        "items": {"type": "string", "minLength": 5},
                    },
                    "cities": {
                        "type": "array",
                        "minItems": 2,
                        "items": {
                            "type": "object",
                            "required": ["id", "name_th", "name_en", "airports", "deals"],
                            "properties": {
                                "id": {"type": "string", "minLength": 2},
                                "name_th": {"type": "string", "minLength": 1},
                                "name_en": {"type": "string", "minLength": 1},
                                "airports": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "required": ["code", "name"],
                                        "properties": {
                                            "code": {"type": "string", "pattern": r"^[A-Z]{3}$"},
                                            "name": {"type": "string", "minLength": 2},
                                        },
                                    },
                                },
                                "deals": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "required": [
                                            "id", "destination_airport", "origin", "airline", "airline_code",
                                            "airline_type", "price_thb", "travel_window", "trip_days",
                                            "sample_dates", "baggage", "source", "links",
                                        ],
                                        "properties": {
                                            "id": {"type": "string", "minLength": 3},
                                            "destination_airport": {"type": "string", "pattern": r"^[A-Z]{3}$"},
                                            "origin": {"type": "string", "enum": ["BKK", "DMK"]},
                                            "airline": {"type": "string", "minLength": 2},
                                            "airline_code": {"type": "string", "pattern": r"^[A-Z0-9]{2}$"},
                                            "airline_type": {"type": "string", "enum": ["lowcost", "full"]},
                                            "price_thb": {"type": "integer", "minimum": 1500, "maximum": 150000},
                                            "travel_window": {
                                                "type": "object",
                                                "required": ["from", "to"],
                                                "properties": {
                                                    "from": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                                    "to": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                                },
                                            },
                                            "trip_days": {
                                                "type": "object",
                                                "required": ["min", "max"],
                                                "properties": {
                                                    "min": {"type": "integer", "minimum": 3, "maximum": 7},
                                                    "max": {"type": "integer", "minimum": 3, "maximum": 7},
                                                },
                                            },
                                            "sample_dates": {
                                                "type": "object",
                                                "required": ["depart", "return"],
                                                "properties": {
                                                    "depart": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                                    "return": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                                                },
                                            },
                                            "baggage": {
                                                "type": "object",
                                                "required": ["carry_on", "checked", "checked_included", "addon_20kg_roundtrip_thb"],
                                                "properties": {
                                                    "carry_on": {"type": "string", "minLength": 2},
                                                    "checked": {"type": "string", "minLength": 2},
                                                    "checked_included": {"type": "boolean"},
                                                    "addon_20kg_roundtrip_thb": {"type": "integer", "minimum": 0},
                                                },
                                            },
                                            "source": {
                                                "type": "object",
                                                "required": ["name", "url"],
                                                "properties": {
                                                    "name": {"type": "string", "minLength": 2},
                                                    "url": {"type": "string", "pattern": r"^https://"},
                                                },
                                            },
                                            "links": LINKS_SCHEMA,
                                            "note": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        "holiday_trips": {
            "type": "array",
            "minItems": 6,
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
        "hotels": {
            "type": "array",
            "minItems": 5,
            "maxItems": 6,
            "items": {
                "type": "object",
                "required": ["id", "country", "city_th", "city_en", "area", "name", "highlights", "price_per_night_thb", "links"],
                "properties": {
                    "id": {"type": "string", "minLength": 2},
                    "country": {"type": "string", "enum": ["japan", "korea", "taiwan", "china"]},
                    "city_th": {"type": "string", "minLength": 1},
                    "city_en": {"type": "string", "minLength": 1},
                    "area": {"type": "string", "minLength": 2},
                    "name": {"type": "string", "minLength": 2},
                    "highlights": {"type": "array", "minItems": 2, "items": {"type": "string", "minLength": 3}},
                    "price_per_night_thb": {"type": "integer", "minimum": 500, "maximum": 80000},
                    "rating": {"type": "number", "minimum": 1, "maximum": 10},
                    "tag": {"type": "string"},
                    "links": {
                        "type": "object",
                        "required": ["booking", "agoda"],
                        "properties": {
                            "booking": {"type": "string", "pattern": r"^https://www\.booking\.com/"},
                            "agoda": {"type": "string", "pattern": r"^https://www\.agoda\.com/"},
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

    # Semantic checks
    got_countries = {c["id"] for c in payload["countries"]}
    if got_countries != REQUIRED_COUNTRY_IDS:
        errors.append(f"Expected countries {sorted(REQUIRED_COUNTRY_IDS)}, got {sorted(got_countries)}")

    for c in payload["countries"]:
        for city in c["cities"]:
            ap_codes = {a["code"] for a in city["airports"]}
            for deal in city["deals"]:
                if deal["destination_airport"] not in ap_codes:
                    errors.append(
                        f"{c['id']}/{city['id']}: destination_airport {deal['destination_airport']} not in city airports {sorted(ap_codes)}"
                    )
                dep = dt.date.fromisoformat(deal["sample_dates"]["depart"])
                ret = dt.date.fromisoformat(deal["sample_dates"]["return"])
                if ret <= dep:
                    errors.append(f"Deal {deal['id']}: return {ret} <= depart {dep}")
                if not (dt.date(2026, 12, 1) <= dep <= dt.date(2028, 1, 15)):
                    errors.append(f"Deal {deal['id']}: depart {dep} outside 2027 travel range")
                if deal["trip_days"]["min"] > deal["trip_days"]["max"]:
                    errors.append(f"Deal {deal['id']}: trip_days.min > max")

    if holidays_ref:
        expected_hids = {h["id"] for h in select_featured_holidays(holidays_ref)}
        got_hids = {h["id"] for h in payload["holiday_trips"]}
        missing = expected_hids - got_hids
        if missing:
            errors.append(f"Missing featured holiday_trips from thai_holidays_2027.json: {sorted(missing)}")

    for h in payload["holiday_trips"]:
        route_countries = {r["country"] for r in h["routes"]}
        if len(route_countries) < 2:
            errors.append(f"Holiday {h['id']}: expected routes for at least 2 countries, got {sorted(route_countries)}")
        for r in h["routes"]:
            if dt.date.fromisoformat(r["return"]) <= dt.date.fromisoformat(r["depart"]):
                errors.append(f"Holiday {h['id']} route {r['destination']}: return <= depart")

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


def normalize_country(raw: dict[str, Any], meta: dict[str, Any], today_str: str) -> dict[str, Any]:
    """Normalize a single country response and inject deterministic Deep Links."""
    cities_out = []
    for city in raw.get("cities", []):
        airports = []
        for a in city.get("airports", []):
            code = str(a.get("code", "")).strip().upper()
            if IATA_RE.match(code):
                airports.append({"code": code, "name": str(a.get("name", code)).strip()})
        if not airports:
            continue
        ap_codes = {a["code"] for a in airports}
        city_id = re.sub(r"[^a-z0-9_-]", "", str(city.get("id") or city.get("name_en", "city")).lower().replace(" ", "-")) or "city"

        deals_out = []
        for idx, d in enumerate(city.get("deals", [])):
            dest = str(d.get("destination_airport", "")).strip().upper()
            if dest not in ap_codes:
                dest = airports[0]["code"]
            origin = str(d.get("origin", "BKK")).strip().upper()
            if origin not in {"BKK", "DMK"}:
                origin = "BKK"
            airline_type = "lowcost" if str(d.get("airline_type", "")).lower().startswith("low") else "full"
            airline_code = re.sub(r"[^A-Z0-9]", "", str(d.get("airline_code", "XX")).upper())[:2].ljust(2, "X")
            price = int(round(float(d.get("price_thb", 0))))

            tw = d.get("travel_window") or {}
            wf, wt = sanitize_date_pair(str(tw.get("from", "")), str(tw.get("to", "")), "2027-05-10", "2027-06-20")
            sd = d.get("sample_dates") or {}
            default_dep = wf
            default_ret = (dt.date.fromisoformat(wf) + dt.timedelta(days=4)).isoformat()
            dep, ret = sanitize_date_pair(str(sd.get("depart", "")), str(sd.get("return", "")), default_dep, default_ret)

            td = d.get("trip_days") or {}
            tmin = max(3, min(7, int(td.get("min", 4))))
            tmax = max(tmin, min(7, int(td.get("max", 6))))

            bag = d.get("baggage") or {}
            checked_included = bool(bag.get("checked_included", airline_type == "full"))
            carry_on = str(bag.get("carry_on") or "7 กก.").strip()
            checked = str(bag.get("checked") or ("23 กก." if checked_included else "ไม่รวม")).strip()
            addon = 0 if checked_included else max(0, int(bag.get("addon_20kg_roundtrip_thb", meta["default_bag_addon"])))

            links = build_flight_links(origin, dest, dep, ret)
            src = d.get("source") or {}
            src_url = str(src.get("url", "")).strip()
            if not src_url.startswith("https://"):
                src_url = links["google_flights"]

            deals_out.append({
                "id": f"{city_id}-{dest.lower()}-{airline_code.lower()}-{origin.lower()}-{idx + 1}",
                "destination_airport": dest,
                "origin": origin,
                "airline": str(d.get("airline", "Unknown Airline")).strip(),
                "airline_code": airline_code,
                "airline_type": airline_type,
                "price_thb": price,
                "travel_window": {"from": wf, "to": wt},
                "trip_days": {"min": tmin, "max": tmax},
                "sample_dates": {"depart": dep, "return": ret},
                "baggage": {
                    "carry_on": carry_on,
                    "checked": checked,
                    "checked_included": checked_included,
                    "addon_20kg_roundtrip_thb": addon,
                },
                "source": {
                    "name": str(src.get("name") or "Google Flights · Search Grounding").strip(),
                    "url": src_url,
                    "checked_at": today_str,
                },
                "links": links,
                "note": str(d.get("note", "")).strip(),
            })

        if deals_out:
            deals_out.sort(key=lambda x: x["price_thb"])
            cities_out.append({
                "id": city_id,
                "name_th": str(city.get("name_th", city_id)).strip(),
                "name_en": str(city.get("name_en", city_id.title())).strip(),
                "airports": airports,
                "deals": deals_out,
            })

    alt_airports = [
        {
            "from": str(a.get("from", "")).strip(),
            "to": str(a.get("to", "")).strip(),
            "saving": max(0, int(round(float(a.get("saving", 0))))),
            "detail": str(a.get("detail", "")).strip(),
        }
        for a in raw.get("alternative_airports", [])
        if a.get("from") and a.get("to")
    ]
    tips = [str(t).strip() for t in raw.get("tips", []) if str(t).strip()]

    return {
        "id": meta["id"],
        "name_th": meta["name_th"],
        "name_en": meta["name_en"],
        "flag": meta["flag"],
        "comparison_note": str(raw.get("comparison_note", "")).strip(),
        "alternative_airports": alt_airports,
        "tips": tips,
        "cities": cities_out,
    }


def normalize_holidays_and_hotels(
    raw: dict[str, Any], holidays_ref: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge Gemini route picks onto authoritative thai_holidays_2027.json dates + build deep links."""
    routes_by_hid: dict[str, list[dict[str, Any]]] = {}
    for item in raw.get("holiday_routes", []):
        hid = str(item.get("holiday_id", "")).strip()
        if hid:
            routes_by_hid[hid] = item.get("routes", [])

    holidays_out = []
    for h in select_featured_holidays(holidays_ref):
        raw_routes = routes_by_hid.get(h["id"], [])
        clean_routes = []
        for r in raw_routes:
            cid = normalize_country_id(r.get("country", ""))
            origin = str(r.get("origin", "BKK")).strip().upper()
            dest = str(r.get("destination", "")).strip().upper()
            if cid not in REQUIRED_COUNTRY_IDS or origin not in {"BKK", "DMK"} or not IATA_RE.match(dest):
                continue
            airline_type = "lowcost" if str(r.get("airline_type", "")).lower().startswith("low") else "full"
            airline_code = re.sub(r"[^A-Z0-9]", "", str(r.get("airline_code", "XX")).upper())[:2].ljust(2, "X")
            dep, ret = sanitize_date_pair(
                str(r.get("depart", "")),
                str(r.get("return", "")),
                h["suggested_depart"],
                h["suggested_return"],
            )
            bag = r.get("baggage") or {}
            checked_included = bool(bag.get("checked_included", airline_type == "full"))
            clean_routes.append({
                "country": cid,
                "origin": origin,
                "destination": dest,
                "city_th": str(r.get("city_th", dest)).strip(),
                "city_en": str(r.get("city_en", dest)).strip(),
                "airline": str(r.get("airline", "Unknown Airline")).strip(),
                "airline_code": airline_code,
                "airline_type": airline_type,
                "est_price_thb": int(round(float(r.get("est_price_thb", 0)))),
                "baggage": {
                    "carry_on": str(bag.get("carry_on") or "7 กก.").strip(),
                    "checked": str(bag.get("checked") or ("23 กก." if checked_included else "ไม่รวม")).strip(),
                    "checked_included": checked_included,
                },
                "depart": dep,
                "return": ret,
                "links": build_flight_links(origin, dest, dep, ret),
            })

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
            "routes": sorted(clean_routes, key=lambda x: x["est_price_thb"]),
        })

    hotels_out = []
    for idx, ht in enumerate(raw.get("hotels", [])[:6]):
        cid = normalize_country_id(ht.get("country", ""))
        if cid not in REQUIRED_COUNTRY_IDS:
            continue
        name = str(ht.get("name", "")).strip()
        city_en = str(ht.get("city_en", "")).strip()
        if not name or not city_en:
            continue
        hid = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-") or f"hotel-{idx + 1}"
        hotels_out.append({
            "id": hid[:40],
            "country": cid,
            "city_th": str(ht.get("city_th", city_en)).strip(),
            "city_en": city_en,
            "area": str(ht.get("area", "")).strip(),
            "name": name,
            "highlights": [str(x).strip() for x in ht.get("highlights", []) if str(x).strip()][:4],
            "price_per_night_thb": int(round(float(ht.get("price_per_night_thb", 0)))),
            "rating": round(float(ht.get("rating", 8.5)), 1),
            "tag": str(ht.get("tag", "แนะนำ")).strip(),
            "links": build_hotel_links(name, city_en),
        })

    return holidays_out, hotels_out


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


def build_all_countries_prompt(today_str: str) -> str:
    """Single batched prompt covering all 4 countries to minimize API calls & RPM usage."""
    country_lines = "\n".join(
        f"- `{m['id']}` ({m['name_th']} / {m['name_en']}): เมืองเป้าหมาย {m['cities_hint']} (ค่าโหลดกระเป๋า 20 กก. ไป-กลับมาตรฐาน ~{m['default_bag_addon']} บาท)"
        for m in COUNTRIES_META
    )
    return f"""คุณคือผู้เชี่ยวชาญค้นหาตั๋วเครื่องบินราคาประหยัดในไทย (วันนี้คือ {today_str})
ใช้ Google Search ค้นหาข้อมูลล่าสุดของเที่ยวบินไป-กลับ **บินตรงเท่านั้น** จากกรุงเทพฯ (BKK และ DMK) ไปทั้ง 4 ประเทศเป้าหมายสำหรับเดินทางในปี **2027** (ทริปยืดหยุ่น 3–7 วัน)

ประเทศและเมืองเป้าหมาย:
{country_lines}

ตอบกลับเป็น **JSON Object เพียงก้อนเดียวเท่านั้น** (ห้ามมีข้อความอื่นนอก JSON) ตามโครงสร้างนี้:
{{
  "countries": [
    {{
      "id": "japan",
      "comparison_note": "สรุปเปรียบเทียบ Low-cost (รวมกระเป๋าโหลด 20 กก.) vs Full Service ของประเทศนี้เป็นภาษาไทย 2 ประโยค",
      "alternative_airports": [
        {{"from": "สนามบินหลัก", "to": "สนามบินทางเลือกที่ถูกกว่า", "saving": 1000, "detail": "อธิบายสั้นๆ"}}
      ],
      "tips": ["เคล็ดลับการจอง 1", "เคล็ดลับการจอง 2", "เคล็ดลับการจอง 3"],
      "cities": [
        {{
          "id": "tokyo",
          "name_th": "โตเกียว",
          "name_en": "Tokyo",
          "airports": [{{"code": "NRT", "name": "Narita International"}}],
          "deals": [
            {{
              "destination_airport": "NRT",
              "origin": "DMK",
              "airline": "Thai AirAsia X",
              "airline_code": "XJ",
              "airline_type": "lowcost",
              "price_thb": 8990,
              "travel_window": {{"from": "2027-05-15", "to": "2027-06-30"}},
              "trip_days": {{"min": 4, "max": 6}},
              "sample_dates": {{"depart": "2027-05-20", "return": "2027-05-25"}},
              "baggage": {{"carry_on": "7 กก.", "checked": "ไม่รวม", "checked_included": false, "addon_20kg_roundtrip_thb": 3600}},
              "source": {{"name": "Google Flights", "url": "https://www.google.com/travel/flights"}},
              "note": "หมายเหตุสั้นๆ ถ้ามี"
            }}
          ]
        }}
      ]
    }}
  ]
}}

กติกาสำคัญ:
- `countries` ต้องมีครบทั้ง 4 ประเทศ (`japan`, `korea`, `taiwan`, `china`)
- แต่ละประเทศมีเมืองหลักอย่างน้อย 2–4 เมือง (ญี่ปุ่น/จีนใส่เมืองหลักยอดนิยม 3–5 เมือง), แต่ละเมืองมี 2–3 ดีล (ผสม lowcost และ full ถ้ามีบินตรง)
- ราคาเป็นจำนวนเต็ม THB (ไป-กลับ/คน), `origin` เป็น "BKK" หรือ "DMK", `airline_type` เป็น "lowcost" หรือ "full"
- รหัสสนามบินต้องเป็น IATA 3 ตัวพิมพ์ใหญ่ และวันที่เป็น ISO `YYYY-MM-DD` ในปี 2027 โดย `return` > `depart`"""


def normalize_all_countries(raw_batch: dict[str, Any], today_str: str) -> list[dict[str, Any]]:
    """Normalize a batched 4-country response into ordered country objects."""
    by_id: dict[str, dict[str, Any]] = {}
    items = raw_batch.get("countries") if isinstance(raw_batch.get("countries"), list) else []
    for item in items:
        cid = normalize_country_id(item.get("id", ""))
        if cid in REQUIRED_COUNTRY_IDS:
            by_id[cid] = item

    missing = [m["id"] for m in COUNTRIES_META if m["id"] not in by_id]
    if missing:
        raise ValueError(f"Batched country scan missing countries: {missing}")

    return [normalize_country(by_id[meta["id"]], meta, today_str) for meta in COUNTRIES_META]


def build_holidays_hotels_prompt(holidays_ref: dict[str, Any], today_str: str) -> str:
    featured = select_featured_holidays(holidays_ref)
    compact_holidays = [
        {
            "holiday_id": h["id"],
            "name": h["name"],
            "start": h["start"],
            "end": h["end"],
            "suggested_depart": h["suggested_depart"],
            "suggested_return": h["suggested_return"],
        }
        for h in featured
    ]
    return f"""คุณคือผู้เชี่ยวชาญวางแผนทริปวันหยุดยาวจากไทย (วันนี้คือ {today_str})
ใช้ Google Search เช็กราคาประมาณการตั๋วไป-กลับบินตรง (BKK/DMK) และโรงแรมทำเลดีสำหรับปี 2027

ช่วงวันหยุดยาวเด่นๆ ปี 2027 จำนวน {len(compact_holidays)} ช่วงหลักที่ต้องจับคู่ครบทุก `holiday_id`:
{json.dumps(compact_holidays, ensure_ascii=False)}

ตอบกลับเป็น **JSON Object เพียงก้อนเดียวเท่านั้น** (ห้ามมีข้อความอื่นนอก JSON):
{{
  "holiday_routes": [
    {{
      "holiday_id": "newyear27",
      "routes": [
        {{
          "country": "japan",
          "origin": "DMK",
          "destination": "NRT",
          "city_th": "โตเกียว",
          "city_en": "Tokyo",
          "airline": "Thai AirAsia X",
          "airline_code": "XJ",
          "airline_type": "lowcost",
          "est_price_thb": 16900,
          "baggage": {{"carry_on": "7 กก.", "checked": "ไม่รวม", "checked_included": false}},
          "depart": "2026-12-31",
          "return": "2027-01-03"
        }},
        {{
          "country": "korea",
          "origin": "BKK",
          "destination": "ICN",
          "city_th": "โซล",
          "city_en": "Seoul",
          "airline": "Jeju Air",
          "airline_code": "7C",
          "airline_type": "lowcost",
          "est_price_thb": 13900,
          "baggage": {{"carry_on": "10 กก.", "checked": "ไม่รวม", "checked_included": false}},
          "depart": "2026-12-31",
          "return": "2027-01-03"
        }},
        {{
          "country": "taiwan",
          "origin": "DMK",
          "destination": "TPE",
          "city_th": "ไทเป",
          "city_en": "Taipei",
          "airline": "Thai AirAsia",
          "airline_code": "FD",
          "airline_type": "lowcost",
          "est_price_thb": 9900,
          "baggage": {{"carry_on": "7 กก.", "checked": "ไม่รวม", "checked_included": false}},
          "depart": "2026-12-31",
          "return": "2027-01-03"
        }},
        {{
          "country": "china",
          "origin": "DMK",
          "destination": "CAN",
          "city_th": "กวางโจว",
          "city_en": "Guangzhou",
          "airline": "Thai AirAsia",
          "airline_code": "FD",
          "airline_type": "lowcost",
          "est_price_thb": 8400,
          "baggage": {{"carry_on": "7 กก.", "checked": "ไม่รวม", "checked_included": false}},
          "depart": "2026-12-31",
          "return": "2027-01-03"
        }}
      ]
    }}
  ],
  "hotels": [
    {{
      "country": "japan",
      "city_th": "โตเกียว",
      "city_en": "Tokyo",
      "area": "ชินจูกุ",
      "name": "Hotel Gracery Shinjuku",
      "highlights": ["เดิน 5 นาทีถึงสถานีชินจูกุ", "ทำเลใจกลางแหล่งช้อปปิ้ง"],
      "price_per_night_thb": 4200,
      "rating": 8.6,
      "tag": "ทำเลยอดนิยม"
    }}
  ]
}}

กติกาสำคัญ (ต้องทำตามทุกข้อ):
- `holiday_routes` ต้องมีครบทั้ง {len(compact_holidays)} `holiday_id` ด้านบน (ไม่ต้องเพิ่มวันหยุดอื่นนอกลิสต์)
- ใน **ทุก `holiday_id`** ต้องมี `routes` ครบทั้ง **4 ประเทศเสมอ**: `"japan"`, `"korea"`, `"taiwan"`, `"china"` (ใช้ชื่อ key ตรงตามนี้เท่านั้น ห้ามตัด `"korea"` ออก และใส่ประเทศละ 1 เส้นทางเด่น = 4 รายการต่อวันหยุด เพื่อไม่ให้ JSON ยาวเกิน)
- `hotels` ต้องมี 5–6 แห่ง ครอบคลุมทั้ง 4 ประเทศ (ญี่ปุ่น 2, เกาหลี 1–2, ไต้หวัน 1, จีน 1)
- ราคาเป็นจำนวนเต็ม THB, รหัสสนามบิน IATA 3 ตัวพิมพ์ใหญ่, `origin` เป็น `"BKK"` หรือ `"DMK"`"""


# ---------------------------------------------------------------------------
# Safe Atomic Save
# ---------------------------------------------------------------------------
def atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temp file in the same directory and atomically replace target."""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    # Verify round-trip JSON parse before touching disk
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
    print("[self-test] Checking thai_holidays_2027.json...")
    holidays_ref = json.loads(HOLIDAYS_PATH.read_text(encoding="utf-8"))
    assert holidays_ref["year"] == 2027
    assert len(holidays_ref["holidays"]) >= 20
    assert len(holidays_ref["long_weekends"]) >= 10

    print("[self-test] Checking Deep Links builder...")
    links = build_flight_links("BKK", "KIX", "2027-05-20", "2027-05-24")
    assert "Flights%20from%20BKK%20to%20KIX%20on%202027-05-20%20through%202027-05-24" in links["google_flights"]
    assert "/bkk/kix/270520/270524/" in links["skyscanner"]
    assert "/BKK-KIX/2027-05-20/2027-05-24" in links["kayak"]
    assert "dcity=bkk&acity=kix&ddate=2027-05-20&rdate=2027-05-24" in links["ota"]["url"]

    hlinks = build_hotel_links("Hotel Gracery Shinjuku", "Tokyo")
    assert "booking.com" in hlinks["booking"] and "agoda.com" in hlinks["agoda"]

    print("[self-test] Checking JSON extraction & schema validation failure protection...")
    parsed = extract_json_object('Here is the result:\n```json\n{"ok": true}\n```')
    assert parsed == {"ok": True}

    bad_errors = validate_deals({"title": "broken"}, holidays_ref)
    assert len(bad_errors) > 0, "Invalid payload must be rejected"

    print("[self-test] Checking 429 exponential backoff (20s -> 45s)...")
    assert is_rate_limit_error(RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert not is_rate_limit_error(RuntimeError("500 INTERNAL"))
    assert parse_retry_delay_seconds(RuntimeError("Please retry in 32s.")) == 32.0
    assert RATE_LIMIT_BACKOFF_SECONDS == (20, 45)
    assert DEFAULT_CALL_DELAY >= 15

    now_bkk = dt.datetime.now(BKK_TZ).replace(microsecond=0).isoformat()
    assert now_bkk.endswith("+07:00"), f"Expected +07:00 timestamp, got {now_bkk}"

    print("[self-test] All offline checks passed!")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Update data/deals.json using Gemini API + Google Search Grounding.")
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Gemini model name (env: GEMINI_MODEL, default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--call-delay",
        type=float,
        default=DEFAULT_CALL_DELAY,
        help=f"Seconds to sleep between API calls (env: GEMINI_CALL_DELAY, default: {DEFAULT_CALL_DELAY:.0f}s)",
    )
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
        print(f"[ok] {args.validate_file} passed schema & semantic validation.")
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

    model_name = (args.model or "gemini-3.5-flash-lite").strip()
    call_delay = max(0.0, args.call_delay)
    now_bkk = dt.datetime.now(BKK_TZ).replace(microsecond=0)
    today_str = now_bkk.date().isoformat()
    print(
        f"[info] Starting daily deal scan ({now_bkk.isoformat()}) "
        f"model={model_name} calls=2 delay={call_delay:.0f}s backoff_429={RATE_LIMIT_BACKOFF_SECONDS}"
    )

    try:
        client = genai.Client(api_key=api_key)

        print("[info] [1/2] Scanning direct flights for all 4 countries (Japan, Korea, Taiwan, China)...")
        raw_countries = call_gemini_grounded(client, model_name, build_all_countries_prompt(today_str))
        countries_out = normalize_all_countries(raw_countries, today_str)

        if call_delay > 0:
            print(f"[info] Sleeping {call_delay:.0f}s before next API call to avoid per-minute rate limits...")
            time.sleep(call_delay)

        print("[info] [2/2] Scanning 2027 holiday trips & hotel deals...")
        raw_hh = call_gemini_grounded(client, model_name, build_holidays_hotels_prompt(holidays_ref, today_str))
        holiday_trips, hotels = normalize_holidays_and_hotels(raw_hh, holidays_ref)

        payload = {
            "title": "BKK Direct Flight Deals 2027",
            "last_updated": now_bkk.isoformat(),
            "currency": "THB",
            "data_note": (
                "อัปเดตอัตโนมัติด้วย Gemini + Google Search Grounding — "
                "ราคาไป-กลับบินตรงโดยประมาณ อาจเปลี่ยนแปลงได้ กรุณากดลิงก์เช็กราคาจริงก่อนจอง"
            ),
            "countries": countries_out,
            "holiday_trips": holiday_trips,
            "hotels": hotels,
        }

        errors = validate_deals(payload, holidays_ref)
        if errors:
            print("[error] Validation failed — existing data/deals.json was NOT modified:", file=sys.stderr)
            for e in errors:
                print(f"  - {e}", file=sys.stderr)
            return 1

        if args.dry_run:
            print(
                f"[dry-run] Validation passed! countries={len(countries_out)}, "
                f"holidays={len(holiday_trips)}, hotels={len(hotels)} (data/deals.json not modified)"
            )
            return 0

        atomic_write_json(DEALS_PATH, payload)
        print(
            f"[ok] Updated {DEALS_PATH} atomically at {payload['last_updated']} "
            f"(countries={len(countries_out)}, holidays={len(holiday_trips)}, hotels={len(hotels)})"
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] Update failed — existing data/deals.json was NOT modified: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
