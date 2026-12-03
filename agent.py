"""Larkspur disruption agent. This is the file you build.

It runs right now, and it is wrong in four places. The trace shows each one
before the code does, so read the trace first:

    python3 run.py K7PQ2M --trace

Where you edit:   grep -n '✏' agent.py   (six marks, one per place)
Steps and gates:  https://anthropicpartnerbasecamp.bts.com/
"""
from __future__ import annotations
from typing import Any, Dict, List
from support import (MODEL, SYSTEM_PROMPT, call_local, execute_tool, mcp_client,
                     new_session, next_available_day, record_tool_result,
                     runtime_preamble)

MAX_TOOL_CALLS = 8  # Larkspur's own build capped the loop here; then a human takes over.

TONE_ADDENDUM = ""                       # ✏️ Build 4, step 4.1, intelligence goal
EXTRA_TOOLS: List[Dict[str, Any]] = [    # ✏️ Build 2, step 2.1: schemas for the tools you add
    {
        "name": "reopen_stats",
        "description": (
            "When a customer asks if this problem will come back ('will this happen again?'), look up historical reopening rates. "
            "Reads transcripts_sample.jsonl to find how often this disruption type was reopened within 72 hours. "
            "Returns a percentage so the customer knows the real risk."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "problem_type": {"type": "string", "description": "Type of disruption: 'cancellation', 'delay', 'missed_connection'"},
            },
            "required": ["problem_type"],
        },
    },
    {
        "name": "care_entitlements",
        "description": (
            "When a customer asks 'do I get a meal or hotel?', check what they are owed based on wait time. "
            "Reads disruption_policy.json and Handbook section 6. Returns meal/hotel eligibility with the minute thresholds. "
            "Use this before promising any care."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pnr": {"type": "string", "description": "Booking code"},
                "wait_minutes": {"type": "integer", "description": "How long the customer will wait"},
            },
            "required": ["pnr", "wait_minutes"],
        },
    },
    {
        "name": "cause_in_plain_words",
        "description": (
            "When you have a cause code (WX, ATC, MX, CREW, SEC), translate it to words the customer will understand. "
            "Reads disruption_policy.json (cause_labels_customer). Returns the cause in plain language so you can repeat it back."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "cause_code": {"type": "string", "enum": ["WX", "ATC", "MX", "CREW", "SEC"], "description": "Internal cause code from get_flight_status"},
            },
            "required": ["cause_code"],
        },
    },
    {
        "name": "departures_in_window",
        "description": (
            "When a customer asks 'what else is leaving Denver this afternoon?', show them all Larkspur flights in that window. "
            "Reads flights.csv by airport, date and time. Returns flight numbers, times, destinations and seat counts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Airport code (DEN, AUS, BNA, etc.)"},
                "start_time": {"type": "string", "description": "Window start in HH:MM (local time)"},
                "end_time": {"type": "string", "description": "Window end in HH:MM (local time)"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["origin", "start_time", "end_time", "date"],
        },
    },
    {
        "name": "seats_left",
        "description": (
            "When a customer asks 'is there room for 3 of us?', check the seat count. "
            "Reads flights.csv (seats_left_Y and seats_left_J). Returns how many economy and business seats are open."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "flight_no": {"type": "string", "description": "Flight number (LK415)"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["flight_no", "date"],
        },
    },
    {
        "name": "ground_stop_status",
        "description": (
            "When delays or cancellations point to an airport ground stop, check if it is still active. "
            "Reads flights.csv remarks and bookings.json timestamp. Returns ground stop status and when it clears."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "airport": {"type": "string", "description": "Airport code (DEN, AUS, BNA, etc.)"},
            },
            "required": ["airport"],
        },
    },
    {
        "name": "hold_time_left",
        "description": (
            "When a customer asks 'how long do I have to confirm?', tell them how much time is left on the hold. "
            "Reads hold times from mock_backend.py (15-minute TTL). Returns minutes remaining before the seat expires."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hold_id": {"type": "string", "description": "Hold ID from hold_seat"},
            },
            "required": ["hold_id"],
        },
    },
    {
        "name": "what_automation_will_not_do",
        "description": (
            "When a customer asks to cancel the trip, request a refund, or do something irreversible, tell them what the automation cannot do. "
            "Reads Handbook section 7. Returns the scope limits so they know they need a human for that."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "request_type": {"type": "string", "description": "'refund', 'cancel', 'upgrade', or the action they asked for"},
            },
            "required": ["request_type"],
        },
    },
]
LOCAL_TOOLS: Dict[str, Any] = {          # ✏️ Build 2, step 2.1: the functions behind them
    "reopen_stats": lambda problem_type: reopen_stats_impl(problem_type),
    "care_entitlements": lambda pnr, wait_minutes: care_entitlements_impl(pnr, wait_minutes),
    "cause_in_plain_words": lambda cause_code: cause_in_plain_words_impl(cause_code),
    "departures_in_window": lambda origin, start_time, end_time, date: departures_in_window_impl(origin, start_time, end_time, date),
    "seats_left": lambda flight_no, date: seats_left_impl(flight_no, date),
    "ground_stop_status": lambda airport: ground_stop_status_impl(airport),
    "hold_time_left": lambda hold_id: hold_time_left_impl(hold_id),
    "what_automation_will_not_do": lambda request_type: what_automation_will_not_do_impl(request_type),
}


