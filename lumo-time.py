#!/usr/bin/env python3
"""lumo-time.py — a dependency-free MCP stdio time server.

Gives the assistant a verified clock: UTC ISO stamp, epoch seconds,
machine-local time, IANA zone, UTC offset, and the weekday — derived
programmatically, never by LLM calendar arithmetic.

Tools:
    get_time()          — machine timezone (UTC + local)
    get_time_in(zone)   — any IANA timezone (travel checks)

Zero dependencies. Requires Python 3.9+ (stdlib zoneinfo).

Register with an MCP client (e.g. Lumo desktop custom connector):
    command: python3 /path/to/lumo-time.py

Stdio transport: newline-delimited JSON-RPC 2.0 on stdin/stdout.
Nothing is written to stdout except protocol messages.
"""

import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SERVER_NAME = "lumo-time"
SERVER_VERSION = "1.0.2"
FALLBACK_PROTOCOL_VERSION = "2024-11-05"


def now_payload(tz) -> dict:
    """Build the canonical time payload for a tzinfo object.

    Accepts any tzinfo; the IANA name comes from ZoneInfo.key when
    available, otherwise the tzinfo's own repr (rare fixed-offset zones).
    """
    utc_now = datetime.now(timezone.utc)
    local_now = utc_now.astimezone(tz)
    dst_delta = local_now.dst()  # timedelta, or None if zone has no DST
    return {
        "epoch_seconds": int(utc_now.timestamp()),        # unambiguous anchor
        "utc_iso": utc_now.isoformat(timespec="seconds"), # UTC wall clock
        "utc_weekday": utc_now.strftime("%A"),
        "iana_timezone": getattr(tz, "key", str(tz)),
        "local_iso": local_now.isoformat(timespec="seconds"),
        "weekday": local_now.strftime("%A"),  # computed in code, never by the LLM
        "utc_offset_minutes": int(local_now.utcoffset().total_seconds()) // 60,
        "dst_active": bool(dst_delta) if dst_delta is not None else False,
    }


def make_error(code: int, message: str, req_id=None) -> dict:
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": code, "message": message}}


TOOL_DEFINITIONS = [
    {
        "name": "get_time",
        "description": (
            "Returns the current time as verified by this machine: epoch seconds, "
            "UTC ISO timestamp, machine-local ISO timestamp, IANA timezone, UTC "
            "offset, DST status, and the weekday (derived programmatically). "
            "Use this instead of guessing the date/time or weekday."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_time_in",
        "description": (
            "Like get_time, but for a specific IANA timezone given by name "
            "(e.g. 'Asia/Taipei', 'America/Los_Angeles'). Use for travel "
            "checks without geolocation or weather queries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {
                    "type": "string",
                    "description": "IANA timezone name, e.g. Asia/Taipei",
                }
            },
            "required": ["zone"],
            "additionalProperties": False,
        },
    },
]


def call_tool(name: str, args: dict):
    """Execute a tool. Returns (payload_dict, error_message_or_None)."""
    if name == "get_time":
        # Whatever tzinfo the system reports as local — ZoneInfo on macOS,
        # possibly a fixed-offset timezone elsewhere. Both are handled.
        local_tz = datetime.now(timezone.utc).astimezone().tzinfo
        return now_payload(local_tz), None
    if name == "get_time_in":
        zone = args.get("zone")
        if not isinstance(zone, str) or not zone.strip():
            return None, "Missing required argument: zone (IANA timezone name)"
        try:
            return now_payload(ZoneInfo(zone.strip())), None
        except ZoneInfoNotFoundError:
            hint = "Try an 'Area/Location' form, e.g. Asia/Taipei or America/Los_Angeles."
            return None, f"Unknown IANA timezone: {zone!r}. {hint}"
        except ValueError as exc:
            return None, f"Bad timezone {zone!r}: {exc}"
    return None, f"Unknown tool: {name}"


def handle(request: dict, requested_protocol: str) -> dict:
    """Dispatch one JSON-RPC request (non-notification)."""
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params", {}) or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "protocolVersion": requested_protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Time authority for this machine. Prefer get_time over "
                    "deriving date/time from context; use get_time_in for "
                    "other zones. Weekdays are computed in code — never "
                    "re-derive them yourself."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        payload, error = call_tool(name, args)
        if error is not None:
            return {
                "jsonrpc": "2.0", "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": error}],
                    "isError": True,
                },
            }
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "content": [{"type": "text",
                             "text": json.dumps(payload, indent=2)}],
                "isError": False,
            },
        }

    return make_error(-32601, f"Method not found: {method}", req_id)


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue  # unreadable line: skip, cannot route a response

        requested_protocol = FALLBACK_PROTOCOL_VERSION
        if message.get("method") == "initialize":
            requested_protocol = (
                (message.get("params") or {}).get(
                    "protocolVersion", FALLBACK_PROTOCOL_VERSION)
            )

        # Notifications (no id) get no reply — absorbs "notifications/initialized".
        if "id" not in message:
            continue

        try:
            response = handle(message, requested_protocol)
        except Exception as exc:  # defensive: never crash the stdio loop
            response = make_error(-32603, f"Internal error: {exc}",
                                  message.get("id"))

        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
