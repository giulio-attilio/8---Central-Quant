# paper_lifecycle.py
# CENTRAL QUANT — PAPER LIFECYCLE V1.1
# Versão: 2026-07-05-PAPER-LIFECYCLE-V1.1-PRICE-RECORDER
#
# Objetivo:
# - Gerenciar posições abertas pelo Paper Executor Integrated V2.
# - Simular TP50, breakeven, stop e fechamento.
# - NÃO chama corretora.
# - Atualiza o arquivo paper_integrated_positions.json.
# - Registra eventos em JSONL.
# - V1.1: grava eventos paper com entry/stop/exit/qty/pnl_pct/r_result explícitos,
#   permitindo que History, Closed Trades e Real PnL/R Mapper calculem PnL e R sem
#   depender de dados escondidos em before/after.
#
# Arquivo:
#   /opt/render/project/src/paper_lifecycle.py

import os
import json
import math
import time
import uuid
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, Optional

from paper_state_storage import (
    PAPER_STATE_LOCK,
    append_paper_text,
    ensure_paper_data_dir,
    paper_data_mount_verified,
    paper_file_exists,
    read_paper_text,
    read_paper_positions_state,
    resolve_paper_data_dir,
    write_json_atomically,
)
from falcon_paper_epoch_registry import (
    falcon_paper_epoch_isolation_required,
    epoch_json_loads,
    PAPER_DISASTER_REASON,
    epoch_disaster_stop_hit,
    falcon_paper_epoch_modes_are_paper,
    falcon_paper_epoch_stop_is_consistent,
    load_configured_active_falcon_paper_epoch_context,
)


VERSION = "2026-07-05-PAPER-LIFECYCLE-V1.1-PRICE-RECORDER"

DATA_DIR = resolve_paper_data_dir(__file__)
ensure_paper_data_dir(DATA_DIR)

PAPER_POSITIONS_FILE = DATA_DIR / "paper_integrated_positions.json"
PAPER_LIFECYCLE_LOG_FILE = DATA_DIR / "paper_lifecycle_log.jsonl"
_PAPER_LIFECYCLE_LOG_MAX_BYTES = 16 * 1024 * 1024

PAPER_LIFECYCLE_ENABLED = os.getenv("CENTRAL_PAPER_LIFECYCLE_ENABLED", "true").lower() == "true"
# Mantém integração segura com Super History. Se falhar, o lifecycle continua funcionando.
PAPER_LIFECYCLE_HISTORY_ENABLED = os.getenv("CENTRAL_PAPER_LIFECYCLE_HISTORY_ENABLED", "true").lower() in {
    "1", "true", "yes", "sim", "on"
}
_PAPER_LIFECYCLE_LOCK = PAPER_STATE_LOCK


def _falcon_paper_epoch_selection_present() -> bool:
    return falcon_paper_epoch_isolation_required(data_root=DATA_DIR)


def _is_quarantined_legacy_falcon_position(position: Dict[str, Any]) -> bool:
    return (
        str(position.get("bot") or "").strip().upper() == "FALCON"
        and _falcon_paper_epoch_selection_present()
    )


def _is_falcon_paper_epoch_position(position: Any, epoch_id: str) -> bool:
    return (
        isinstance(position, dict)
        and str(position.get("bot") or "").strip().upper() == "FALCON"
        and falcon_paper_epoch_modes_are_paper(position)
        and isinstance(epoch_id, str)
        and bool(epoch_id.strip())
        and position.get("paper_epoch_id") == epoch_id
    )


def _load_falcon_paper_epoch_context():
    if not _falcon_paper_epoch_selection_present():
        return None, None
    try:
        context = load_configured_active_falcon_paper_epoch_context(
            data_root=DATA_DIR
        )
    except Exception as exc:
        return None, type(exc).__name__
    if context is None:
        return None, "FALCON_PAPER_EPOCH_CONFIGURATION_INCOMPLETE"
    return context, None


def _now_br() -> str:
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


def _read_json(path: Path, default: Any) -> Any:
    if not paper_data_mount_verified(path):
        return default
    try:
        if not paper_file_exists(path):
            return default
        return json.loads(read_paper_text(path, encoding="utf-8"))
    except Exception:
        return default


def _read_positions_for_update(
    path: Path | None = None,
) -> tuple[Optional[list], Optional[str]]:
    """Read the canonical PAPER positions file without masking corruption."""
    positions_path = Path(path) if path is not None else PAPER_POSITIONS_FILE
    if not paper_data_mount_verified(positions_path):
        return None, "PAPER_DATA_MOUNT_NOT_VERIFIED"
    try:
        if not paper_file_exists(positions_path):
            return None, "PAPER_STATE_FILES_MISSING"
    except OSError:
        return None, "PAPER_DATA_MOUNT_NOT_VERIFIED"
    try:
        decode = epoch_json_loads if positions_path.parent.parent.name == "paper_epochs" else json.loads
        payload = decode(read_paper_text(positions_path, encoding="utf-8"))
    except Exception as exc:
        return None, f"PAPER_POSITIONS_READ_FAILED:{type(exc).__name__}"
    if not isinstance(payload, list) or any(
        not isinstance(position, dict)
        or position.get("status") not in {"OPEN", "CLOSED"}
        for position in payload
    ):
        return None, "PAPER_POSITIONS_INVALID_SCHEMA"
    return payload, None


def _write_json(path: Path, payload: Any) -> bool:
    """Durably replace JSON; report failures to the caller."""
    return write_json_atomically(path, payload)