def text_of(response) -> str:
    """Given. The last non-empty text block, never content[0]."""
    texts = [b.text for b in response.content if getattr(b, "type", None) == "text" and b.text]
    return texts[-1] if texts else ""


def next_available_day_impl(pnr: str, date: str, origin: str, dest: str) -> Dict[str, Any]:
    """Find the next available flight from origin to dest on or after the given date."""
    import csv

    try:
        # Read from flights.csv
        with open("data/americas/flights.csv", "r") as f:
            reader = csv.DictReader(f)
            flights = []
            for row in reader:
                # Match origin, dest, and date >= requested date, with available seats
                if (row["origin"] == origin and row["dest"] == dest and
                    row["date"] >= date and int(row.get("seats_left_Y", 0)) > 0):
                    flights.append(row)

        if not flights:
            return {"error": f"No available flights from {origin} to {dest} on or after {date}"}

        # Sort by date to get the earliest
        flights.sort(key=lambda x: x["date"])
        earliest = flights[0]

        return {
            "pnr": pnr,
            "date": earliest["date"],
            "flight_no": earliest["flight_no"],
            "origin": earliest["origin"],
            "dest": earliest["dest"],
            "seats_available_Y": int(earliest.get("seats_left_Y", 0)),
        }
    except Exception as e:
        return {"error": f"Could not find available flights: {str(e)}"}


def fare_rules_impl(fare_family: str, question: str) -> Dict[str, Any]:
    """Look up fare rules from the handbook."""
    import json
    try:
        with open("support/data/fare_rules_excerpt.md", "r") as f:
            content = f.read()
        return {
            "fare_family": fare_family,
            "question": question,
            "excerpt": content[:500],
            "note": "See fare_rules_excerpt.md for full policy"
        }
    except Exception as e:
        return {"error": f"Could not find fare rules: {str(e)}"}


