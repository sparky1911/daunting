"""Thread-safe single-flight background task runner for dashboard manual triggers."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any, Callable


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DashboardTaskRunner:
    """Runs at most one background browser/pipeline action at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "status": "idle",
            "active_task": "",
            "active_detail": "",
            "started_at": "",
            "finished_at": "",
            "last_task": "",
            "last_detail": "",
            "last_result": None,
            "last_error": "",
        }
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(self, name: str, fn: Callable[[], Any], detail: str = "") -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self._state["status"] == "running":
                return False, dict(self._state)
            self._state.update(
                {
                    "status": "running",
                    "active_task": name,
                    "active_detail": detail,
                    "started_at": _utc_iso(),
                    "last_error": "",
                }
            )
            snapshot = dict(self._state)

        def _worker() -> None:
            result: Any = None
            err = ""
            try:
                result = fn()
            except Exception as exc:
                err = str(exc)
            finally:
                with self._lock:
                    self._state.update(
                        {
                            "status": "idle",
                            "active_task": "",
                            "active_detail": "",
                            "finished_at": _utc_iso(),
                            "last_task": name,
                            "last_detail": detail,
                            "last_result": result,
                            "last_error": err,
                        }
                    )

        thread = threading.Thread(target=_worker, name=f"dash-{name}", daemon=True)
        self._thread = thread
        thread.start()
        return True, snapshot
