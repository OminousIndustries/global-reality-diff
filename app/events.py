"""SSE event-name constants and formatting helpers."""

from __future__ import annotations

import json
from typing import Any

# Event names streamed on GET/POST /api/diff/stream
EV_RUN_STARTED = "run_started"
EV_REGION_STATUS = "region_status"
EV_INSPECTOR_EVENT = "inspector_event"
EV_API_COUNTER = "api_counter"
EV_SCREENSHOT_READY = "screenshot_ready"
EV_SYNTHESIS_STARTED = "synthesis_started"
EV_SYNTHESIS_COMPLETE = "synthesis_complete"
EV_RUN_COMPLETE = "run_complete"
EV_RUN_ERROR = "run_error"

ALL_EVENTS: tuple[str, ...] = (
    EV_RUN_STARTED,
    EV_REGION_STATUS,
    EV_INSPECTOR_EVENT,
    EV_API_COUNTER,
    EV_SCREENSHOT_READY,
    EV_SYNTHESIS_STARTED,
    EV_SYNTHESIS_COMPLETE,
    EV_RUN_COMPLETE,
    EV_RUN_ERROR,
)


class _StreamEnd:
    """Sentinel pushed onto the queue to terminate the SSE generator."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "STREAM_END"


STREAM_END = _StreamEnd()


def sse_format(event: str, data: dict[str, Any]) -> str:
    """Render one Server-Sent Event frame."""
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


def sse_comment(text: str = "keep-alive") -> str:
    return f": {text}\n\n"


def parse_sse_stream(raw: str) -> list[dict[str, Any]]:
    """Parse a full ``text/event-stream`` body into ``{event, data}`` dicts.

    Used by the test-suite to assert on streamed events.
    """
    events: list[dict[str, Any]] = []
    current_event: str | None = None
    data_lines: list[str] = []
    for line in raw.splitlines():
        if line.startswith("event:"):
            current_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
        elif line.startswith(":"):
            continue  # comment / heartbeat
        elif line == "":
            if current_event is not None and data_lines:
                try:
                    parsed = json.loads("\n".join(data_lines))
                except json.JSONDecodeError:
                    parsed = {"_raw": "\n".join(data_lines)}
                events.append({"event": current_event, "data": parsed})
            current_event = None
            data_lines = []
    if current_event is not None and data_lines:
        try:
            parsed = json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            parsed = {"_raw": "\n".join(data_lines)}
        events.append({"event": current_event, "data": parsed})
    return events
