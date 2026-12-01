"""On-disk result store: every paid response is saved before anything else can fail.

Layout under ``results/``::

    generations/<task>/<variant>/<target>/s01.json            one target response
    judgments/<task>/<variant>/<target>/s01__<judge>.json     one judge's grades
    calibration/<judge>/<task>/<reference>__r1.json           judge-on-reference checks
    errors.jsonl                                              calls that produced nothing usable

A file that exists and matches the current prompt/rubric hash is reused, so an
interrupted or repeated run never pays twice for the same call.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ResultStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._error_lock = threading.Lock()

    def generation_path(self, task_id: str, variant: str, target_slug: str, sample: int) -> Path:
        return self.root / "generations" / task_id / variant / target_slug / f"s{sample:02d}.json"

    def judgment_path(self, task_id: str, variant: str, target_slug: str, sample: int, judge_slug: str) -> Path:
        return self.root / "judgments" / task_id / variant / target_slug / f"s{sample:02d}__{judge_slug}.json"

    def calibration_path(self, judge_slug: str, task_id: str, reference: str, repeat: int) -> Path:
        return self.root / "calibration" / judge_slug / task_id / f"{reference}__r{repeat}.json"

    @staticmethod
    def read(path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            return None  # a corrupt file is treated as missing and regenerated

    @staticmethod
    def write(path: Path, record: dict) -> None:
        """Atomic write: a crash mid-write never leaves a half-written JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"schema_version": SCHEMA_VERSION, **record}
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def log_error(self, record: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"logged_at": utc_now(), **record}, ensure_ascii=False)
        with self._error_lock, open(self.root / "errors.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def iter_generations(self):
        base = self.root / "generations"
        if not base.exists():
            return
        for path in sorted(base.rglob("s*.json")):
            record = self.read(path)
            if record and record.get("kind") == "generation":
                yield record
