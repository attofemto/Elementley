"""Per-run sync telemetry. Counters only, never URLs, filenames or credentials."""

import logging
import time
from threading import Lock


class SyncProgress:
    _terminal = {"complete", "waiting", "error", "interrupted"}

    def __init__(self):
        self._lock = Lock()
        self._start = self._since = self._last = self._logged = time.monotonic()
        self._end = None
        self._ended_during = None
        self._phase = "connecting"
        self._totals = {}
        self._counts = dict(remote=0, missing=0, downloaded=0, ingested=0, uploaded=0, checked=0, files=0)

    def update(self, phase=None, **counts):
        with self._lock:
            if self._end is not None:
                return
            now = time.monotonic()
            changed = phase is not None and phase != self._phase
            if changed:
                self._totals[self._phase] = self._totals.get(self._phase, 0) + now - self._since
                if phase in self._terminal:
                    self._end, self._ended_during = now, self._phase
                self._phase, self._since = phase, now
            self._counts.update(counts)
            self._last = now
            # Transfers and SQLite ingestion alternate for every record.
            # Log milestones and periodic samples, not two lines per change.
            if (now - self._logged >= 10 or "missing" in counts or self._end is not None
                    or counts.get("ingested") == 1 or (changed and phase in {"scanning", "refreshing"})):
                self._logged = now
                logging.getLogger("uvicorn.error").info("Elementley sync %s", self._snapshot(now))

    def _snapshot(self, now):
        totals = self._totals.copy()
        duration = now - self._since
        totals[self._phase] = totals.get(self._phase, 0) + duration
        return dict(self._counts, phase=self._phase, ended_during=self._ended_during,
                    elapsed_seconds=round(now - self._start, 3),
                    idle_seconds=round(now - self._last, 3), phase_seconds=round(duration, 3),
                    timings={key: round(value, 3) for key, value in totals.items()})

    def snapshot(self):
        with self._lock:
            return self._snapshot(self._end if self._end is not None else time.monotonic())