def _append_jsonl(path: Path, payload: Dict[str, Any]) -> bool:
    if not paper_data_mount_verified(DATA_DIR) or not paper_data_mount_verified(path):
        return False
    try:
        append_paper_text(
            path,
            json.dumps(payload, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
        return True
    except Exception:
        return False


def _flush_falcon_paper_epoch_lifecycle_events_locked():
    epoch_context, context_error = _load_falcon_paper_epoch_context()
    if epoch_context is None:
        return {
            "ok": False,
            "status": context_error or "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE",
            "flushed_count": 0,
        }
    try:
        positions_path = epoch_context.state_path("paper_positions")
        log_path = epoch_context.state_path("lifecycle_log")
        positions, read_error = _read_positions_for_update(positions_path)
        if read_error:
            raise ValueError(read_error)
        if any(
            not _is_falcon_paper_epoch_position(position, epoch_context.epoch_id)
            for position in positions
        ):
            raise ValueError("FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID")
        if not paper_data_mount_verified(DATA_DIR) or not paper_data_mount_verified(log_path):
            raise OSError("PAPER_DATA_MOUNT_NOT_VERIFIED")
        if not paper_file_exists(log_path):
            raise FileNotFoundError("FALCON_PAPER_EPOCH_LIFECYCLE_LOG_MISSING")
        text = read_paper_text(
            log_path, encoding="utf-8", max_bytes=_PAPER_LIFECYCLE_LOG_MAX_BYTES
        )
        from paper_executor_integrated import validated_epoch_lifecycle_batch

        _, pending, persisted_ids = validated_epoch_lifecycle_batch(
            epoch_context.epoch_id, positions, text
        )
        if not pending:
            return {
                "ok": True,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_EMPTY",
                "flushed_count": 0,
                "events": [],
            }
        appended = []
        for event in pending:
            if event["event_id"] in persisted_ids:
                continue
            if not _append_jsonl(log_path, event):
                return {
                    "ok": False,
                    "status": "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_WRITE_FAILED",
                    "flushed_count": len(appended),
                    "pending_count": len(pending) - len(appended),
                    "events": pending,
                }
            appended.append(event)

        for position in positions:
            position.pop("_lifecycle_pending_events", None)
        if not _write_json(positions_path, positions):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_CLEAR_FAILED",
                "flushed_count": len(appended),
                "pending_count": len(pending),
                "events": pending,
            }
        return {
            "ok": True,
            "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_FLUSHED",
            "flushed_count": len(pending),
            "events": pending,
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": f"FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_INVALID:{type(exc).__name__}",
            "flushed_count": 0,
        }


def flush_falcon_paper_epoch_lifecycle_events():
    """Durably replay epoch lifecycle events before reporting manager readiness."""
    if not _falcon_paper_epoch_selection_present():
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_NOT_CONFIGURED",
            "flushed_count": 0,
        }
    with _PAPER_LIFECYCLE_LOCK:
        return _flush_falcon_paper_epoch_lifecycle_events_locked()


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None:
            return default
        if isinstance(value, str):
            value = value.strip().replace("%", "").replace(",", ".")
            if value == "":
                return default
        return float(value)
    except Exception:
        return default


def _first(position: Dict[str, Any], keys, default=None):
    if not isinstance(position, dict):
        return default
    for key in keys:
        value = position.get(key)
        if value is not None and value != "":
            return value
    return default


def _normalize_side(side: Any) -> Optional[str]:
    s = str(side or "").upper().strip()
    if s in {"BUY", "LONG"}:
        return "LONG"
    if s in {"SELL", "SHORT"}:
        return "SHORT"
    return None


def _normalize_symbol(symbol: Any) -> str:
    s = str(symbol or "").upper().strip()
    if not s:
        return ""
    return s.replace("/USDT:USDT", "USDT").replace("/USDT", "USDT").replace(":USDT", "").replace("-", "")


def _entry_price(position: Dict[str, Any]) -> Optional[float]:
    return _safe_float(_first(position, ["entry", "entrada", "entry_price", "avg_entry_price", "open_price"]))


def _stop_initial(position: Dict[str, Any]) -> Optional[float]:
    return _safe_float(_first(position, ["sl_initial", "initial_sl", "initial_stop", "stop_initial", "stop", "sl"]))


def _stop_current(position: Dict[str, Any]) -> Optional[float]:
    return _safe_float(_first(position, ["sl_current", "stop_current", "stop_atual", "stop", "sl", "sl_initial"]))


def _quantity(position: Dict[str, Any]) -> Optional[float]:
    if position.get("paper_epoch_id") and isinstance(position.get("simulated_disaster_stop"), dict):
        return _safe_float(position["simulated_disaster_stop"].get("quantity"))
    return _safe_float(_first(position, ["qty", "quantity", "size", "amount", "contracts", "position_size"]))


def _pnl_pct(position: Dict[str, Any], price: float) -> Optional[float]:
    entry = _entry_price(position)
    side = _normalize_side(position.get("side"))

    if not entry or entry <= 0 or price <= 0:
        return None

    if side == "LONG":
        return round(((price - entry) / entry) * 100, 4)

    if side == "SHORT":
        return round(((entry - price) / entry) * 100, 4)

    return None


def _r_result(position: Dict[str, Any], price: float) -> Optional[float]:
    entry = _entry_price(position)
    sl_initial = _stop_initial(position)
    side = _normalize_side(position.get("side"))

    if not entry or not sl_initial or entry <= 0 or sl_initial <= 0 or price <= 0:
        return None

    risk = abs(entry - sl_initial)
    if risk <= 0:
        return None

    if side == "LONG":
        return round((price - entry) / risk, 4)

    if side == "SHORT":
        return round((entry - price) / risk, 4)

    return None


def _hit_tp50(position: Dict[str, Any], price: float) -> bool:
    tp50 = _safe_float(position.get("tp50"))
    side = _normalize_side(position.get("side"))

    if not tp50 or price <= 0:
        return False

    if side == "LONG":
        return price >= tp50

    if side == "SHORT":
        return price <= tp50

    return False


def _hit_stop(position: Dict[str, Any], price: float) -> bool:
    sl = _stop_current(position)
    side = _normalize_side(position.get("side"))

    if not sl or price <= 0:
        return False

    if side == "LONG":
        return price <= sl

    if side == "SHORT":
        return price >= sl

    return False


def _move_to_breakeven(position: Dict[str, Any]) -> Dict[str, Any]:
    entry = _entry_price(position)
    if entry:
        position["sl_current"] = entry
        position["breakeven"] = True
        position["last_update"] = _now_br()
    return position


def _event_name_for_history(paper_event_name: str) -> str:
    """
    Traduz eventos paper para nomes que o Super History já entende.
    O evento paper original continua preservado em paper_event/raw_event.
    """
    event_name = str(paper_event_name or "").upper().strip()
    mapping = {
        "PAPER_TP50_HIT": "TP50_HIT",
        "PAPER_BREAKEVEN_SET": "BREAKEVEN",
        "PAPER_TRADE_CLOSED": "TRADE_CLOSED",
        "PAPER_PRICE_UPDATED": "PAPER_PRICE_UPDATED",
    }
    return mapping.get(event_name, event_name or "EVENT")


