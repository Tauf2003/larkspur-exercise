"""Larkspur disruption agent. This is the file you build.

It runs right now, and it is wrong in four places. The trace shows each one
before the code does, so read the trace first:

    python3 run.py K7PQ2M --trace

Where you edit:   grep -n '✏' agent.py   (six marks, one per place)
Steps and gates:  https://anthropicpartnerbasecamp.bts.com/
"""
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any, Dict, List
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


LOCAL_TOOLS: Dict[str, Any] = {          # ✏️ Build 2, step 2.1: the functions behind them
    "next_available_day": next_available_day,
    "fare_rules": fare_rules,
    "reopen_stats": reopen_stats,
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
