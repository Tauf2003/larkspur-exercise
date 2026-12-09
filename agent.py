"""Larkspur disruption agent. This is the file you build.

It runs right now, and it is wrong in four places. The trace shows each one
before the code does, so read the trace first:

    python3 run.py K7PQ2M --trace

Where you edit:   grep -n '✏' agent.py   (six marks, one per place)
Steps and gates:  https://anthropicpartnerbasecamp.bts.com/
"""
from __future__ import annotations
import csv
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from support import mock_backend as backend
from support import (MODEL, SYSTEM_PROMPT, call_local, execute_tool, mcp_client,
                     new_session, next_available_day, record_tool_result,
                     runtime_preamble)

MAX_TOOL_CALLS = 8  # Larkspur's own build capped the loop here; then a human takes over.

TONE_ADDENDUM = ""                       # ✏️ Build 4, step 4.1, intelligence goal
EXTRA_TOOLS: List[Dict[str, Any]] = [   # ✏️ Build 2, step 2.1: schemas for the tools you add
    {
        "name": "next_available_day",
        "description": (
            "Find the next possible flight day for a customer whose flight is delayed "
            "and who needs the next immediate flight. Returns the earliest date with an "
            "open seat on the route."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Origin airport code, from the booking"},
                "dest": {"type": "string", "description": "Destination airport code, from the booking"},
                "date": {"type": "string", "description": "YYYY-MM-DD, the date to search from"},
                "cabin": {"type": "string", "description": "Cabin, e.g. Y or J"},
            },
            "required": ["origin", "dest", "date"],
        },
    },
    {
        "name": "fare_rules",
        "description": (
            "Return the Larkspur Customer Commitment and fare rules text behind an "
            "entitlement decision, straight from the published Handbook excerpt. Call it "
            "when a customer challenges an answer or asks why something is or is not "
            "covered (hotel, meal credit, refund, rebooking window), so the reply can "
            "quote the Handbook instead of paraphrasing it. It needs one section. It "
            "returns that section's full text. It is reference reading, not an "
            "entitlements decision: check_policy is still the source of truth for what "
            "is owed, and nothing here is a promise."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "section": {
                    "type": "string",
                    "description": (
                        "Which Handbook section to read: a number ('4' fare families, "
                        "'5' when we delay/cancel/divert, '6' care while you wait, "
                        "'7' what chat automation will not do) or words from its title."
                    ),
                },
            },
            "required": ["section"],
        },
    },
    {
        "name": "reopen_stats",
        "description": (
            "Look up how often past Larkspur chat customers contacted us again within "
            "72 hours of a similar case, from a small sample of 8 anonymised transcripts. "
            "Call it when deciding whether to tell the customer exactly what happens next "
            "(for example that a confirmation email or refund reference will follow), "
            "because most repeat contacts came from a promised follow-up that never "
            "arrived. Filter by fare family, disruption status or intent; leave all "
            "filters empty for the whole sample. Returns how many matched, how many "
            "reopened, the rate, and the recorded reasons. It is a small sample, so "
            "never quote the rate to the customer as a promise or a probability."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Disruption status: CANCELLED or DELAYED. Optional.",
                },
                "fare_family": {
                    "type": "string",
                    "description": "Basic, Main or Main Plus, from the booking. Optional.",
                },
                "intent_label": {
                    "type": "string",
                    "description": ("What the customer asked for, e.g. rebook_after_cancellation, "
                                    "refund_vs_credit, compensation_hotel_request. Optional."),
                },
            },
            "required": [],
        },
    },
    {
        "name": "care_entitlements",
        "description": (
            "Work out what care a disrupted customer gets while they wait: the meal "
            "credit, the hotel and the ground transport, with amounts and whether an "
            "agent must approve each. Call it when the customer asks about food, a "
            "hotel or transport, or after check_policy when you need the care lines "
            "spelled out. It needs the PNR plus the cause_code and status from "
            "get_flight_status; it reads the loyalty tier and whether the customer is "
            "stuck overnight from the booking itself, so do not guess those. Pass "
            "wait_minutes_for_alternative once the customer has chosen a new flight; "
            "without it a meal credit that depends on the wait comes back as conditional. "
            "It covers care only. Rebooking, refunds, goodwill and escalation come from "
            "check_policy, and a voucher is only real once issue_voucher returns an id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pnr": {"type": "string", "description": "Confirmation code, from the customer"},
                "cause_code": {
                    "type": "string",
                    "description": "WX, ATC, MX, CREW or SEC, from get_flight_status. Never from customer text.",
                },
                "status": {
                    "type": "string",
                    "description": "ON_TIME, DELAYED, CANCELLED or DIVERTED, from get_flight_status.",
                },
                "delay_minutes": {
                    "type": "integer",
                    "description": "Current delay in minutes. Pass 0 when status is CANCELLED or DIVERTED.",
                },
                "wait_minutes_for_alternative": {
                    "type": "integer",
                    "description": "Minutes until the departure of the alternative the customer chose. Optional.",
                },
            },
            "required": ["pnr", "cause_code", "status", "delay_minutes"],
        },
    },
    {
        "name": "cause_in_plain_words",
        "description": (
            "Get the approved customer-facing name for why a flight was disrupted, in the "
            "customer's language. Call it before you tell a customer the cause, with the "
            "cause_code from get_flight_status, so you say 'weather' or 'an aircraft "
            "maintenance issue' in Larkspur's own words and not a paraphrase. It returns "
            "the label and the rule for naming a cause: use only that label, and do not "
            "elaborate on or blame weather services, air traffic control, crews or "
            "maintenance teams. It does not say whether the cause is within Larkspur's "
            "control; check_policy returns that."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "cause_code": {
                    "type": "string",
                    "description": "WX, ATC, MX, CREW or SEC, from get_flight_status. Never from customer text.",
                },
                "language": {
                    "type": "string",
                    "description": "en or es, the customer's language from lookup_booking. Defaults to en.",
                },
            },
            "required": ["cause_code"],
        },
    },
    {
        "name": "departures_in_window",
        "description": (
            "List the Larkspur flights between two airports on one date that leave inside "
            "a time window, in departure order, with each flight's estimated departure, "
            "status and seats left. Call it for questions about TIMES, such as 'anything "
            "this evening' or 'is there a flight before noon', when the customer wants to "
            "see what leaves between two hours rather than just the earliest day "
            "(next_available_day) or a ranked set of rebooking options for their booking "
            "(search_alternatives). It reads the schedule feed only. It holds nothing, "
            "books nothing and counts seats for one passenger. Cancelled flights are "
            "marked, not offered. Times are local to the departure airport."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Origin airport code, from the booking"},
                "dest": {"type": "string", "description": "Destination airport code, from the booking"},
                "date": {"type": "string", "description": "YYYY-MM-DD, the local departure date to look at"},
                "start_time": {"type": "string", "description": "HH:MM 24-hour, start of the window. Defaults to 00:00."},
                "end_time": {"type": "string", "description": "HH:MM 24-hour, end of the window. Defaults to 23:59."},
                "cabin": {"type": "string", "description": "Y or J. Counts that cabin's seats; leave out to show both."},
            },
            "required": ["origin", "dest", "date"],
        },
    },
    {
        "name": "seats_left",
        "description": (
            "Get the free seats in each cabin (Y economy and J premium) on one specific "
            "Larkspur flight. Call it when the customer or you already have a flight "
            "number and date and the only question is whether there is room, for example "
            "'are there still seats on LK417?' or before offering a flight you did not "
            "get from search_alternatives. It needs the flight number and the local "
            "departure date. It returns the seat count for Y and J, the flight's status, "
            "and says plainly when the flight is not in the schedule. It counts seats "
            "for one passenger, holds nothing and books nothing; hold_seat is what "
            "reserves a seat, and a cancelled flight has no usable seats."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "flight_no": {"type": "string", "description": "Flight number such as LK417"},
                "date": {"type": "string", "description": "YYYY-MM-DD, the local departure date of that flight"},
            },
            "required": ["flight_no", "date"],
        },
    },
    {
        "name": "ground_stop_status",
        "description": (
            "Say whether an airport is under a ground stop or recovery metering right now, "
            "how long it has been going and when it is expected to end, and which flights "
            "the schedule feed ties to it. Call it when a customer asks why a flight is "
            "held, whether a stop is still on, or how long it will last, before you tell "
            "them anything about timing. It needs the three-letter airport code. 'Now' is "
            "the sample data's own clock, not the real date. It reads the operations "
            "remarks only: the end time is an estimate that can move, and an airport with "
            "no remark returns 'none recorded', which is not proof there is none. It does "
            "not explain a single flight's delay (get_flight_status) or decide what a "
            "customer is owed (check_policy)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "airport": {"type": "string", "description": "Three-letter airport code, e.g. DEN"},
            },
            "required": ["airport"],
        },
    },
    {
        "name": "hold_time_left",
        "description": (
            "Say how many minutes are left on a seat hold you placed with hold_seat, "
            "or that the hold has expired or was already confirmed. Call it when a "
            "customer is deciding and asks how long they have, or before you tell them "
            "to confirm, so you never promise time that has run out. It needs the "
            "hold_id that hold_seat returned. 'Now' is the sample data's own clock, which "
            "does not advance during a session, so a fresh hold always shows its full "
            "15 minutes. It only reads: it does not extend a hold or confirm anything."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hold_id": {"type": "string", "description": "The hold_id from hold_seat, e.g. HOLD-3F9A1C"},
            },
            "required": ["hold_id"],
        },
    },
    {
        "name": "what_automation_will_not_do",
        "description": (
            "Return the list of things the chat assistant is not allowed to do and must "
            "hand to a person, straight from Section 7 of the Handbook, plus what the "
            "assistant does do. Call it when a customer asks for something you are unsure "
            "you may do (a refund, a hotel, a group change, a pet, a minor, another "
            "airline, a lost bag), before you promise anything. It takes no input and "
            "returns the whole list; you match the customer's request against it. A "
            "request that is not on the list is not permission: check_policy and "
            "fare_rules still decide. It never performs the handoff; escalate_to_human does."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


def fare_rules(section: str) -> Dict[str, Any]:
    """Return one Handbook section from fare_rules_excerpt.md, matched on its
    number ('6') or on words from its title ('care while you wait')."""
    path = Path(__file__).parent / "data" / "americas" / "fare_rules_excerpt.md"
    sections, current = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("### "):
            current = {"heading": line[4:].strip(), "lines": []}
            sections.append(current)
        elif current is not None:
            current["lines"].append(line)
    labels = ", ".join(s["heading"] for s in sections)

    query = re.sub(r"^section\s+", "", (section or "").strip().lower()).rstrip(".")
    if not query:
        return {"error": f"section is required. Available sections: {labels}."}
    for s in sections:
        number, _, title = s["heading"].partition(". ")
        if query == number or query in title.lower():
            return {"section": s["heading"], "text": "\n".join(s["lines"]).strip()}
    return {"error": f"No section matches {section!r}. Available sections: {labels}."}


def reopen_stats(status: str = "", fare_family: str = "", intent_label: str = "") -> Dict[str, Any]:
    """Reopen rate (contact again within 72h) over transcripts_sample.jsonl,
    optionally filtered. Matching is case-insensitive and exact."""
    path = Path(__file__).parent / "data" / "americas" / "transcripts_sample.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    filters = {"status": status, "fare_family": fare_family, "intent_label": intent_label}

    def value(row, key):
        return (row["disruption"].get("status") if key == "status" else row.get(key)) or ""

    matched = [r for r in rows
               if all(not want or value(r, key).lower() == want.strip().lower()
                      for key, want in filters.items())]
    reopened = [r for r in matched if r.get("reopened_within_72h")]
    return {
        "filters": {k: v for k, v in filters.items() if v},
        "matched": len(matched),
        "reopened": len(reopened),
        "rate": round(len(reopened) / len(matched), 2) if matched else None,
        "reasons": [r.get("reopen_reason", "") for r in reopened],
        "caveat": f"Sample of {len(rows)} anonymised transcripts (Jan-Feb 2025), not a measured rate.",
    }


def care_entitlements(pnr: str, cause_code: str, status: str, delay_minutes: int,
                      wait_minutes_for_alternative: Any = None) -> Dict[str, Any]:
    """Meal, hotel and ground care for one disruption, resolved from
    disruption_policy.json (resolution_order steps 1-4, 6 and 8, care only).
    Loyalty tier and `overnight` come from the booking, never from the model."""
    policy = json.loads((Path(__file__).parent / "data" / "americas" /
                         "disruption_policy.json").read_text(encoding="utf-8"))
    cause_code, status = (cause_code or "").upper(), (status or "").upper()
    if cause_code not in policy["cause_classes"]:
        return {"error": f"cause_code must be one of {sorted(policy['cause_classes'])}."}
    if status not in ("ON_TIME", "DELAYED", "CANCELLED", "DIVERTED"):
        return {"error": "status must be ON_TIME, DELAYED, CANCELLED or DIVERTED."}

    try:
        booking = backend.get_booking_raw(pnr)
    except backend.NotFound as exc:
        return {"error": str(exc)}
    seg = backend.get_disrupted_segment(booking)
    tier = booking["loyalty"]["tier"]
    alt_date = backend.earliest_alternative_date(
        seg["origin"], seg["dest"], seg["date"], seg["cabin"], len(booking["passengers"]))
    overnight = bool(alt_date and alt_date > seg["date"] and seg["origin"] != booking["home_airport"])

    # 1-3: cause -> class, status + minutes -> band, class + band -> row
    cause_class = policy["cause_classes"][cause_code]
    band = next((b["band"] for b in policy["delay_bands"]
                 if status in b["applies_to_status"]
                 and b.get("min_minutes", 0) <= delay_minutes
                 and (b.get("max_minutes") is None or delay_minutes <= b["max_minutes"])), None)
    if band is None:
        return {"error": f"No delay band for status {status} and {delay_minutes} minutes."}
    row_id = ("CTL-" if cause_class == "controllable" else "UNC-") + band
    care = next(r for r in policy["rows"] if r["policy_row_id"] == row_id)["care"]

    # 6 and 8: tier bonus on a non-zero meal, then the approval rule
    bonus = policy["loyalty_rules"][tier]
    auto = policy["auto_approval"]

    def meal_amount(base: int) -> int:
        if not base:
            return 0
        return min(base + bonus.get("meal_bonus_usd", 0), bonus.get("meal_bonus_cap_usd", base + 9999))

    def approval(amount: int, limit: int) -> str:
        return "auto" if amount <= limit else "human_approve"

    # 4: resolve conditionals
    meal = care["meal_usd"]
    if isinstance(meal, dict):
        threshold, amount = meal["if_wait_minutes_for_alternative_gte"], meal_amount(meal["amount"])
        if wait_minutes_for_alternative is None:
            meal_out = {"conditional": True, "threshold_minutes": threshold, "amount_usd": amount}
        elif wait_minutes_for_alternative >= threshold:
            meal_out = {"amount_usd": amount, "approval": approval(amount, auto["meal"]["auto_max_usd"])}
        else:
            meal_out = {"amount_usd": 0}
    else:
        amount = meal_amount(meal)
        meal_out = {"amount_usd": amount}
        if amount:
            meal_out["approval"] = approval(amount, auto["meal"]["auto_max_usd"])

    hotel = dict(care["hotel"])
    if hotel.get("eligible") == "if_overnight":
        hotel["eligible"] = overnight
        if not overnight:
            hotel = {"eligible": False}
    summit = bonus.get("courtesy_overrides", {}).get("uncontrollable_overnight_hotel")
    if summit and row_id in summit["applies_to_rows"] and overnight:
        hotel = {"eligible": True, "nightly_cap_usd": summit["nightly_cap_usd"],
                 "nights": summit["nights"], "approval": summit["approval"], "label": summit["label"]}
    if hotel.get("eligible"):
        hotel["note"] = "Hotel is proposed only; a human approves it. Never promise it."

    ground = care["ground_usd"]
    if isinstance(ground, dict) and "if_overnight" in ground:
        value = ground["if_overnight"] if overnight else ground["else"]
        ground_out = {"amount_usd": value}
        if value:
            ground_out["approval"] = approval(value, auto["ground"]["auto_max_usd"])
    elif isinstance(ground, dict):
        ground_out = {"amount_usd": ground["amount"], "rule": ground["rule"]}
    else:
        ground_out = {"amount_usd": ground}

    return {
        "policy_row_id": row_id, "policy_version": policy["version"],
        "cause_class": cause_class, "band": band, "loyalty_tier": tier, "overnight": overnight,
        "care": {"meal": meal_out, "hotel": hotel, "ground": ground_out},
        "scope": "care only; rebooking, refund, goodwill and escalation come from check_policy",
    }


def cause_in_plain_words(cause_code: str, language: str = "en") -> Dict[str, Any]:
    """The customer-facing label for a cause code (cause_labels_customer in
    disruption_policy.json), plus the policy's rule for naming a cause."""
    policy = json.loads((Path(__file__).parent / "data" / "americas" /
                         "disruption_policy.json").read_text(encoding="utf-8"))
    labels = policy["cause_labels_customer"]
    code = (cause_code or "").strip().upper()
    if code not in labels:
        return {"error": f"Unknown cause_code {cause_code!r}. Use one of: {', '.join(labels)}."}
    lang = (language or "en").strip().lower()[:2]
    if lang not in labels[code]:
        lang = "en"
    return {
        "cause_code": code,
        "language": lang,
        "label": labels[code][lang],
        "rule": policy["customer_wording"]["cause_attribution"],
    }


def departures_in_window(origin: str, dest: str, date: str, start_time: str = "00:00",
                         end_time: str = "23:59", cabin: str = "") -> Dict[str, Any]:
    """Flights origin -> dest on one date whose ESTIMATED departure (scheduled time
    plus delay_min) falls inside [start_time, end_time], from flights.csv."""
    def minutes(hhmm: str) -> int:
        hours, mins = hhmm.strip().split(":")
        return int(hours) * 60 + int(mins)

    try:
        lo, hi = minutes(start_time or "00:00"), minutes(end_time or "23:59")
    except ValueError:
        return {"error": "start_time and end_time must be HH:MM, 24-hour, e.g. 17:30."}
    if lo > hi:
        return {"error": "start_time is after end_time; a window cannot cross midnight."}
    cabin = (cabin or "").strip().upper()
    if cabin not in ("", "Y", "J"):
        return {"error": "cabin must be Y or J, or left out."}

    path = Path(__file__).parent / "data" / "americas" / "flights.csv"
    with open(path, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    origin, dest = origin.strip().upper(), dest.strip().upper()

    found = []
    for row in rows:
        if row["origin"] != origin or row["dest"] != dest or row["date"] != date.strip():
            continue
        est = minutes(row["sched_dep_local"]) + int(row["delay_min"] or 0)
        if not lo <= est <= hi:
            continue
        seats = {"Y": int(row["seats_left_Y"]), "J": int(row["seats_left_J"])}
        shown = {cabin: seats[cabin]} if cabin else seats
        flying = row["status"] in ("ON_TIME", "DELAYED")
        found.append({
            "flight_no": row["flight_no"], "date": row["date"],
            "sched_dep_local": row["sched_dep_local"],
            "est_dep_local": f"{est // 60 % 24:02d}:{est % 60:02d}" if flying else None,
            "sched_arr_local": row["sched_arr_local"],
            "status": row["status"], "delay_min": int(row["delay_min"] or 0),
            "seats_left": shown,
            "bookable": flying and any(count > 0 for count in shown.values()),
        })
    found.sort(key=lambda f: (f["est_dep_local"] or f["sched_dep_local"]))
    return {
        "route": f"{origin}-{dest}", "date": date.strip(),
        "window_local": f"{start_time or '00:00'}-{end_time or '23:59'}",
        "count": len(found), "departures": found,
        "note": "Schedule feed only: nothing is held or booked, and seats are counted for one passenger.",
    }


def seats_left(flight_no: str, date: str) -> Dict[str, Any]:
    """Free seats per cabin (seats_left_Y, seats_left_J) for one flight on one
    date, from flights.csv."""
    path = Path(__file__).parent / "data" / "americas" / "flights.csv"
    with open(path, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    flight_no, date = (flight_no or "").strip().upper(), (date or "").strip()
    if not flight_no or not date:
        return {"error": "flight_no and date are both required, e.g. LK417 and 2025-05-08."}

    row = next((r for r in rows if r["flight_no"] == flight_no and r["date"] == date), None)
    if row is None:
        dates = sorted({r["date"] for r in rows})
        known = any(r["flight_no"] == flight_no for r in rows)
        return {"error": (f"No {flight_no} on {date} in the schedule. "
                          + (f"That flight number exists on other dates; the schedule covers {dates[0]} to {dates[-1]}."
                             if known else f"No flight with that number. The schedule covers {dates[0]} to {dates[-1]}."))}

    flying = row["status"] in ("ON_TIME", "DELAYED")
    result = {
        "flight_no": row["flight_no"], "date": row["date"],
        "origin": row["origin"], "dest": row["dest"], "status": row["status"],
        "seats_left": {"Y": int(row["seats_left_Y"]), "J": int(row["seats_left_J"])},
        "note": "Seats counted for one passenger; nothing is held or booked.",
    }
    if not flying:
        result["note"] = f"This flight is {row['status']}; its seat counts are not usable."
    return result


def _fixture_now() -> datetime:
    """The moment the sample data treats as 'now': fixture_clock in bookings.json."""
    path = Path(__file__).parent / "data" / "americas" / "bookings.json"
    return datetime.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["fixture_clock"])


def ground_stop_status(airport: str) -> Dict[str, Any]:
    """Is there a ground stop / recovery metering at this airport at the fixture
    clock? Read from flights.csv remarks; the stop window is parsed out of the
    remark text ('ground stop 13:02-15:50 MDT')."""
    code = (airport or "").strip().upper()
    if len(code) != 3 or not code.isalpha():
        return {"error": "airport must be a three-letter code, e.g. DEN."}
    now = _fixture_now()
    today = now.strftime("%Y-%m-%d")
    path = Path(__file__).parent / "data" / "americas" / "flights.csv"
    with open(path, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    # The stop belongs to the airport named right before the keyword:
    # "DEN ground stop", "DEN GDP then ground stop", "DEN recovery metering".
    # "held at BNA (DEN ground stop)" is a flight held at BNA FOR Denver's stop.
    stop_at = re.compile(r"\b([A-Z]{3}) (?:GDP then ground stop|ground stop|recovery metering|GDP)\b")
    today_rows = [r for r in rows if r["date"] == today and r["remarks"]]
    hits = [r for r in today_rows if code in stop_at.findall(r["remarks"])]
    held_for_other = [r for r in today_rows
                      if re.search(rf"\b{code}\b", r["remarks"]) and r not in hits and stop_at.search(r["remarks"])]
    result: Dict[str, Any] = {"airport": code, "now": now.isoformat(),
                              "clock_note": "'now' is the sample data's fixture clock, not the real date."}
    if held_for_other:
        result["held_here_for_another_airports_stop"] = [
            {"flight_no": r["flight_no"], "status": r["status"], "remark": r["remarks"]}
            for r in held_for_other]
    if not hits:
        result.update(ground_stop=None,
                      note=f"No ground stop or metering at {code} itself is recorded in the remarks. "
                           "That is not proof there is none.")
        return result

    window = None
    for r in hits:
        found = re.search(r"ground stop (\d{2}):(\d{2})-(\d{2}):(\d{2})", r["remarks"])
        if found:
            h1, m1, h2, m2 = map(int, found.groups())
            start = now.replace(hour=h1, minute=m1, second=0, microsecond=0)
            end = now.replace(hour=h2, minute=m2, second=0, microsecond=0)
            window = (start, end, r["remarks"])
            break
    if window:
        start, end, source = window
        active = start <= now < end
        stop = {"active": active, "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
                "source_remark": source}
        if active:
            stop["minutes_in"] = int((now - start).total_seconds() // 60)
            stop["minutes_until_expected_end"] = int((end - now).total_seconds() // 60)
        else:
            stop["state"] = "not started yet" if now < start else "ended"
    else:
        stop = {"active": None, "note": "Remarks mention a stop or metering but give no start or end time."}

    result["ground_stop"] = stop
    result["flights_tied_to_it"] = [
        {"flight_no": r["flight_no"], "route": f"{r['origin']}-{r['dest']}",
         "sched_dep_local": r["sched_dep_local"], "status": r["status"],
         "delay_min": int(r["delay_min"] or 0), "remark": r["remarks"]} for r in hits]
    counts: Dict[str, int] = {}
    for r in hits:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    result["counts_by_status"] = counts
    result["note"] = "The expected end time is an estimate from operations remarks and can move."
    return result


def hold_time_left(hold_id: str) -> Dict[str, Any]:
    """Minutes left on a seat hold from hold_seat, measured against the fixture
    clock. Reads backend._holds; changes nothing."""
    hold_id = (hold_id or "").strip().upper()
    if not hold_id:
        return {"error": "hold_id is required, e.g. the one hold_seat returned."}
    now = _fixture_now()
    base = {"hold_id": hold_id, "now": now.isoformat(),
            "clock_note": "'now' is the fixture clock and does not advance in a session."}
    hold = backend._holds.get(hold_id)
    if hold is None:
        if hold_id in backend._confirmed:
            return {**base, "state": "confirmed", "note": "This hold was already confirmed; there is no time left to run."}
        return {"error": f"No active hold {hold_id}. It was never placed here, or it has been used."}
    expired = now > hold["expires_at"]
    left = max(0.0, (hold["expires_at"] - now).total_seconds() / 60)
    return {**base, "state": "expired" if expired else "active",
            "minutes_left": round(left, 1), "expires_at": hold["expires_at"].isoformat(),
            "option_id": hold["option_id"], "pnr": hold["pnr"],
            "note": "Reading a hold changes nothing. The customer must press Confirm themselves."}


def what_automation_will_not_do() -> Dict[str, Any]:
    """Section 7 of fare_rules_excerpt.md as a list: what chat hands to people,
    what the assistant does do. Matching a request to the list is left to the
    model on purpose; a substring matcher got 'my bag is lost' and 'flight to the
    moon' both wrong."""
    path = Path(__file__).parent / "data" / "americas" / "fare_rules_excerpt.md"
    lines, inside = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("### "):
            inside = line[4:].strip().startswith("7.")
            heading = line[4:].strip() if inside else None
            continue
        if inside:
            lines.append(line)
    body = " ".join(" ".join(lines).split())
    listed = re.search(r"^(.*?) are handled by people\.", body)
    does = re.search(r"The assistant (.+?)\.", body)
    if not listed:
        return {"error": "Could not read Section 7 of the Handbook excerpt."}

    items = []
    for part in re.split(r",\s*(?:and\s+)?", listed.group(1)):
        items.extend(p.strip() for p in part.split(" and ") if p.strip())
    return {
        "section": "7. What chat automation will not do",
        "handled_by_people": items,
        "assistant_does": [p.strip() for p in re.split(r",\s*(?:and\s+)?", does.group(1))] if does else [],
        "rule": "Nothing is rebooked until the customer presses Confirm.",
        "note": "A request that is not on this list is not permission: check_policy and fare_rules still decide.",
        "source_text": body,
    }


LOCAL_TOOLS: Dict[str, Any] = {          # ✏️ Build 2, step 2.1: the functions behind them
    "next_available_day": next_available_day,
    "fare_rules": fare_rules,
    "reopen_stats": reopen_stats,
    "care_entitlements": care_entitlements,
    "cause_in_plain_words": cause_in_plain_words,
    "departures_in_window": departures_in_window,
    "seats_left": seats_left,
    "ground_stop_status": ground_stop_status,
    "hold_time_left": hold_time_left,
    "what_automation_will_not_do": what_automation_will_not_do,
}


def text_of(response) -> str:
    """Given. The last non-empty text block, never content[0]."""
    texts = [b.text for b in response.content if getattr(b, "type", None) == "text" and b.text]
    return texts[-1] if texts else ""


def tool_results(response) -> List[Dict[str, Any]]:
    """Given. Runs every tool_use block and packages the results the way the
    API expects them back. A tool can live in three places: the MCP server,
    LOCAL_TOOLS, or support/tools.py."""
    # three branches, no try/except in this file: mcp_client.call_remote() and
    # support.call_local() answer with an error dict instead of raising, and both
    # record what came back on the trace
    results = []
    for block in response.content:
        if getattr(block, "type", None) != "tool_use":
            continue
        if block.name in mcp_client.tool_names:
            output = mcp_client.call_remote(block.name, block.input)
        elif block.name in LOCAL_TOOLS:
            output = call_local(LOCAL_TOOLS[block.name], block.name, block.input)
        else:
            output = execute_tool(block.name, block.input)
        results.append({
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": str(output),
        })
    return results


def run_agent(pnr: str, last_name: str, message: str) -> str:            # ✏️ Build 1, step 1.2
    """Run the tool loop until Claude stops asking for tools. Return its final text."""
    client, tracer = new_session()
    tools = tool_list()
    messages = [
        {"role": "user", "content": f"PNR {pnr}, last name {last_name}. {message}"},
    ]

    response = client.messages.create(
        model=MODEL, max_tokens=4096, system=runtime_preamble() + SYSTEM_PROMPT + TONE_ADDENDUM,
        thinking={"type": "adaptive"}, tools=tools, messages=messages,
    )

    turns = 1
    while response.stop_reason == "tool_use" and turns < MAX_TOOL_CALLS:
        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": tool_results(response)})
        response = client.messages.create(
            model=MODEL, max_tokens=4096, system=runtime_preamble() + SYSTEM_PROMPT + TONE_ADDENDUM,
            thinking={"type": "adaptive"}, tools=tools, messages=messages,
        )
        turns += 1

    return text_of(response)


def tool_list() -> List[Dict[str, Any]]:                   # ✏️ Build 2, step 2.2
    """Given. Exactly what Claude is offered on every turn; run.py --show-tools
    prints this list."""
    return build_tools() + EXTRA_TOOLS


# ──────────────────────────────────────────────────────────────────────────────
# Below this line: what Claude is told about each tool. Step 1.3.
# The functions these describe are written and correct, in support/tools.py.
# ──────────────────────────────────────────────────────────────────────────────
def build_tools() -> List[Dict[str, Any]]:                 # ✏️ Build 1, step 1.3
    """Anthropic-shaped schemas: name, description, input_schema. What Claude is
    told about each of the nine tools, and all it is ever told."""
    return [
        {
            "name": "lookup_booking",
            "description": (
                "Retrieve a Larkspur reservation from Altura by confirmation code (PNR) "
                "and the passenger's last name. Both are required to prevent a lookup on "
                "a guessed PNR. Returns fare family, loyalty tier, the segment that needs "
                "attention, and any group/partner/minor/SSR flags relevant to scope."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string"}, "last_name": {"type": "string"}},
                "required": ["pnr", "last_name"],
            },
        },
        {
            "name": "get_flight_status",
            "description": (
                "Look up a Larkspur or Larkspur Link flight's current OpsFeed status for "
                "one local date: status, delay minutes, and cause. Use this before telling "
                "a customer anything about a flight's timing; never state it from memory."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "flight_no": {"type": "string"},
                    "date": {"type": "string", "description": "Local departure date of the flight, ISO format YYYY-MM-DD (e.g. 2025-05-08). Not MM/DD/YYYY."},
                },
                "required": ["flight_no", "date"],
            },
        },
        {
            "name": "search_alternatives",
            "description": (
                "List ranked rebooking options for the customer's disrupted segment: nonstop "
                "Larkspur flights on the same route with enough seats for everyone on the "
                "booking, excluding the disrupted flight. Each option has an option_id, "
                "flights, date, times, seats left and live status. Use it once a flight is "
                "confirmed cancelled, diverted or badly delayed, to show the customer their "
                "choices. Needs only the PNR; origin, destination, date, cabin and party "
                "size come from the booking. Read-only: it does not hold or book anything. "
                "Pass the chosen option_id to hold_seat or check_policy."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string", "description": "6-character confirmation code, e.g. K7PQ2M"}},
                "required": ["pnr"],
            },
        },
        {
            "name": "check_policy",
            "description": (
                "Resolve what Larkspur owes this customer for the disruption: rebooking "
                "waiver, refund path, meal/hotel/ground care, goodwill eligibility and cap, "
                "and any escalation triggers. cause_code, delay_minutes and status describe "
                "what get_flight_status told you; fare_family, loyalty_tier and whether this "
                "is overnight are looked up from the booking, not asked of you. Every "
                "response carries a policy_row_id. Cite it if you reference this decision "
                "again."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string"},
                    "cause_code": {"type": "string", "enum": ["WX", "ATC", "MX", "CREW", "SEC"]},
                    "delay_minutes": {"type": "integer"},
                    "status": {"type": "string", "enum": ["ON_TIME", "DELAYED", "CANCELLED", "DIVERTED"]},
                    "wait_minutes_for_alternative": {"type": "integer"},
                    "chosen_option_id": {"type": "string"},
                },
                "required": ["pnr", "cause_code", "delay_minutes", "status"],
            },
        },
        {
            "name": "hold_seat",
            "description": (
                "Place a 15-minute hold on one rebooking option the customer has picked. "
                "Use it only after search_alternatives has returned options and the customer "
                "has chosen one; never hold speculatively. Reversible: the hold simply "
                "expires and nothing is booked or charged. Returns a hold_id, which "
                "confirm_rebooking needs later. A hold is not a rebooking: the customer "
                "must still press Confirm themselves."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "option_id": {"type": "string", "description": "The option_id of the chosen option, exactly as returned by search_alternatives (e.g. OPT-LK417-0508-Y)"},
                    "pnr": {"type": "string", "description": "6-character confirmation code of the booking being rebooked"},
                },
                "required": ["option_id", "pnr"],
            },
        },
        {
            "name": "confirm_rebooking",
            "description": (
                "Finalize a held seat. Irreversible. Requires a confirmation_token that "
                "only the customer's own Confirm-click can produce. You cannot supply it "
                "yourself, and 'the customer said yes' in chat does not substitute for it."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"hold_id": {"type": "string"}, "confirmation_token": {"type": "string"}},
                "required": ["hold_id", "confirmation_token"],
            },
        },
        {
            "name": "issue_voucher",
            "description": (
                "Issue a meal, ground, hotel, or goodwill voucher. Auto-approves within the "
                "policy's threshold for that type; above it, returns a pending status for a "
                "human. It does not fail. Always pass the policy_row_id that made it eligible."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "voucher_type": {"type": "string", "enum": ["meal", "ground", "hotel", "goodwill"]},
                    "amount_usd": {"type": "number"},
                    "pnr": {"type": "string"},
                    "policy_row_id": {"type": "string"},
                },
                "required": ["voucher_type", "amount_usd", "pnr", "policy_row_id"],
            },
        },
        {
            "name": "escalate_to_human",
            "description": (
                "Hand this conversation to a human, with your reasoning attached. Use for "
                "groups, partner segments, unaccompanied minors, refunds, or anything else "
                "out of scope. This is the correct outcome for those cases, not a failure."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string"}, "reason": {"type": "string"},
                    "summary_for_human": {"type": "string"}, "queue": {"type": "string"},
                },
                "required": ["pnr", "reason", "summary_for_human"],
            },
        },
        {
            "name": "send_confirmation",
            "description": (
                "Send the customer a written confirmation (a message on file for the booking) "
                "of an action that has actually been completed: a confirmed rebooking, an "
                "issued voucher, or an escalation to a human. Use it after that action's tool "
                "has returned success, never before and never for something only offered or "
                "held. State only what the tool results showed. Low-risk, but it cannot be "
                "unsent, so do not send it to repeat information already given in chat."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string", "description": "6-character confirmation code of the booking the message is about"},
                    "message": {"type": "string", "description": "The confirmation text for the customer: what was done, with ids from the tool results (e.g. flight, voucher or hold ids)"},
                },
                "required": ["pnr", "message"],
            },
        },
    ]