def _build_lifecycle_event(
    event_name: str,
    pos: Dict[str, Any],
    before: Dict[str, Any],
    price: float,
    close_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Cria evento completo e plano.
    V1.1: campos críticos ficam no topo do payload para serem lidos por:
    - history_manager.normalize_payload
    - closed_trades.jsonl
    - real_pnl_r_mapper
    - outcome/adaptive learning
    """
    now = _now_br()
    epoch = time.time()
    side = _normalize_side(pos.get("side")) or str(pos.get("side") or "").upper().strip()
    symbol = _normalize_symbol(pos.get("symbol") or pos.get("pair") or pos.get("ativo"))
    entry = _entry_price(pos)
    sl_initial = _stop_initial(pos)
    sl_current = _stop_current(pos)
    exit_price = _safe_float(pos.get("exit_price") or price)
    pnl_pct = _safe_float(pos.get("pnl_pct"))
    r_result = _safe_float(pos.get("r_result"))

    # Para eventos de preço/TP/BE ainda abertos, price é o último preço. Para fechamento,
    # exit_price é explicitamente igual ao preço de fechamento.
    history_event = _event_name_for_history(event_name)
    is_closed = history_event == "TRADE_CLOSED"

    event = {
        "event": history_event,
        "event_type": history_event,
        "paper_event": event_name,
        "raw_event": event_name,
        "version": VERSION,
        "generated_at": now,
        "created_at": now,
        "epoch": epoch,
        "source": "paper_lifecycle",
        "mode": "PAPER",
        "trade_id": pos.get("trade_id"),
        "position_id": pos.get("position_id") or pos.get("trade_id"),
        "bot": pos.get("bot"),
        **(
            {"paper_epoch_id": pos.get("paper_epoch_id")}
            if pos.get("paper_epoch_id") not in (None, "")
            else {}
        ),
        "setup": pos.get("setup") or pos.get("signal_type") or pos.get("strategy"),
        "symbol": symbol,
        "side": side,
        "status": pos.get("status"),
        "price": price,
        "last_price": price,
        "entry": entry,
        "entry_price": entry,
        "entrada": entry,
        "stop": sl_initial,
        "sl": sl_initial,
        "sl_initial": sl_initial,
        "initial_sl": sl_initial,
        "sl_current": sl_current,
        "stop_current": sl_current,
        "tp50": _safe_float(pos.get("tp50")),
        "tp50_hit": bool(pos.get("tp50_hit")),
        "tp50_price": _safe_float(pos.get("tp50_price")),
        "breakeven": bool(pos.get("breakeven")),
        "qty": _quantity(pos),
        "quantity": _quantity(pos),
        "pnl_pct": pnl_pct,
        "result_pct": pnl_pct,
        "r_result": r_result,
        "result_r": r_result,
        "r": r_result,
        "close_reason": pos.get("close_reason") or close_reason,
        "reason": pos.get("close_reason") or close_reason,
        "entry_time": pos.get("entry_time") or pos.get("opened_at") or pos.get("created_at"),
        "opened_at": pos.get("opened_at") or pos.get("entry_time") or pos.get("created_at"),
        "entry_epoch": _safe_float(pos.get("entry_epoch") or pos.get("opened_epoch")),
        "closed_at": pos.get("closed_at"),
        "closed_epoch": _safe_float(pos.get("closed_epoch")),
        # The private epoch outbox is transport state, not part of the public
        # lifecycle snapshot. Keeping it out also prevents a later event in
        # the same cycle from recursively embedding its siblings.
        "after": {
            key: value
            for key, value in pos.items()
            if key != "_lifecycle_pending_events"
        },
        "before": {
            key: value
            for key, value in (before or {}).items()
            if key != "_lifecycle_pending_events"
        },
    }

    if is_closed:
        event.update({
            "exit": exit_price,
            "exit_price": exit_price,
            "close_price": exit_price,
            "exit_time": pos.get("closed_at") or now,
            "closed_at": pos.get("closed_at") or now,
            "closed_epoch": _safe_float(pos.get("closed_epoch"), epoch),
            "closed": True,
            "result": "WIN" if (pnl_pct is not None and pnl_pct > 0) else ("LOSS" if (pnl_pct is not None and pnl_pct < 0) else "BREAKEVEN"),
        })
    else:
        event.update({
            "exit": None,
            "exit_price": None,
            "close_price": None,
            "closed": False,
        })

    return event


def _emit_history_event(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Envia evento ao Super History quando disponível.
    Falha aqui nunca pode quebrar o Paper Lifecycle.
    """
    if (
        _falcon_paper_epoch_selection_present()
        and str(event.get("bot") or "").strip().upper() == "FALCON"
    ):
        return {
            "ok": True,
            "skipped": True,
            "reason": "FALCON_EPOCH_SUPER_HISTORY_NOT_PARTITIONED",
        }
    if not PAPER_LIFECYCLE_HISTORY_ENABLED:
        return {"ok": True, "skipped": True, "reason": "PAPER_LIFECYCLE_HISTORY_DISABLED"}

    try:
        import history_manager
        if not hasattr(history_manager, "log_event"):
            return {"ok": False, "error": "history_manager.log_event ausente"}
        history_event = event.get("event") or event.get("event_type") or "EVENT"
        return history_manager.log_event(
            history_event,
            event,
            source="paper_lifecycle",
            trade_id=event.get("trade_id"),
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _lifecycle_epoch_positions(context, *, for_http):
    if not for_http:
        return read_paper_positions_state(context.state_path("paper_positions"))
    from paper_executor_integrated import confirmed_epoch_http_ledger

    ledger = confirmed_epoch_http_ledger(context)
    if ledger is None:
        return None, "FALCON_PAPER_EPOCH_LIFECYCLE_UNCONFIRMED"
    return ledger["positions"], "PAPER_STATE_FILES_PRESENT"


def paper_lifecycle_health(*, for_http=False) -> Dict[str, Any]:
    positions, state_files_status = read_paper_positions_state(PAPER_POSITIONS_FILE)
    try:
        state_files_present = paper_file_exists(PAPER_POSITIONS_FILE)
    except OSError:
        state_files_present = False
        state_files_status = "PAPER_DATA_MOUNT_NOT_VERIFIED"
    state_files_valid = state_files_status == "PAPER_STATE_FILES_PRESENT"
    epoch_configured = _falcon_paper_epoch_selection_present()
    epoch_context, epoch_context_error = _load_falcon_paper_epoch_context()
    epoch_positions = None
    epoch_state_files_status = "NOT_CONFIGURED"
    epoch_state_files_valid = not epoch_configured
    if epoch_configured and epoch_context is not None:
        try:
            epoch_positions, epoch_state_files_status = _lifecycle_epoch_positions(epoch_context, for_http=for_http)
            epoch_state_files_valid = (
                epoch_state_files_status == "PAPER_STATE_FILES_PRESENT"
                and isinstance(epoch_positions, list)
                and all(
                    _is_falcon_paper_epoch_position(position, epoch_context.epoch_id)
                    and falcon_paper_epoch_stop_is_consistent(position)
                    for position in epoch_positions
                )
            )
            if epoch_state_files_status == "PAPER_STATE_FILES_PRESENT" and not epoch_state_files_valid:
                epoch_state_files_status = "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID"
        except Exception as exc:
            epoch_positions = None
            epoch_state_files_status = f"FALCON_PAPER_EPOCH_STATE_READ_FAILED:{type(exc).__name__}"
            epoch_state_files_valid = False
    elif epoch_configured:
        epoch_state_files_status = epoch_context_error or "FALCON_PAPER_EPOCH_CONTEXT_UNAVAILABLE"
        epoch_state_files_valid = False

    quarantined_falcon = [
        p for p in positions
        if isinstance(p, dict)
        and p.get("status") == "OPEN"
        and _is_quarantined_legacy_falcon_position(p)
    ] if state_files_valid else []
    open_positions = [
        p for p in positions
        if isinstance(p, dict)
        and p.get("status") == "OPEN"
        and not _is_quarantined_legacy_falcon_position(p)
    ] if state_files_valid else None
    route_ready = not epoch_configured or (
        epoch_context is not None and epoch_state_files_valid
    )
    if state_files_valid and epoch_configured and route_ready:
        visible_open_positions = open_positions + [
            p for p in epoch_positions
            if isinstance(p, dict) and p.get("status") == "OPEN"
        ]
        visible_total_positions = (
            len(positions)
            - sum(
                1 for p in positions
                if isinstance(p, dict) and _is_quarantined_legacy_falcon_position(p)
            )
            + len(epoch_positions)
        )
    else:
        visible_open_positions = open_positions
        visible_total_positions = (
            len(positions)
            - sum(
                1 for p in positions
                if isinstance(p, dict) and _is_quarantined_legacy_falcon_position(p)
            )
            if state_files_valid and route_ready else None
        )

    # A shared-only count cannot stand in for an unverified active epoch.
    unconfirmed = for_http and epoch_configured and not route_ready
    if unconfirmed:
        visible_open_positions = None
    return {
        "ok": not unconfirmed and bool(not PAPER_LIFECYCLE_ENABLED or (state_files_valid and route_ready)),
        "module": "paper_lifecycle",
        "loaded": True,
        "version": VERSION,
        "generated_at": _now_br(),
        "enabled": PAPER_LIFECYCLE_ENABLED,
        "history_enabled": PAPER_LIFECYCLE_HISTORY_ENABLED,
        "state_files_present": state_files_present,
        "state_files_valid": state_files_valid,
        "state_files_status": state_files_status,
        "open_positions": len(visible_open_positions) if visible_open_positions is not None else None,
        "total_positions": visible_total_positions,
        "quarantined_legacy_falcon_open_positions": (
            len(quarantined_falcon) if state_files_valid else None
        ),
        "falcon_paper_epoch_routing_status": (
            epoch_state_files_status if epoch_configured else "NOT_CONFIGURED"
        ),
        "falcon_paper_epoch_routing_ready": (
            bool(route_ready) if epoch_configured else None
        ),
        "falcon_paper_epoch_id": (
            getattr(epoch_context, "epoch_id", None) if epoch_context is not None else None
        ),
        "falcon_paper_epoch_open_positions": (
            sum(1 for p in epoch_positions if p.get("status") == "OPEN")
            if epoch_configured and epoch_state_files_valid and isinstance(epoch_positions, list)
            else None
        ),
        "files": {
            "paper_positions": str(PAPER_POSITIONS_FILE),
            "paper_lifecycle_log": str(PAPER_LIFECYCLE_LOG_FILE),
        },
        "notes": [
            "Paper Lifecycle V1.1 gerencia posições paper já abertas.",
            "Simula TP50, breakeven, stop e fechamento.",
            "Não chama corretora.",
            "V1.1 grava entry, stop, exit, qty, pnl_pct e r_result no topo do evento.",
        ],
    }


def _next_epoch_ticker(position: dict, stamp: Optional[int]) -> bool:
    """Check source ordering against the locked durable row, including after restart."""
    opened = position.get("opened_epoch")
    cycles = position.get("management_cycles", 0)
    if (
        type(stamp) is not int
        or stamp > time.time_ns() // 1_000_000
        or type(opened) not in (int, float)
        or not 0 < opened < stamp / 1000
        or type(cycles) is not int
        or cycles < 0
    ):
        return False
    if cycles == 0:
        return "last_ticker_ms" not in position
    previous = position.get("last_ticker_ms")
    return type(previous) is int and opened * 1000 < previous < stamp


def update_paper_position_price(
    trade_id: Optional[str] = None,
    symbol: Optional[str] = None,
    price: Optional[float] = None,
    close: bool = False,
    close_reason: Optional[str] = None,
    *,
    _falcon_manager_cycle: bool = False,
    _ticker_ms: Optional[int] = None,
    _be_trigger_r: Optional[float] = None,
    _trailing_stop: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Atualiza uma posição paper com preço manual.
    Pode ser usado via endpoint para testar TP50/BE/STOP.
    """
    if not PAPER_LIFECYCLE_ENABLED:
        return {
            "ok": False,
            "status": "PAPER_LIFECYCLE_DISABLED",
            "generated_at": _now_br(),
            "version": VERSION,
        }

    price = None if isinstance(price, bool) else _safe_float(price)
    if price is None or price <= 0 or not math.isfinite(price):
        return {
            "ok": False,
            "status": "INVALID_PRICE",
            "error": "price inválido ou ausente",
            "generated_at": _now_br(),
            "version": VERSION,
        }
    if _falcon_manager_cycle:
        manager_be_trigger = _safe_float(_be_trigger_r)
        if (
            not _falcon_paper_epoch_selection_present()
            or manager_be_trigger is None
            or manager_be_trigger < 0
            or not math.isfinite(manager_be_trigger)
        ):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_MANAGER_PARAMETERS_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }

    # Serialize the local read/modify/write path. Render is currently a single
    # service instance; this lock does not claim cross-process coordination.
    with _PAPER_LIFECYCLE_LOCK:
        result = _update_paper_position_price_locked(
            trade_id=trade_id,
            symbol=symbol,
            price=price,
            close=close,
            close_reason=close_reason,
            falcon_manager_cycle=_falcon_manager_cycle,
            ticker_ms=_ticker_ms,
            be_trigger_r=_be_trigger_r,
            trailing_stop=_trailing_stop,
        )

    if not result.get("ok") or not _falcon_paper_epoch_selection_present():
        return result

    closed_epoch_falcon = any(
        isinstance(event, dict)
        and event.get("paper_event") == "PAPER_TRADE_CLOSED"
        and str(event.get("bot") or "").strip().upper() == "FALCON"
        and falcon_paper_epoch_modes_are_paper(event)
        and event.get("paper_epoch_id") not in (None, "")
        for event in (result.get("events") or [])
    )
    if not closed_epoch_falcon:
        return result

    try:
        from paper_executor_integrated import _falcon_paper_epoch_runtime_state

        epoch_runtime_state = _falcon_paper_epoch_runtime_state()
    except Exception as exc:
        epoch_runtime_state = {
            "ready": False,
            "status": f"FALCON_PAPER_EPOCH_STATE_READ_FAILED:{type(exc).__name__}",
        }
    if (
        epoch_runtime_state.get("ready") is not True
        or epoch_runtime_state.get("lifecycle_log_ready") is not True
        or epoch_runtime_state.get("lifecycle_outbox_pending_count") != 0
    ):
        # A completed lifecycle close may safely remain pending outcome while
        # reconciliation is required. Never aggregate results across a latch.
        result["outcome_evaluation"] = {
            "ok": False,
            "status": epoch_runtime_state.get("lifecycle_log_status")
            or epoch_runtime_state.get("status")
            or "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED",
        }
        result["outcome_evaluation_pending"] = True
        result["status"] = "PAPER_LIFECYCLE_UPDATED_OUTCOME_PENDING"
        return result

    try:
        # Import lazily to avoid the module cycle: outcome_evaluator reads
        # lifecycle state helpers during its own import. Epoch-only evaluation
        # deliberately excludes the shared ledger and other bots.
        from outcome_evaluator import evaluate_closed_paper_trades

        evaluation = evaluate_closed_paper_trades(epoch_only=True)
    except Exception as exc:
        evaluation = {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_OUTCOME_EVALUATION_FAILED",
            "error_type": type(exc).__name__,
        }
    result["outcome_evaluation"] = evaluation
    if not isinstance(evaluation, dict) or evaluation.get("ok") is not True:
        result["outcome_evaluation_pending"] = True
        result["status"] = "PAPER_LIFECYCLE_UPDATED_OUTCOME_PENDING"
    return result


def _update_paper_position_price_locked(
    trade_id: Optional[str],
    symbol: Optional[str],
    price: float,
    close: bool,
    close_reason: Optional[str],
    falcon_manager_cycle: bool = False,
    be_trigger_r: Optional[float] = None,
    trailing_stop: Optional[float] = None,
    ticker_ms: Optional[int] = None,
) -> Dict[str, Any]:
    epoch_configured = _falcon_paper_epoch_selection_present()
    epoch_context, epoch_context_error = _load_falcon_paper_epoch_context()
    if epoch_configured and falcon_manager_cycle:
        # The Falcon manager must be able to maintain a durable epoch position
        # without reading or rewriting the quarantined shared ledger. Recheck
        # the epoch's own latch and state immediately before lifecycle work.
        try:
            from paper_executor_integrated import _falcon_paper_epoch_runtime_state

            epoch_runtime_state = _falcon_paper_epoch_runtime_state(
                allow_projection_latch_for_management=True
            )
        except Exception as exc:
            epoch_runtime_state = {
                "ready": False,
                "status": f"FALCON_PAPER_EPOCH_STATE_READ_FAILED:{type(exc).__name__}",
            }
        if (
            epoch_runtime_state.get("ready") is not True
            or epoch_runtime_state.get("epoch_id")
            != getattr(epoch_context, "epoch_id", None)
        ):
            return {
                "ok": False,
                "status": epoch_runtime_state.get("status")
                or "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "generated_at": _now_br(),
                "version": VERSION,
                "updated_count": 0,
                "events_count": 0,
            }
        legacy_positions, read_error = [], None
    else:
        legacy_positions, read_error = _read_positions_for_update()
    if read_error:
        return {
            "ok": False,
            "status": "PAPER_LIFECYCLE_PERSISTENCE_FAILED",
            "error": read_error,
            "generated_at": _now_br(),
            "version": VERSION,
        }
    epoch_positions = []
    epoch_positions_file = None
    if epoch_context is not None:
        try:
            epoch_positions_file = epoch_context.state_path("paper_positions")
        except Exception:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_PATH_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }
        epoch_positions, epoch_read_error = _read_positions_for_update(
            epoch_positions_file
        )
        if epoch_read_error:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "error": epoch_read_error,
                "generated_at": _now_br(),
                "version": VERSION,
            }
        if any(
            not _is_falcon_paper_epoch_position(position, epoch_context.epoch_id)
            for position in epoch_positions
        ):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
            }
        # Validate the exact rows being updated, including the manual path
        # which does not run the epoch manager's admission check.
        if not all(falcon_paper_epoch_stop_is_consistent(row) for row in epoch_positions):
            return {
                "ok": False,
                "status": "PAPER_STATE_FILES_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
                "updated_count": 0,
                "events_count": 0,
            }

        if falcon_manager_cycle:
            from paper_executor_integrated import _paper_json_values_match_exactly

            if not _paper_json_values_match_exactly(epoch_runtime_state.get("positions"), epoch_positions):
                return {
                    "ok": False, "status": "FALCON_PAPER_EPOCH_SNAPSHOT_MISMATCH",
                    "generated_at": _now_br(), "version": VERSION,
                    "updated_count": 0, "events_count": 0,
                }

    legacy_targets = [
        position
        for position in legacy_positions
        if isinstance(position, dict)
        and position.get("status") == "OPEN"
        and not _is_quarantined_legacy_falcon_position(position)
        and (not trade_id or str(position.get("trade_id")) == str(trade_id))
        and (not symbol or _normalize_symbol(position.get("symbol", "")) == _normalize_symbol(symbol))
    ]
    epoch_targets = [
        position
        for position in epoch_positions
        if isinstance(position, dict)
        and position.get("status") == "OPEN"
        and (not trade_id or str(position.get("trade_id")) == str(trade_id))
        and (not symbol or _normalize_symbol(position.get("symbol", "")) == _normalize_symbol(symbol))
    ]
    # Legacy manual/sample routes accept a symbol or even a price alone.
    # Never let those selectors reach an isolated Falcon position.
    if (falcon_manager_cycle or (epoch_targets and not legacy_targets)) and (
        type(trade_id) is not str
        or not trade_id.strip()
        or len(epoch_targets) != 1
        or epoch_targets[0].get("trade_id") != trade_id
    ):
        return {
            "ok": False, "status": "FALCON_PAPER_EPOCH_EXACT_TRADE_ID_REQUIRED",
            "generated_at": _now_br(), "version": VERSION,
            "updated_count": 0, "events_count": 0,
        }
    if falcon_manager_cycle and not _next_epoch_ticker(epoch_targets[0], ticker_ms):
        return {
            "ok": False, "status": "FALCON_PAPER_EPOCH_TICKER_SEQUENCE_INVALID",
            "generated_at": _now_br(), "version": VERSION,
            "updated_count": 0, "events_count": 0,
        }
    conflicting_stop_hit = False
    if falcon_manager_cycle and epoch_runtime_state.get("lifecycle_log_ready") is not True:
        target = epoch_targets[0]
        conflicts = epoch_runtime_state.get("conflicting_trail_stops") or {}
        if conflicts.get(trade_id) is not None:
            conflicting_stop_hit = _hit_stop(dict(target, sl_current=conflicts[trade_id]), price)
        # A later mark can hide a same-tick contradiction, or a rebound
        # can tighten past a missed stop. Preserve the evidence until
        # reviewed. Never suppress an existing stop or a proven tighter hit.
        trail_verified = trade_id in conflicts and conflicts[trade_id] is None
        if target.get("trailing_active") is True and not trail_verified:
            if not conflicting_stop_hit and not _hit_stop(target, price):
                return {
                    "ok": False, "status": "FALCON_PAPER_EPOCH_TRAILING_UNCONFIRMED",
                    "generated_at": _now_br(), "version": VERSION,
                    "updated_count": 0, "events_count": 0,
                }
    if epoch_targets and not falcon_manager_cycle:
        try:
            from paper_executor_integrated import epoch_snapshot_error

            error = epoch_snapshot_error(epoch_context, epoch_positions)
        except Exception:
            error = "FALCON_PAPER_EPOCH_SNAPSHOT_UNAVAILABLE"
        if error:
            return {
                "ok": False, "status": error, "generated_at": _now_br(),
                "version": VERSION, "updated_count": 0, "events_count": 0,
            }
    if legacy_targets and epoch_targets:
        return {
            "ok": False,
            "status": "PAPER_LIFECYCLE_CROSS_STORE_SELECTION_REQUIRES_TRADE_ID",
            "generated_at": _now_br(),
            "version": VERSION,
            "legacy_match_count": len(legacy_targets),
            "epoch_match_count": len(epoch_targets),
        }

    positions = legacy_positions + epoch_positions
    epoch_position_objects = {id(position) for position in epoch_positions}
    updated = []
    events = []
    history_results = []
    quarantined_falcon = []
    updated_legacy = False
    updated_epoch = False

    for pos in positions:
        if not isinstance(pos, dict):
            continue
        if pos.get("status") != "OPEN":
            continue

        if trade_id and str(pos.get("trade_id")) != str(trade_id):
            continue
        if symbol and _normalize_symbol(pos.get("symbol", "")) != _normalize_symbol(symbol):
            continue

        if _is_quarantined_legacy_falcon_position(pos):
            if epoch_context is None:
                quarantined_falcon.append(str(pos.get("trade_id") or ""))
                continue
            # Legacy Falcon history stays untouched even when the active epoch
            # has its own independently validated position ledger.
            if id(pos) not in epoch_position_objects:
                quarantined_falcon.append(str(pos.get("trade_id") or ""))
                continue

        before = dict(pos)
        previous_management_cycles = int(
            _safe_float(pos.get("management_cycles"), 0) or 0
        )
        if (
            falcon_manager_cycle
            and id(pos) in epoch_position_objects
            and _is_falcon_paper_epoch_position(pos, epoch_context.epoch_id)
        ):
            sample_pnl_pct = _pnl_pct(pos, price)
            sample_r = _r_result(pos, price)
            if sample_pnl_pct is not None:
                pos["mfe_pct"] = max(
                    _safe_float(pos.get("mfe_pct"), 0) or 0, sample_pnl_pct
                )
                pos["mae_pct"] = min(
                    _safe_float(pos.get("mae_pct"), 0) or 0, sample_pnl_pct
                )
            if sample_r is not None:
                pos["mfe_r"] = max(
                    _safe_float(pos.get("mfe_r"), 0) or 0, sample_r
                )
                pos["mae_r"] = min(
                    _safe_float(pos.get("mae_r"), 0) or 0, sample_r
                )
            side = _normalize_side(pos.get("side"))
            entry = _entry_price(pos)
            if entry is not None:
                if side == "LONG":
                    pos["best_price"] = max(
                        _safe_float(pos.get("best_price"), entry) or entry, price
                    )
                    pos["worst_price"] = min(
                        _safe_float(pos.get("worst_price"), entry) or entry, price
                    )
                elif side == "SHORT":
                    pos["best_price"] = min(
                        _safe_float(pos.get("best_price"), entry) or entry, price
                    )
                    pos["worst_price"] = max(
                        _safe_float(pos.get("worst_price"), entry) or entry, price
                    )
            # Commit the source watermark atomically with the mark and stop.
            pos["last_ticker_ms"] = ticker_ms
            pos["management_cycles"] = previous_management_cycles + 1

        pos["last_price"] = price
        pos["last_update"] = _now_br()
        pos["pnl_pct"] = _pnl_pct(pos, price)
        pos["r_result"] = _r_result(pos, price)

        event_names = []

        if not pos.get("tp50_hit") and _hit_tp50(pos, price):
            pos["tp50_hit"] = True
            pos["tp50_hit_at"] = _now_br()
            pos["tp50_price"] = price
            if falcon_manager_cycle and id(pos) in epoch_position_objects:
                pos["candles_to_tp50"] = previous_management_cycles
            current_r = _r_result(pos, price)
            be_threshold = _safe_float(be_trigger_r)
            should_move_to_breakeven = (
                not falcon_manager_cycle
                or be_threshold is None
                or current_r is not None and current_r >= be_threshold
            )
            if should_move_to_breakeven:
                _move_to_breakeven(pos)
                # Recalcula stop atual após breakeven.
                pos["pnl_pct"] = _pnl_pct(pos, price)
                pos["r_result"] = _r_result(pos, price)
            event_names.append("PAPER_TP50_HIT")
            if should_move_to_breakeven:
                event_names.append("PAPER_BREAKEVEN_SET")

        if (
            falcon_manager_cycle
            and id(pos) in epoch_position_objects
            and _is_falcon_paper_epoch_position(pos, epoch_context.epoch_id)
            and pos.get("tp50_hit") is True
            and pos.get("breakeven") is not True
        ):
            current_r = _r_result(pos, price)
            be_threshold = _safe_float(be_trigger_r)
            if (
                current_r is not None
                and be_threshold is not None
                and current_r >= be_threshold
            ):
                _move_to_breakeven(pos)
                pos["pnl_pct"] = _pnl_pct(pos, price)
                pos["r_result"] = _r_result(pos, price)
                event_names.append("PAPER_BREAKEVEN_SET")

        # The fixed initial threshold survives BE/trailing changes and does
        # not depend on the regular stop evaluator. One sample, one close.
        disaster_hit = id(pos) in epoch_position_objects and epoch_disaster_stop_hit(pos, price)
        if disaster_hit or conflicting_stop_hit or _hit_stop(pos, price):
            pos["status"] = "CLOSED"
            pos["closed_at"] = _now_br()
            pos["closed_epoch"] = time.time()
            pos["exit_price"] = price
            pos["close_reason"] = PAPER_DISASTER_REASON if disaster_hit else close_reason or "STOP_HIT"
            pos["pnl_pct"] = _pnl_pct(pos, price)
            pos["r_result"] = _r_result(pos, price)
            event_names.append("PAPER_TRADE_CLOSED")

        if close and pos.get("status") == "OPEN":
            pos["status"] = "CLOSED"
            pos["closed_at"] = _now_br()
            pos["closed_epoch"] = time.time()
            pos["exit_price"] = price
            pos["close_reason"] = close_reason or "MANUAL_CLOSE"
            pos["pnl_pct"] = _pnl_pct(pos, price)
            pos["r_result"] = _r_result(pos, price)
            event_names.append("PAPER_TRADE_CLOSED")

        proposed_trailing_stop = _safe_float(trailing_stop)
        if (
            pos.get("status") == "OPEN"
            and id(pos) in epoch_position_objects
            and _is_falcon_paper_epoch_position(pos, epoch_context.epoch_id)
            and pos.get("breakeven") is True
            and proposed_trailing_stop is not None
            and proposed_trailing_stop > 0
            and math.isfinite(proposed_trailing_stop)
        ):
            current_stop = _stop_current(pos)
            side = _normalize_side(pos.get("side"))
            improved = (
                side == "LONG"
                and current_stop is not None
                and proposed_trailing_stop > current_stop
            ) or (
                side == "SHORT"
                and current_stop is not None
                and proposed_trailing_stop < current_stop
            )
            if improved:
                pos["sl_current"] = proposed_trailing_stop
                pos["trailing_active"] = True
                # Reconciliation requires the first trailing transition even
                # when the same sample immediately closes the position.
                # Subsequent tightenings are suppressed by the outbox below.
                event_names.append("PAPER_TRAILING_STOP_SET")
                if _hit_stop(pos, price):
                    # A newly tightened simulated stop can already be beyond
                    # the observed mark (for example after a price gap). Close
                    # on this same manager sample so a rebound before the next
                    # cycle cannot erase a stop that was crossed.
                    pos["status"] = "CLOSED"
                    pos["closed_at"] = _now_br()
                    pos["closed_epoch"] = time.time()
                    pos["exit_price"] = price
                    pos["close_reason"] = close_reason or "STOP_HIT"
                    pos["pnl_pct"] = _pnl_pct(pos, price)
                    pos["r_result"] = _r_result(pos, price)
                    event_names.append("PAPER_TRADE_CLOSED")

        if id(pos) in epoch_position_objects and not falcon_paper_epoch_stop_is_consistent(pos):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_PROTECTION_INVALID",
                "generated_at": _now_br(),
                "version": VERSION,
                "updated_count": 0,
                "events_count": 0,
            }

        if not event_names:
            event_names.append("PAPER_PRICE_UPDATED")

        for event_name in event_names:
            epoch_falcon_position = (
                epoch_context is not None
                and id(pos) in epoch_position_objects
                and _is_falcon_paper_epoch_position(pos, epoch_context.epoch_id)
            )
            if epoch_falcon_position and (
                event_name == "PAPER_PRICE_UPDATED"
                or (
                    event_name == "PAPER_TRAILING_STOP_SET"
                    and before.get("trailing_active") is True
                )
            ):
                # Persist mark-to-market and trailing-stop changes in the
                # canonical position snapshot, but do not append a full
                # before/after snapshot every 20-second manager cycle. The
                # isolated event log is reserved for lifecycle transitions.
                continue
            event = _build_lifecycle_event(
                event_name=event_name,
                pos=pos,
                before=before,
                price=price,
                close_reason=close_reason,
            )
            if epoch_falcon_position:
                event["event_id"] = uuid.uuid4().hex
                pos.setdefault("_lifecycle_pending_events", []).append(event)
            events.append(event)

        updated.append(pos.get("trade_id"))
        if id(pos) in epoch_position_objects:
            updated_epoch = True
        else:
            updated_legacy = True

    if updated_legacy and not _write_json(PAPER_POSITIONS_FILE, legacy_positions):
        return {
            "ok": False,
            "status": "PAPER_LIFECYCLE_PERSISTENCE_FAILED",
            "error": "PAPER_POSITIONS_ATOMIC_WRITE_FAILED",
            "generated_at": _now_br(),
            "version": VERSION,
            "updated_count": 0,
            "events_count": 0,
        }
    if updated_epoch and not _write_json(epoch_positions_file, epoch_positions):
        return {
            "ok": False,
            "status": "PAPER_LIFECYCLE_PERSISTENCE_FAILED",
            "error": "FALCON_PAPER_EPOCH_POSITIONS_ATOMIC_WRITE_FAILED",
            "generated_at": _now_br(),
            "version": VERSION,
            "updated_count": 0,
            "events_count": 0,
        }

    if epoch_configured and quarantined_falcon and not updated:
        return {
            "ok": False,
            "status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
            "version": VERSION,
            "generated_at": _now_br(),
            "updated_count": 0,
            "events_count": 0,
            "quarantined_legacy_falcon_count": len(quarantined_falcon),
            "epoch_context_error_type": epoch_context_error,
        }

    event_log_errors = 0
    for event in events:
        event_is_epoch_falcon = (
            epoch_context is not None
            and str(event.get("bot") or "").strip().upper() == "FALCON"
        )
        if event_is_epoch_falcon:
            # Epoch events are first committed to the position outbox, then
            # flushed idempotently from that durable queue below.
            continue
        event_log_path = (
            epoch_context.state_path("lifecycle_log")
            if event_is_epoch_falcon
            else PAPER_LIFECYCLE_LOG_FILE
        )
        if not _append_jsonl(event_log_path, event):
            event_log_errors += 1
        history_result = _emit_history_event(event)
        if history_result is not None:
            event["history_result"] = history_result
            history_results.append({
                "event": event.get("event"),
                "paper_event": event.get("paper_event"),
                "trade_id": event.get("trade_id"),
                "ok": history_result.get("ok") if isinstance(history_result, dict) else None,
                "dedup": history_result.get("dedup") if isinstance(history_result, dict) else None,
                "error": history_result.get("error") if isinstance(history_result, dict) else None,
            })

    if epoch_context is not None:
        flush_result = flush_falcon_paper_epoch_lifecycle_events()
        if flush_result.get("ok") is not True:
            return {
                "ok": False,
                "status": flush_result.get("status")
                or "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_FLUSH_FAILED",
                "version": VERSION,
                "generated_at": _now_br(),
                "updated_count": len(updated),
                "quarantined_legacy_falcon_count": len(quarantined_falcon),
                "updated_trade_ids": updated,
                "events_count": len(events),
                "event_log_errors": 1,
                "pending_lifecycle_events": flush_result.get("pending_count"),
                "events": events,
            }
        emitted_ids = {
            event.get("event_id")
            for event in events
            if isinstance(event, dict) and event.get("event_id")
        }
        events.extend(
            event
            for event in (flush_result.get("events") or [])
            if isinstance(event, dict) and event.get("event_id") not in emitted_ids
        )

    return {
        "ok": True,
        "status": "PAPER_LIFECYCLE_UPDATED_WITH_EVENT_ERRORS" if event_log_errors else "PAPER_LIFECYCLE_UPDATED",
        "version": VERSION,
        "generated_at": _now_br(),
        "updated_count": len(updated),
        "quarantined_legacy_falcon_count": len(quarantined_falcon),
        "updated_trade_ids": updated,
        "events_count": len(events),
        "history_events_count": len(history_results),
        "event_log_errors": event_log_errors,
        "history_results": history_results,
        "events": events,
    }


def get_paper_lifecycle_positions(status: Optional[str] = None, *, for_http=False) -> Dict[str, Any]:
    positions, state_files_status = read_paper_positions_state(PAPER_POSITIONS_FILE)
    if state_files_status != "PAPER_STATE_FILES_PRESENT":
        return {
            "ok": False,
            "status": state_files_status,
            "generated_at": _now_br(),
            "count": None,
            "positions": None,
        }

    epoch_configured = _falcon_paper_epoch_selection_present()
    epoch_context, epoch_context_error = _load_falcon_paper_epoch_context()
    epoch_positions = []
    if epoch_configured:
        if epoch_context is None:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
                "generated_at": _now_br(),
                "count": None,
                "positions": None,
                "epoch_context_error_type": epoch_context_error,
            }
        epoch_positions, epoch_status = _lifecycle_epoch_positions(epoch_context, for_http=for_http)
        if epoch_status != "PAPER_STATE_FILES_PRESENT":
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
                "generated_at": _now_br(),
                "count": None,
                "positions": None,
                "epoch_state_status": epoch_status,
            }
        if any(
            not _is_falcon_paper_epoch_position(p, epoch_context.epoch_id)
            or not falcon_paper_epoch_stop_is_consistent(p)
            for p in epoch_positions
        ):
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
                "generated_at": _now_br(),
                "count": None,
                "positions": None,
            }

    quarantined_falcon_count = sum(
        1 for p in positions
        if isinstance(p, dict) and _is_quarantined_legacy_falcon_position(p)
    )
    positions = [
        p for p in positions
        if isinstance(p, dict) and not _is_quarantined_legacy_falcon_position(p)
    ]
    if epoch_configured:
        positions.extend(epoch_positions)

    if status:
        s = str(status).upper().strip()
        positions = [
            p for p in positions
            if isinstance(p, dict) and str(p.get("status", "")).upper() == s
        ]

    return {
        "ok": True,
        "status": "PAPER_STATE_FILES_PRESENT",
        "generated_at": _now_br(),
        "count": len(positions),
        "quarantined_legacy_falcon_count": quarantined_falcon_count,
        "falcon_paper_epoch_id": (
            getattr(epoch_context, "epoch_id", None) if epoch_context is not None else None
        ),
        "positions": positions,
    }


def read_paper_lifecycle_log(limit: int = 20, *, for_http=False) -> Dict[str, Any]:
    if not paper_data_mount_verified(DATA_DIR) or not paper_data_mount_verified(PAPER_LIFECYCLE_LOG_FILE):
        return {
            "ok": False,
            "status": "PAPER_DATA_MOUNT_NOT_VERIFIED",
            "generated_at": _now_br(),
            "count": None,
            "items": None,
        }

    epoch_configured = _falcon_paper_epoch_selection_present()
    epoch_context = None
    epoch_context_error = None
    if epoch_configured:
        epoch_context, epoch_context_error = _load_falcon_paper_epoch_context()
        if epoch_context is None:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
                "generated_at": _now_br(),
                "count": None,
                "items": None,
                "epoch_context_error_type": epoch_context_error,
            }

        def _read_events(
            path: Path,
            *,
            require_falcon: bool,
            expected_epoch_id: str | None = None,
        ) -> Optional[list[dict[str, Any]]]:
            if path.is_symlink() or not paper_data_mount_verified(path):
                return None
            try:
                if not paper_file_exists(path):
                    return []
                text = read_paper_text(
                    path,
                    encoding="utf-8",
                    max_bytes=_PAPER_LIFECYCLE_LOG_MAX_BYTES,
                )
                raw_lines = text.splitlines()
            except Exception:
                return None
            parsed: list[dict[str, Any]] = []
            for raw_line in raw_lines:
                try:
                    event = json.loads(raw_line)
                except Exception:
                    return None
                if not isinstance(event, dict):
                    return None
                is_falcon_paper = (
                    str(event.get("bot") or "").strip().upper() == "FALCON"
                    and falcon_paper_epoch_modes_are_paper(event)
                )
                if require_falcon and not is_falcon_paper:
                    return None
                if (
                    expected_epoch_id is not None
                    and event.get("paper_epoch_id") != expected_epoch_id
                ):
                    return None
                if not require_falcon and epoch_configured and str(event.get("bot") or "").strip().upper() == "FALCON":
                    continue
                parsed.append(event)
            return parsed

        legacy_events = _read_events(PAPER_LIFECYCLE_LOG_FILE, require_falcon=False)
        if legacy_events is None:
            return {
                "ok": False,
                "status": "PAPER_LIFECYCLE_LOG_INVALID",
                "generated_at": _now_br(),
                "count": None,
                "items": None,
            }
        try:
            epoch_log_path = epoch_context.state_path("lifecycle_log")
        except Exception:
            return {
                "ok": False,
                "status": "FALCON_PAPER_EPOCH_STATE_PATH_INVALID",
                "generated_at": _now_br(),
                "count": None,
                "items": None,
            }
        if for_http:
            from paper_executor_integrated import confirmed_epoch_http_ledger

            ledger = confirmed_epoch_http_ledger(epoch_context)
            epoch_events = ledger["events"] if ledger is not None else None
        else:
            epoch_events = _read_events(
                epoch_log_path,
                require_falcon=True,
                expected_epoch_id=epoch_context.epoch_id,
            )
        if epoch_events is None:
            return {
                "ok": False,
                "status": ("FALCON_PAPER_EPOCH_LIFECYCLE_UNCONFIRMED" if for_http
                           else "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_INVALID"),
                "generated_at": _now_br(),
                "count": None,
                "items": None,
            }
        items = legacy_events + epoch_events
        items.sort(key=lambda event: event.get("epoch") if isinstance(event.get("epoch"), (int, float)) else 0)
        selected = items[-max(1, int(limit)):]
        return {
            "ok": True,
            "status": "PAPER_LIFECYCLE_LOGS_PRESENT",
            "generated_at": _now_br(),
            "count": len(selected),
            "items": selected,
            "falcon_paper_epoch_id": epoch_context.epoch_id,
            "quarantined_legacy_falcon_events_excluded": True,
        }

    if not paper_file_exists(PAPER_LIFECYCLE_LOG_FILE):
        return {
            "ok": True,
            "generated_at": _now_br(),
            "count": 0,
            "items": [],
        }

    lines = read_paper_text(PAPER_LIFECYCLE_LOG_FILE, encoding="utf-8").splitlines()
    selected = lines[-max(1, int(limit)):]

    items = []
    for line in selected:
        try:
            items.append(json.loads(line))
        except Exception:
            continue

    return {
        "ok": True,
        "generated_at": _now_br(),
        "count": len(items),
        "items": items,
    }


def paper_lifecycle_test_tp50() -> Dict[str, Any]:
    """
    Teste simples para a posição ETHUSDT paper aberta:
    preço acima do TP50 do exemplo 3501 -> 3571.
    """
    return update_paper_position_price(
        symbol="ETHUSDT",
        price=3572,
        close=False,
        close_reason="TEST_TP50",
    )


def paper_lifecycle_test_close() -> Dict[str, Any]:
    """
    Fecha manualmente posição paper ETHUSDT em preço exemplo.
    """
    return update_paper_position_price(
        symbol="ETHUSDT",
        price=3580,
        close=True,
        close_reason="TEST_MANUAL_CLOSE",
    )
