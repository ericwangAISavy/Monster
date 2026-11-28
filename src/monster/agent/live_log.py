"""Live workflow log: every diagnostics event, appended as one JSON line as it happens.

`monster-watch` tails this file in a console window, so a task can be followed live without
asking an assistant to fetch diagnostics. Screenshots are never written; stored passwords
appear only as placeholders, as everywhere else models and diagnostics see them.
"""

import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024  # Rotated to live.1.jsonl beyond this.


class LiveLog:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def write(self, record):
        line = json.dumps({"t": round(time.time(), 3), **record}, ensure_ascii=False,
                          default=str) + "\n"
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                    self.path.replace(self.path.with_suffix(".1.jsonl"))
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
            except OSError:
                pass  # The live view is a convenience; a task never fails because of it.


SINK = None  # Set by the app to a LiveLog; RunDiagnostics writes every event to it.


def emit(record):
    sink = SINK
    if sink is not None:
        try:
            sink.write(record)
        except Exception:  # noqa: BLE001 - Never let the live view break a task.
            logger.debug("Could not write a live workflow event.")
