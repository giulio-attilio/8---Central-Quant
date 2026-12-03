"""Persistent, account-wide capacity reservations for real entry orders.

This authority is intentionally separate from the PAPER ledgers and from the
lifetime clientOrderID ledger. It coordinates concurrent entry senders on one
verified persistent volume. An attempted send remains reserved across restart
until an exact terminal order snapshot and a complete account snapshot prove
that the slot is free.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from paper_state_storage import (
    open_paper_binary,
    paper_file_exists,
    write_paper_bytes_atomically,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - exercised on Windows only
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - exercised on POSIX only
    msvcrt = None


ACCOUNT_ENTRY_CAPACITY_VERSION = "ACCOUNT_ENTRY_CAPACITY_V1"
ACCOUNT_ENTRY_CAPACITY_STATE_NAME = "account_live_entry_capacity_v1.json"
ACCOUNT_ENTRY_CAPACITY_LOCK_NAME = "account_live_entry_capacity_v1.lock"
ACCOUNT_ENTRY_CAPACITY_MAX_BYTES = 256 * 1024
ACCOUNT_ENTRY_CAPACITY_MAX_ROWS = 128

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_SYMBOL = re.compile(r"^[A-Z0-9_:/.-]{1,64}$")
_ENTRY_THREAD_LOCK = threading.RLock()
_TERMINAL_ORDER_STATUSES = frozenset(
    {"closed", "canceled", "cancelled", "rejected", "expired"}
)


def _text(value: Any, pattern: re.Pattern[str]) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if pattern.fullmatch(value) else None


def _side(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    if normalized in {"LONG", "BUY"}:
        return "LONG"
    if normalized in {"SHORT", "SELL"}:
        return "SHORT"
    return None


def _symbol(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper().replace("/", "").replace("-", "")
    if normalized.endswith(":USDT"):
        normalized = normalized[:-5]
    return normalized if _SAFE_SYMBOL.fullmatch(normalized) else None


def _order_id(row: Mapping[str, Any]) -> str | None:
    for key in ("id", "orderId", "order_id"):
        value = row.get(key)
        if value is not None and not isinstance(value, bool):
            text = str(value).strip()
            if text and len(text) <= 128 and not any(ord(c) < 32 for c in text):
                return text
    return None


def _client_order_id(row: Mapping[str, Any]) -> str | None:
    for key in ("clientOrderId", "clientOrderID", "client_order_id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().upper()
    info = row.get("info")
    if isinstance(info, dict):
        for key in ("clientOrderId", "clientOrderID", "client_order_id"):
            value = info.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _position_identity(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
    symbol = row.get("symbol")
    side = row.get("side") or row.get("position_side") or row.get("positionSide")
    info = row.get("info")
    if isinstance(info, dict):
        symbol = symbol or info.get("symbol")
        side = side or info.get("positionSide")
    return _symbol(symbol), _side(side)


def _order_identity(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
    symbol = row.get("symbol")
    side = row.get("positionSide") or row.get("position_side") or row.get("side")
    info = row.get("info")
    if isinstance(info, dict):
        symbol = symbol or info.get("symbol")
        side = side or info.get("positionSide")
    return _symbol(symbol), _side(side)


def _default_data_dir() -> Path:
    configured = os.environ.get("CENTRAL_DATA_DIR") or os.environ.get("DATA_DIR")
    return Path(configured) if configured else Path("/data")


class AccountEntryCapacityAttempt:
    """Hold a cross-thread/process lock from capacity check through create_order."""

    def __init__(
        self,
        attempt: Mapping[str, Any],
        *,
        max_open_positions: Any,
        position_snapshot_reader: Callable[[], Any],
        open_orders_snapshot_reader: Callable[[], Any],
        order_snapshot_reader: Callable[[str, str], Any],
        data_dir: Path | None = None,
        data_root: Path = Path("/data"),
        require_mount: bool = True,
    ) -> None:
        self.attempt = dict(attempt or {})
        self.max_open_positions = max_open_positions
        self.position_snapshot_reader = position_snapshot_reader
        self.open_orders_snapshot_reader = open_orders_snapshot_reader
        self.order_snapshot_reader = order_snapshot_reader
        self.data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self.data_root = Path(data_root)
        self.require_mount = bool(require_mount)
        self.path = self.data_dir / ACCOUNT_ENTRY_CAPACITY_STATE_NAME
        self.lock_path = self.data_dir / ACCOUNT_ENTRY_CAPACITY_LOCK_NAME
        self.allowed = False
        self.result: dict[str, Any] = {
            "ok": False,
            "allowed": False,
            "status": "ACCOUNT_ENTRY_CAPACITY_NOT_STARTED",
            "persistent": False,
        }
        self._lock_handle = None
        self._file_locked = False
        self._entered = False
        self._thread_lock_held = False
        self._finalized = False
        self._row: dict[str, Any] | None = None
        self._state: dict[str, Any] | None = None

    def __enter__(self) -> "AccountEntryCapacityAttempt":
        _ENTRY_THREAD_LOCK.acquire()
        self._thread_lock_held = True
        try:
            self._lock_handle = open_paper_binary(
                self.lock_path,
                "a+b",
                data_root=self.data_root,
                require_mount=self.require_mount,
            )
            if fcntl is not None:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:
                self._lock_handle.seek(0, os.SEEK_END)
                if self._lock_handle.tell() == 0:
                    self._lock_handle.write(b"\0")
                    self._lock_handle.flush()
                self._lock_handle.seek(0)
                msvcrt.locking(
                    self._lock_handle.fileno(), msvcrt.LK_LOCK, 1
                )
            else:
                raise OSError("ACCOUNT_ENTRY_CAPACITY_FILE_LOCK_UNAVAILABLE")
            self._file_locked = True
            self._entered = True
            self._reserve_locked()
        except Exception as exc:
            self.result = {
                "ok": False,
                "allowed": False,
                "status": "ACCOUNT_ENTRY_CAPACITY_AUTHORITY_ERROR",
                "persistent": False,
                "error_type": type(exc).__name__,
            }
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            if self.allowed and not self._finalized:
                self.mark_unknown()
        finally:
            if self._lock_handle is not None:
                try:
                    if self._file_locked:
                        if fcntl is not None:
                            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
                        elif msvcrt is not None:
                            self._lock_handle.seek(0)
                            msvcrt.locking(
                                self._lock_handle.fileno(), msvcrt.LK_UNLCK, 1
                            )
                finally:
                    self._lock_handle.close()
            if self._thread_lock_held:
                _ENTRY_THREAD_LOCK.release()
                self._thread_lock_held = False
        return False

    def _validate_attempt(
        self, attempt: Mapping[str, Any] | None = None
    ) -> dict[str, str] | None:
        value = self.attempt if attempt is None else attempt
        if not isinstance(value, Mapping):
            return None
        client_order_id = _text(value.get("client_order_id"), _SAFE_ID)
        attempt_id = _text(value.get("attempt_id"), _SAFE_ID)
        symbol = _symbol(value.get("symbol"))
        side = _side(value.get("side"))
        if (
            client_order_id is None
            or attempt_id is None
            or symbol is None
            or side is None
        ):
            return None
        return {
            "client_order_id": client_order_id.upper(),
            "attempt_id": attempt_id,
            "symbol": symbol,
            "side": side,
        }

    def _load_state(self) -> dict[str, Any]:
        if not paper_file_exists(
            self.path,
            data_root=self.data_root,
            require_mount=self.require_mount,
        ):
            return {"version": ACCOUNT_ENTRY_CAPACITY_VERSION, "active": []}
        with open_paper_binary(
            self.path,
            "rb",
            data_root=self.data_root,
            require_mount=self.require_mount,
        ) as handle:
            if os.fstat(handle.fileno()).st_size > ACCOUNT_ENTRY_CAPACITY_MAX_BYTES:
                raise OSError("ACCOUNT_ENTRY_CAPACITY_STATE_TOO_LARGE")
            raw = handle.read(ACCOUNT_ENTRY_CAPACITY_MAX_BYTES + 1)
        if len(raw) > ACCOUNT_ENTRY_CAPACITY_MAX_BYTES:
            raise OSError("ACCOUNT_ENTRY_CAPACITY_STATE_TOO_LARGE")
        value = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(value, dict)
            or value.get("version") != ACCOUNT_ENTRY_CAPACITY_VERSION
            or not isinstance(value.get("active"), list)
            or len(value["active"]) > ACCOUNT_ENTRY_CAPACITY_MAX_ROWS
        ):
            raise ValueError("ACCOUNT_ENTRY_CAPACITY_STATE_INVALID")
        seen = set()
        for row in value["active"]:
            if not isinstance(row, dict):
                raise ValueError("ACCOUNT_ENTRY_CAPACITY_STATE_INVALID")
            validated = self._validate_attempt(row)
            status = row.get("status")
            if (
                validated is None
                or status not in {"SEND_STARTED", "ACKNOWLEDGED", "UNKNOWN"}
                or validated["attempt_id"] in seen
                or (
                    "position_observed" in row
                    and not isinstance(row.get("position_observed"), bool)
                )
            ):
                raise ValueError("ACCOUNT_ENTRY_CAPACITY_STATE_INVALID")
            seen.add(validated["attempt_id"])
        return value

    def _write_state(self) -> None:
        if self._state is None:
            raise OSError("ACCOUNT_ENTRY_CAPACITY_STATE_UNAVAILABLE")
        encoded = json.dumps(
            self._state, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        write_paper_bytes_atomically(
            self.path,
            encoded,
            data_root=self.data_root,
            require_mount=self.require_mount,
        )

    def _position_snapshot(self) -> tuple[int, list[dict[str, Any]]]:
        value = self.position_snapshot_reader()
        if not isinstance(value, dict) or value.get("ok") is not True:
            raise ValueError("POSITION_SNAPSHOT_UNAVAILABLE")
        count = value.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("POSITION_SNAPSHOT_INVALID")
        rows = value.get("open_items", [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("POSITION_SNAPSHOT_INVALID")
        return count, rows

    def _open_orders_snapshot(self) -> list[dict[str, Any]]:
        value = self.open_orders_snapshot_reader()
        if (
            not isinstance(value, dict)
            or value.get("ok") is not True
            or not isinstance(value.get("orders"), list)
            or any(not isinstance(row, dict) for row in value["orders"])
            or len(value["orders"]) > 100
        ):
            raise ValueError("OPEN_ORDERS_SNAPSHOT_UNAVAILABLE")
        return value["orders"]

    @staticmethod
    def _is_risk_increasing_order(row: Mapping[str, Any]) -> bool:
        # Exclude only when every present representation explicitly agrees that
        # the order is reduce-only. Conflicting, malformed, or absent evidence
        # must consume capacity.
        values = []
        for key in ("reduceOnly", "reduce_only"):
            if key in row:
                values.append(row[key])
        if "info" in row:
            info = row.get("info")
            if not isinstance(info, dict):
                return True
            for key in ("reduceOnly", "reduce_only"):
                if key in info:
                    values.append(info[key])
        return not values or any(value is not True for value in values)

    def _matching_open_order(
        self, row: Mapping[str, Any], orders: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        expected_id = row["client_order_id"].upper()
        expected_order_id = row.get("order_id")
        matches = [
            order
            for order in orders
            if _client_order_id(order) == expected_id
            or (expected_order_id and _order_id(order) == expected_order_id)
        ]
        if len(matches) > 1:
            raise ValueError("OPEN_ORDER_IDENTITY_AMBIGUOUS")
        return matches[0] if matches else None

    def _matching_position(
        self, row: Mapping[str, Any], positions: list[dict[str, Any]]
    ) -> bool:
        matches = []
        for position in positions:
            symbol, side = _position_identity(position)
            if symbol == row["symbol"] and side == row["side"]:
                matches.append(position)
        if len(matches) > 1:
            raise ValueError("POSITION_IDENTITY_AMBIGUOUS")
        return bool(matches)

    @staticmethod
    def _order_filled_amount(order: Mapping[str, Any]) -> float | None:
        value = order.get("filled")
        if value is None or isinstance(value, bool):
            return None
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(amount) or amount < 0:
            return None
        return amount

    def _reconcile_locked(
        self,
        state: dict[str, Any],
        position_count: int,
        positions: list[dict[str, Any]],
        orders: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int, bool, int]:
        active = []
        unresolved_count = 0
        changed = False
        conservative_position_count = position_count
        for original in state["active"]:
            row = dict(original)
            open_order = self._matching_open_order(row, orders)
            position_present = self._matching_position(row, positions)
            if position_present:
                if row.get("position_observed") is not True:
                    row["position_observed"] = True
                    changed = True
                active.append(row)
                # The reservation is known to represent a risk-increasing
                # ENTRY. If its matching open order is inconsistently marked
                # reduce-only, the position count covers the live position,
                # but the pending entry can still add exposure. Keep one more
                # slot reserved instead of trusting that contradictory flag.
                if open_order is not None and not self._is_risk_increasing_order(
                    open_order
                ):
                    unresolved_count += 1
                continue
            if open_order is not None:
                active.append(row)
                # A matching order belongs to a persisted ENTRY attempt. Its
                # identity proves it is not an unrelated reduce-only order;
                # contradictory exchange metadata must not make this attempt
                # disappear from the account-wide capacity calculation.
                if not self._is_risk_increasing_order(open_order):
                    unresolved_count += 1
                continue
            order_id = row.get("order_id")
            if not order_id:
                active.append(row)
                unresolved_count += 1
                continue
            snapshot = self.order_snapshot_reader(order_id, row["symbol"])
            if (
                not isinstance(snapshot, dict)
                or snapshot.get("ok") is not True
                or not isinstance(snapshot.get("order"), dict)
            ):
                active.append(row)
                unresolved_count += 1
                continue
            order = snapshot["order"]
            returned_order_id = _order_id(order)
            returned_client_id = _client_order_id(order)
            symbol, side = _order_identity(order)
            identity_ok = bool(
                returned_order_id == order_id
                and returned_client_id == row["client_order_id"].upper()
                and symbol == row["symbol"]
                and side == row["side"]
            )
            status = str(order.get("status") or "").strip().lower()
            filled = self._order_filled_amount(order)
            no_fill_proven = filled == 0
            filled_position_was_observed = row.get("position_observed") is True
            if identity_ok and status in _TERMINAL_ORDER_STATUSES:
                if no_fill_proven or filled_position_was_observed:
                    changed = True
                    continue
                if filled is not None and filled > 0:
                    # A position can open and close between capacity checks.
                    # Do not leave its slot reserved forever, but do not rely
                    # on the pre-order snapshot either: once the exact order is
                    # terminal, take a fresh complete position snapshot and
                    # release only if that exact symbol/side is still flat.
                    post_order_position_count, post_order_positions = (
                        self._position_snapshot()
                    )
                    conservative_position_count = max(
                        conservative_position_count,
                        post_order_position_count,
                    )
                    if not self._matching_position(row, post_order_positions):
                        changed = True
                        continue
            active.append(row)
            unresolved_count += 1
        if position_count < 0:
            raise ValueError("POSITION_SNAPSHOT_INVALID")
        return (
            active,
            unresolved_count,
            changed,
            conservative_position_count,
        )

    def _reserve_locked(self) -> None:
        attempt = self._validate_attempt()
        capacity = self.max_open_positions
        if (
            attempt is None
            or isinstance(capacity, bool)
            or not isinstance(capacity, int)
            or capacity < 1
            or capacity > ACCOUNT_ENTRY_CAPACITY_MAX_ROWS
        ):
            self.result = {
                "ok": False,
                "allowed": False,
                "status": "ACCOUNT_ENTRY_CAPACITY_INPUT_INVALID",
                "persistent": False,
            }
            return
        state = self._load_state()
        if any(
            row["attempt_id"] == attempt["attempt_id"]
            or row["client_order_id"].upper() == attempt["client_order_id"]
            for row in state["active"]
        ):
            self.result = {
                "ok": False,
                "allowed": False,
                "status": "ACCOUNT_ENTRY_CAPACITY_ATTEMPT_ALREADY_ACTIVE",
                "persistent": True,
            }
            return
        position_count, positions = self._position_snapshot()
        orders = self._open_orders_snapshot()
        (
            active,
            unresolved_count,
            changed,
            conservative_position_count,
        ) = self._reconcile_locked(
            state, position_count, positions, orders
        )
        risk_orders_count = sum(
            1 for order in orders if self._is_risk_increasing_order(order)
        )
        position_count = conservative_position_count
        used = position_count + risk_orders_count + unresolved_count
        state_changed = changed or len(active) != len(state["active"])
        state["active"] = active
        self._state = state
        if state_changed:
            self._write_state()
        if used >= capacity or len(active) >= ACCOUNT_ENTRY_CAPACITY_MAX_ROWS:
            self.result = {
                "ok": True,
                "allowed": False,
                "status": "ACCOUNT_ENTRY_CAPACITY_EXHAUSTED",
                "persistent": True,
                "open_positions": position_count,
                "risk_increasing_open_orders": risk_orders_count,
                "unresolved_entry_reservations": unresolved_count,
                "capacity": capacity,
            }
            return
        row = {
            **attempt,
            "status": "SEND_STARTED",
            "order_id": None,
            "position_observed": False,
        }
        state["active"].append(row)
        self._write_state()
        self._state = state
        self._row = row
        self.allowed = True
        self.result = {
            "ok": True,
            "allowed": True,
            "status": "ACCOUNT_ENTRY_CAPACITY_RESERVED",
            "persistent": True,
            "open_positions": position_count,
            "risk_increasing_open_orders": risk_orders_count,
            "unresolved_entry_reservations": unresolved_count,
            "capacity": capacity,
        }

    def _persist_row(self, *, status: str, order_id: str | None = None) -> bool:
        if not self.allowed or self._state is None or self._row is None:
            return False
        for row in self._state["active"]:
            if row.get("attempt_id") == self._row.get("attempt_id"):
                row["status"] = status
                if order_id:
                    row["order_id"] = order_id
                try:
                    self._write_state()
                except Exception:
                    return False
                self._finalized = True
                return True
        return False

    def acknowledge(self, *, order_id: Any, returned_identity_matches: bool) -> bool:
        normalized_order_id = None
        if order_id is not None and not isinstance(order_id, bool):
            candidate = str(order_id).strip()
            if candidate and len(candidate) <= 128 and not any(
                ord(char) < 32 for char in candidate
            ):
                normalized_order_id = candidate
        if not returned_identity_matches or normalized_order_id is None:
            persisted = self._persist_row(status="UNKNOWN")
            self.result.update(
                {
                    "ok": persisted,
                    "allowed": persisted,
                    "status": (
                        "ACCOUNT_ENTRY_CAPACITY_UNKNOWN"
                        if persisted
                        else "ACCOUNT_ENTRY_CAPACITY_PERSISTENCE_ERROR"
                    ),
                    "persistent": persisted,
                }
            )
            return False
        persisted = self._persist_row(
            status="ACKNOWLEDGED", order_id=normalized_order_id
        )
        self.result.update(
            {
                "ok": persisted,
                "allowed": persisted,
                "status": (
                    "ACCOUNT_ENTRY_CAPACITY_ACKNOWLEDGED"
                    if persisted
                    else "ACCOUNT_ENTRY_CAPACITY_PERSISTENCE_ERROR"
                ),
                "persistent": persisted,
            }
        )
        return persisted

    def mark_unknown(self) -> bool:
        persisted = self._persist_row(status="UNKNOWN")
        self.result.update(
            {
                "ok": persisted,
                "allowed": persisted,
                "status": (
                    "ACCOUNT_ENTRY_CAPACITY_UNKNOWN"
                    if persisted
                    else "ACCOUNT_ENTRY_CAPACITY_PERSISTENCE_ERROR"
                ),
                "persistent": persisted,
            }
        )
        return persisted

    def release_pre_send(self) -> bool:
        if not self.allowed or self._state is None or self._row is None:
            return False
        before = len(self._state["active"])
        self._state["active"] = [
            row
            for row in self._state["active"]
            if row.get("attempt_id") != self._row.get("attempt_id")
        ]
        if len(self._state["active"]) == before:
            return False
        try:
            self._write_state()
        except Exception:
            # The stale SEND_STARTED entry intentionally remains fail-closed.
            return False
        self._finalized = True
        self.allowed = False
        return True
