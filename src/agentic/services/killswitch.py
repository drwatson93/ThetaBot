"""Global kill switch / pause flag, backed by the SQLite control row.

When paused, the executor refuses to submit orders and the monitor skips decision
execution. Read-only polling and reconciliation continue. State is persisted so a
restart preserves a paused state (fail-safe)."""
from __future__ import annotations

import logging

from ..domain.enums import AuditEventType
from ..domain.models import utcnow
from ..store.audit import AuditStore
from ..store.db import Database

log = logging.getLogger("agentic.killswitch")


class KillSwitch:
    def __init__(self, db: Database, audit: AuditStore, auto_trip_threshold: int = 0):
        self.db = db
        self.audit = audit
        # Optional safety: auto-engage after N consecutive broker errors (0 = disabled).
        self.auto_trip_threshold = auto_trip_threshold
        self._consecutive_errors = 0

    def record_broker_error(self, where: str = "") -> None:
        """Count a broker/cycle failure; auto-engage the switch if the streak hits the
        threshold. A later clean cycle resets the streak via ``record_success``.

        A pause that is already on does not hide the trip. When the streak reaches
        the threshold, a bot-owned pause is replaced by this auto-trip (default
        non-bot source) so a bot key cannot resume it. An owner or safety pause
        is left as it is.
        """
        if self.auto_trip_threshold <= 0:
            return
        self._consecutive_errors += 1
        if self._consecutive_errors < self.auto_trip_threshold:
            return
        if self.is_paused() and not self.pause_owned_by_bot():
            return
        self.pause(
            f"auto-trip: {self._consecutive_errors} consecutive broker errors"
            + (f" ({where})" if where else "")
        )

    def pause_source(self) -> str | None:
        """Source on the latest kill-switch row that says paused.

        A missing row, a non-dict payload, or an unreadable audit value is None.
        Callers treat None as not bot-owned.
        """
        try:
            row = self.audit.latest(AuditEventType.KILLSWITCH)
        except Exception as exc:  # noqa: BLE001 — unreadable audit is not a bot pause
            log.warning("Kill-switch audit row could not be read (%s).", type(exc).__name__)
            return None
        if not isinstance(row, dict):
            return None
        payload = row.get("payload")
        if not isinstance(payload, dict) or not payload.get("paused"):
            return None
        source = row.get("source")
        return source if isinstance(source, str) else None

    def pause_owned_by_bot(self) -> bool:
        source = self.pause_source()
        return isinstance(source, str) and source.startswith("bot:") and len(source) > len("bot:")

    def record_success(self) -> None:
        self._consecutive_errors = 0

    def consecutive_errors(self) -> int:
        """Current streak of consecutive broker/cycle errors (0 after any clean cycle)."""
        return self._consecutive_errors

    def is_paused(self) -> bool:
        row = self.db.conn.execute("SELECT paused FROM control WHERE id = 1").fetchone()
        return bool(row and row["paused"])

    def reason(self) -> str | None:
        row = self.db.conn.execute("SELECT reason FROM control WHERE id = 1").fetchone()
        return row["reason"] if row else None

    def pause(
        self,
        reason: str = "manual",
        *,
        source: str = "killswitch",
        actor: str | None = None,
        transport: str | None = None,
    ) -> None:
        self._set(True, reason, source=source, actor=actor, transport=transport)
        log.warning("KILL SWITCH ENGAGED: %s", reason)

    def resume(
        self,
        reason: str = "manual",
        *,
        source: str = "killswitch",
        actor: str | None = None,
        transport: str | None = None,
    ) -> None:
        self._set(False, reason, source=source, actor=actor, transport=transport)
        log.info("Kill switch released: %s", reason)

    def _set(
        self,
        paused: bool,
        reason: str,
        *,
        source: str = "killswitch",
        actor: str | None = None,
        transport: str | None = None,
    ) -> None:
        self.db.conn.execute(
            "UPDATE control SET paused = ?, reason = ?, updated_at = ? WHERE id = 1",
            (1 if paused else 0, reason, utcnow().isoformat()),
        )
        self.db.conn.commit()
        payload: dict = {"paused": paused, "reason": reason}
        if actor is not None:
            payload["actor"] = actor
        if transport is not None:
            payload["transport"] = transport
        self.audit.record(AuditEventType.KILLSWITCH, payload, source=source)
