"""Progress of a run, as JSON lines on stdout.

The runner that started the Job reads the pod's log and forwards these lines to the platform:
one JSON object per line, with ``event`` and ``ts``. Anything else on stdout is plain log.

Events: ``start``, ``scan``, ``stage`` (a part begins: a day, or the whole input),
``part`` (a part ended: ok, no-products or failed), ``upload``, ``stac``, ``done``, ``error``.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

PREFIX_KEY = "event"


def emit(event: str, **fields: Any) -> dict[str, Any]:
    """Print one event and return it."""
    record = {"event": event, "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), **fields}
    sys.stdout.write(json.dumps(record, default=str) + "\n")
    sys.stdout.flush()
    return record


def parse(line: str) -> dict[str, Any] | None:
    """The event on a log line, or None for a plain log line."""
    line = line.strip()
    if not (line.startswith("{") and '"event"' in line):
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) and PREFIX_KEY in record else None
