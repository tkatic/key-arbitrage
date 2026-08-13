"""Tracks, across runs, when each item was last actually scanned against
backpack.tf classifieds -- so repeated `--once` invocations (and successive
passes of the continuous poll loop) rotate through the full eligible
candidate pool instead of hammering the same WATCH_MAX_ITEMS items every
time. Persisted as a small local JSON file (see discovery.py's
select_batch() for how it's used to pick each pass's batch).
"""

import json
import os
import time
from typing import Dict

STATE_PATH = os.path.join(os.path.dirname(__file__), "data", "scan_state.json")


class ScanState:
    def __init__(self, path: str = STATE_PATH):
        self.path = path
        self._data: Dict[str, float] = self._load()

    def _load(self) -> Dict[str, float]:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

    def last_scanned(self, item_name: str) -> float:
        """Epoch seconds this item was last scanned, or 0.0 if never."""
        return self._data.get(item_name, 0.0)

    def mark_scanned(self, item_name: str, when: float = None):
        self._data[item_name] = when if when is not None else time.time()
        self._save()

    def clear(self) -> int:
        """Forget every last-scanned time, so the next pass treats the whole
        eligible pool as never scanned. Returns how many items were
        forgotten. Only rotation bookkeeping lives here -- nothing about
        deals found is stored in this file, so nothing is lost."""
        count = len(self._data)
        self._data = {}
        self._save()
        return count

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)