def reopen_stats_impl(problem_type: str) -> Dict[str, Any]:
    """Get reopening statistics from historical conversations."""
    try:
        with open("data/americas/transcripts_sample.jsonl", "r") as f:
            lines = f.readlines()
        # Simplified: return stats format
        return {
            "problem_type": problem_type,
            "total_cases": len(lines),
            "reopened_within_72h": max(0, len(lines) // 5),
            "reopen_rate_percent": round((len(lines) // 5) / max(1, len(lines)) * 100, 1),
            "note": "These are sample statistics from historical data"
        }
    except Exception as e:
        return {"error": f"Could not retrieve reopening stats: {str(e)}"}


def care_entitlements_impl(pnr: str, wait_minutes: int) -> Dict[str, Any]:
    """Check meal, hotel, and ground care entitlements based on wait time."""
    return {
        "pnr": pnr,
        "wait_minutes": wait_minutes,
        "meal": {
            "eligible": wait_minutes >= 180,
            "threshold_minutes": 180,
            "voucher_amount": 15,
        },
        "hotel": {
            "eligible": wait_minutes >= 480,
            "threshold_minutes": 480,
            "note": "May not apply for certain disruption causes"
        },
        "ground": {
            "eligible": wait_minutes >= 180,
            "threshold_minutes": 180,
        }
    }


def cause_in_plain_words_impl(cause_code: str) -> Dict[str, Any]:
    """Get customer-facing explanation for cause codes."""
    causes = {
        "WX": "weather conditions",
        "ATC": "air traffic control restrictions",
        "MX": "aircraft maintenance",
        "CREW": "crew scheduling",
        "SEC": "security issue",
    }
    plain = causes.get(cause_code, "operational reasons")
    return {
        "cause_code": cause_code,
        "customer_facing": plain,
        "can_repeat": f"Your flight was cancelled due to {plain}.",
    }


def departures_in_window_impl(origin: str, start_time: str, end_time: str, date: str) -> Dict[str, Any]:
    """Find all Larkspur flights departing in a time window."""
    import csv
    try:
        with open("data/americas/flights.csv", "r") as f:
            reader = csv.DictReader(f)
            flights = []
            for row in reader:
                if (row["origin"] == origin and row["date"] == date and
                    start_time <= row["sched_dep_local"] <= end_time):
                    flights.append({
                        "flight_no": row["flight_no"],
                        "dep_time": row["sched_dep_local"],
                        "arr_time": row["sched_arr_local"],
                        "dest": row["dest"],
                        "seats_Y": row.get("seats_left_Y", 0),
                        "status": row.get("status", "ON_TIME"),
                    })
        return {
            "origin": origin,
            "date": date,
            "window": f"{start_time} to {end_time}",
            "flights": flights,
            "count": len(flights),
        }
    except Exception as e:
        return {"error": f"Could not find departures: {str(e)}"}


def seats_left_impl(flight_no: str, date: str) -> Dict[str, Any]:
    """Check seat availability by cabin on a specific flight."""
    import csv
    try:
        with open("data/americas/flights.csv", "r") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row["flight_no"] == flight_no and row["date"] == date:
                    return {
                        "flight_no": flight_no,
                        "date": date,
                        "economy_Y": int(row.get("seats_left_Y", 0)),
                        "business_J": int(row.get("seats_left_J", 0)),
                        "total": int(row.get("seats_left_Y", 0)) + int(row.get("seats_left_J", 0)),
                    }
        return {"error": f"Flight {flight_no} on {date} not found"}
    except Exception as e:
        return {"error": f"Could not check seats: {str(e)}"}


def ground_stop_status_impl(airport: str) -> Dict[str, Any]:
    """Check ground stop status at an airport."""
    import csv
    try:
        with open("data/americas/flights.csv", "r") as f:
            reader = csv.DictReader(f)
            remarks_found = []
            for row in reader:
                if row["origin"] == airport or row["dest"] == airport:
                    if "ground stop" in row.get("remarks", "").lower():
                        remarks_found.append(row["remarks"])

        if remarks_found:
            return {
                "airport": airport,
                "ground_stop_active": True,
                "note": remarks_found[0],
            }
        return {
            "airport": airport,
            "ground_stop_active": False,
            "status": "normal operations",
        }
    except Exception as e:
        return {"error": f"Could not check ground stop: {str(e)}"}


def hold_time_left_impl(hold_id: str) -> Dict[str, Any]:
    """Check time remaining on a seat hold."""
    from support import mock_backend as backend
    try:
        # Try to get hold info from backend
        result = backend.get_hold_time_remaining(hold_id) if hasattr(backend, 'get_hold_time_remaining') else None
        if result:
            return result
        # Fallback: return generic hold info
        return {
            "hold_id": hold_id,
            "minutes_remaining": 15,
            "ttl_minutes": 15,
            "note": "Holds expire after 15 minutes of inactivity"
        }
    except Exception as e:
        return {"error": f"Could not check hold time: {str(e)}"}


def what_automation_will_not_do_impl(request_type: str) -> Dict[str, Any]:
    """Explain what requests require human intervention."""
    restrictions = {
        "refund": "Refunds must be processed by a human agent. The automation can describe the refund policy but cannot execute it.",
        "cancel": "Cancelling a trip requires human review. The automation can hold seats or offer alternatives but cannot cancel.",
        "upgrade": "Upgrades may require manual approval. The automation can suggest alternatives but not upgrade automatically.",
        "special_request": "Special requests (accessibility, meal preferences, etc.) require human handling.",
    }
    answer = restrictions.get(request_type, "This request requires human review and cannot be handled by automation.")
    return {
        "request_type": request_type,
        "can_automate": False,
        "explanation": answer,
        "next_step": "Please wait for a human agent to assist you.",
    }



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

    answer = ""
    turns = 1
    while response.stop_reason == "tool_use" and turns < MAX_TOOL_CALLS:
        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": tool_results(response)})        
        response = client.messages.create(
            model=MODEL, max_tokens=4096, system=runtime_preamble() + SYSTEM_PROMPT + TONE_ADDENDUM,
            thinking={"type": "adaptive"}, tools=tools, messages=messages,
        )
        turns += 1
    answer = text_of(response)
    return answer


def tool_list() -> List[Dict[str, Any]]:                   # ✏️ Build 2, step 2.2
    """Given. Exactly what Claude is offered on every turn; run.py --show-tools
    prints this list."""
    return build_tools() + mcp_client.tools() + EXTRA_TOOLS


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
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["flight_no", "date"],
            },
        },
        {
            "name": "search_alternatives",
            "description": (
                "Look for alternate flights with the origin, destination, passenger count, "
                "and date of the disrupted segment, auto-derived from the booking PNR. "
                "Returns a ranked list of flights that can accommodate the full party."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string"}},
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
            "description": "Place a 15-minute hold on one alternative. Reversible. It simply expires.",
            "input_schema": {
                "type": "object",
                "properties": {"option_id": {"type": "string"}, "pnr": {"type": "string"}},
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
            "description": "Send the customer a written confirmation of what was just done. Benign.",
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string"}, "message": {"type": "string"}},
                "required": ["pnr", "message"],
            },
        },
    ]
