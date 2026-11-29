"""Local persistent job history store with atomic writes and secret redaction."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from tripo_studio_mcp.security import redact_value

_MAX_JOBS = 200


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class JobStore:
    """Stores recent Tripo task submissions and status snapshots locally."""

    def __init__(self, state_dir: Path, *, max_entries: int = _MAX_JOBS) -> None:
        self._state_dir = Path(state_dir)
        self._path = self._state_dir / "jobs.json"
        self._max_entries = max(1, max_entries)

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        trimmed = entries[: self._max_entries]
        fd, raw_tmp = tempfile.mkstemp(prefix=".tripo_jobs_", suffix=".tmp", dir=str(self._state_dir))
        tmp_path = Path(raw_tmp)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(trimmed, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            os.replace(tmp_path, self._path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def record_submission(
        self,
        *,
        task_id: str,
        tool: str,
        endpoint: str,
        payload: dict[str, Any],
        pricing: dict[str, Any] | None = None,
        status: str = "queued",
    ) -> dict[str, Any]:
        """Insert or update a newly submitted task record."""
        now = _utc_now_iso()
        entry: dict[str, Any] = {
            "task_id": task_id,
            "tool": tool,
            "endpoint": endpoint,
            "status": status,
            "created_at": now,
            "updated_at": now,
            "pricing": redact_value(pricing) if pricing is not None else None,
            "payload": redact_value(payload),
            "downloaded_files": [],
        }
        entries = [item for item in self._load() if item.get("task_id") != task_id]
        entries.insert(0, entry)
        self._save(entries)
        return entry

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        output_keys: list[str] | None = None,
        downloaded_files: list[str] | None = None,
        task_type: str | None = None,
    ) -> dict[str, Any] | None:
        """Update an existing task entry (or create a lightweight stub if seen for the first time)."""
        entries = self._load()
        now = _utc_now_iso()
        for idx, item in enumerate(entries):
            if item.get("task_id") == task_id:
                updated = dict(item)
                if status is not None:
                    updated["status"] = status
                if task_type is not None:
                    updated["task_type"] = task_type
                if output_keys is not None:
                    updated["output_keys"] = sorted(set(output_keys))
                if downloaded_files is not None:
                    existing = list(updated.get("downloaded_files") or [])
                    for path_str in downloaded_files:
                        if path_str not in existing:
                            existing.append(path_str)
                    updated["downloaded_files"] = existing
                updated["updated_at"] = now
                entries.pop(idx)
                entries.insert(0, updated)
                self._save(entries)
                return updated

        stub: dict[str, Any] = {
            "task_id": task_id,
            "tool": None,
            "endpoint": None,
            "task_type": task_type,
            "status": status or "unknown",
            "created_at": now,
            "updated_at": now,
            "pricing": None,
            "payload": None,
            "output_keys": sorted(set(output_keys)) if output_keys else [],
            "downloaded_files": list(downloaded_files or []),
        }
        entries.insert(0, stub)
        self._save(entries)
        return stub

    def get(self, task_id: str) -> dict[str, Any] | None:
        for item in self._load():
            if item.get("task_id") == task_id:
                return item
        return None

    def list_recent(
        self,
        *,
        limit: int = 20,
        tool: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        entries = self._load()
        results: list[dict[str, Any]] = []
        for item in entries:
            if tool and item.get("tool") != tool:
                continue
            if status and item.get("status") != status:
                continue
            results.append(item)
            if len(results) >= limit:
                break
        return results
