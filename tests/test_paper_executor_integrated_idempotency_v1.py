import json
import tempfile
import threading
import time
import unittest
import ast
import importlib.util
import math
import runpy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import paper_executor_integrated as paper_executor
import paper_lifecycle
import outcome_evaluator
import paper_state_storage
import falcon_paper_epoch_registry as epoch_registry
import falcon_paper_epoch_activation as epoch_activation
import falcon_paper_epoch_staging as epoch_staging
from falcon_signal_identity import attach_falcon_signal_identity
from falcon_paper_epoch_sizing import build_falcon_paper_epoch_plan, epoch_entry_candle_is_current

_EPOCH_FIXTURE = runpy.run_path(str(Path(__file__).with_name("falcon_epoch_runtime_fixture.py")))

_FALCON_PAPER_RECONCILIATION_GATE_IMPL = (
    paper_executor._falcon_paper_reconciliation_gate
)


class _EmptyEpochRedisScan:
    def scan(self, cursor, *, match, count):
        return 0, []

    def eval_ro(self, script, *, keys):
        return ["", -2, "", -2]


class PaperExecutorIntegratedIdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.positions_file = self.root / "positions.json"
        self.seen_file = self.root / "seen.json"
        self.log_file = self.root / "paper.jsonl"
        self.patches = [
            mock.patch.object(paper_executor, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_executor, "PAPER_SEEN_FILE", self.seen_file),
            mock.patch.object(paper_executor, "PAPER_LOG_FILE", self.log_file),
            mock.patch.object(paper_executor, "PAPER_EXECUTION_ENABLED", True),
            mock.patch.object(paper_executor, "REAL_EXECUTION_ENABLED", False),
            mock.patch.dict(
                paper_executor.os.environ,
                {
                    paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "",
                    paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "",
                },
            ),
            mock.patch.object(
                epoch_activation,
                "_redis_client_from_env",
                return_value=_EPOCH_FIXTURE["synthetic_reader"](_EmptyEpochRedisScan()),
            ),
            mock.patch.object(
                paper_executor,
                "_paper_persistence_guard",
                return_value={
                    "allowed": True,
                    "status": "PAPER_PERSISTENCE_READY",
                    "free_bytes": 512 * 1024 * 1024,
                    "minimum_free_bytes": paper_executor.PAPER_MIN_FREE_DISK_BYTES,
                    "error_type": None,
                },
            ),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _plan(idem="paper-idempotency-test-v1"):
        return {
            "status": "READY_FOR_EXECUTION",
            "idempotency_key": idem,
            "requested_qty": 1.0,
            "capital_allocated": 100.0,
            "payload": {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "entry": 100.0,
                "sl": 95.0,
                "tp50": 110.0,
                "risk_pct": 1.0,
                "bot": "local-test",
                "setup": "idempotency-regression",
            },
        }

    def _positions(self):
        if not self.positions_file.exists():
            return []
        return json.loads(self.positions_file.read_text(encoding="utf-8"))

    def _initialize_state(self):
        self.positions_file.write_text("[]", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")

    def _epoch_context(self, epoch_id):
        epoch_dir = self.root / "paper_epochs" / epoch_id
        epoch_dir.mkdir(parents=True, exist_ok=True)
        paths = {
            "paper_positions": epoch_dir / "paper_integrated_positions.json",
            "paper_seen": epoch_dir / "paper_integrated_seen.json",
            "paper_log": epoch_dir / "paper_integrated_executor_log.jsonl",
            "reconciliation_latch": epoch_dir / "falcon_paper_epoch_reconciliation.json",
            "lifecycle_log": epoch_dir / "paper_lifecycle_log.jsonl",
            "outcome_log": epoch_dir / "outcome_evaluator_log.jsonl",
            "outcome_stats": epoch_dir / "outcome_stats.json",
        }
        for name in ("paper_log", "lifecycle_log", "outcome_log"):
            paths[name].touch(exist_ok=True)
        if not paths["outcome_stats"].exists():
            paths["outcome_stats"].write_text(json.dumps({
                "falcon_paper_epoch_id": epoch_id,
                "by_bot": {},
                "evaluated_trade_ids": [],
                "evaluated_closed_execution_keys": [],
                "evaluated_closed_executions": [],
            }), encoding="utf-8")
        registry_path = str(epoch_dir / epoch_registry.REGISTRY_FILENAME)
        return SimpleNamespace(
            epoch_id=epoch_id, epoch_dir=epoch_dir,
            registry=SimpleNamespace(
                DATA_DIR=str(epoch_dir), TRADE_REGISTRY_FILE=registry_path,
                TRADE_REGISTRY_LEGACY_FILE=registry_path,
            ),
            redis_key=lambda key: f"falcon:paper_epochs:{epoch_id}:{epoch_registry.EPOCH_REDIS_KEYS[key]}",
            source_commit="a" * 40,
            legacy_latch_sha256="b" * 64,
            legacy_history_status="QUARANTINED_UNRECONCILED",
            signal_candle_cutoff_ms=1_700_000_000_000,
            state_path=lambda name: paths[name],
        ), paths

    @staticmethod
    def _epoch_latch_payload(context, *, reconciliation_required=False):
        return {
            "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
            "paper_epoch_id": context.epoch_id,
            "reconciliation_required": reconciliation_required,
            "legacy_history_status": context.legacy_history_status,
            "legacy_latch_sha256": context.legacy_latch_sha256,
            "source_commit": context.source_commit,
        }

    @staticmethod
    def _position(bot, idem, status="OPEN", epoch_id=None, *, short=False, **facts):
        position = {
            "bot": bot,
            "mode": "PAPER",
            "idempotency_key": idem,
            "status": status,
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "symbol": "BTCUSDT",
            "side": "LONG",
        }
        if epoch_id is not None:
            position["source"] = "PAPER_EXECUTOR_INTEGRATED_V2"
            position["exchange_executor_called"] = False
            position["paper_epoch_id"] = epoch_id
            position["opened_at"] = "08/12/2026 12:00:00"
            plan = PaperExecutorIntegratedIdempotencyTest._epoch_plan(
                SimpleNamespace(epoch_id=epoch_id, signal_candle_cutoff_ms=1_700_000_000_000),
                short=short, **facts,
            )
            position.update({k: plan["payload"][k] for k in (
                "symbol", "side", "setup", "entry", "ny_date", "tp50", "risk_pct",
            )})
            position.update(raw_plan=plan, trade_id=paper_executor._build_trade_id(plan),
                            idempotency_key=plan["idempotency_key"],
                            sl_initial=plan["payload"]["sl"], sl_current=plan["payload"]["sl"],
                            requested_qty=plan["requested_qty"], capital_allocated=plan["capital_allocated"])
            position["simulated_fill"] = {
                "status": "SIMULATED_FULL",
                "price": position["entry"],
                "requested_quantity": position["requested_qty"],
                "filled_quantity": position["requested_qty"],
                "filled_at": position["opened_at"],
                "source": "PAPER_SIMULATED_ENTRY_PRICE",
                "exchange_order_sent": False,
            }
            position["simulated_disaster_stop"] = paper_executor.build_epoch_disaster_stop(position)
            if status == "CLOSED":
                position.update(exit_price=101.0, last_price=101.0, close_reason="MANUAL_CLOSE")
        return position

    @staticmethod
    def _epoch_marker(position):
        return {key: position[key] for key in (
            "trade_id", "bot", "mode", "paper_epoch_id", "symbol", "side", "setup"
        )}

    @staticmethod
    def _write_openings(path, positions):
        events = []
        for position in positions:
            identity = {key: position[key] for key in (
                "trade_id", "idempotency_key", "bot", "mode", "paper_epoch_id"
            )}
            opened = dict(position, status="OPEN", last_price=None, exit_price=None,
                          close_reason=None, sl_current=position["sl_initial"],
                          breakeven=False, trailing_active=False)
            events.append(json.dumps({
                **identity, "event": "PAPER_TRADE_OPENED",
                "result": {
                    **identity, "position": opened, "ok": True, "status": "PAPER_OPENED",
                    "paper_executor_called": True, "exchange_executor_called": False,
                },
            }))
        path.write_text("\n".join(events) + "\n", encoding="utf-8")

    def _configure_epoch_fixture(self, epoch_id="epoch-local-test"):
        context, paths = self._epoch_context(epoch_id)
        paths["paper_positions"].parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: None)
        env_patch = mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: epoch_id,
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        )
        root_patch = mock.patch.object(paper_executor, "DATA_DIR", self.root)
        loader_patch = mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        )
        gate_patch = mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={
                "blocked": True,
                "status": "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
            },
        )
        for patcher in (env_patch, root_patch, loader_patch, gate_patch):
            patcher.start()
            self.addCleanup(patcher.stop)
        return context, paths

    def test_health_reports_missing_state_files_separately_from_empty_files(self):
        health = paper_executor.paper_integrated_health()

        self.assertFalse(health["ok"])
        self.assertFalse(health["state_files_present"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_MISSING")
        self.assertIsNone(health["open_positions"])
        self.assertIsNone(health["total_positions"])
        self.assertFalse(health["files"]["paper_positions_present"])
        self.assertFalse(health["files"]["paper_seen_present"])

    def test_executor_lifecycle_and_outcome_share_one_process_lock(self):
        # The single-process Render topology relies on one RLock around all
        # PAPER read/modify/write paths; it is not a distributed lock.
        self.assertIs(
            paper_executor._PAPER_EXECUTION_LOCK,
            paper_state_storage.PAPER_STATE_LOCK,
        )
        self.assertIs(
            paper_lifecycle._PAPER_LIFECYCLE_LOCK,
            paper_state_storage.PAPER_STATE_LOCK,
        )
        self.assertIs(
            outcome_evaluator.PAPER_STATE_LOCK,
            paper_state_storage.PAPER_STATE_LOCK,
        )

        self.positions_file.write_text("[]", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")
        health = paper_executor.paper_integrated_health()

        self.assertTrue(health["ok"])
        self.assertTrue(health["state_files_present"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_PRESENT")
        self.assertEqual(health["open_positions"], 0)
        self.assertTrue(health["state_files_valid"])

    def test_health_exposes_effective_admission_limit_and_falcon_latch(self):
        self._initialize_state()
        latch_file = self.root / "falcon_paper_persistence_reconciliation.json"
        latch_file.write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
                    "reconciliation_required": True,
                    "signal_identity_receipt": {
                        "version": "FALCON-SIGNAL-IDENTITY-V2.7A.1",
                        "sha256": "a" * 64,
                    },
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.dict(
            paper_executor.os.environ,
            {"CENTRAL_PAPER_MAX_OPEN_POSITIONS": "4"},
            clear=False,
        ), mock.patch.object(
            paper_executor,
            "FALCON_PAPER_RECONCILIATION_LATCH_FILE",
            latch_file,
        ):
            health = paper_executor.paper_integrated_health()

        self.assertFalse(health["ok"])
        self.assertFalse(health["admission_ready"])
        self.assertEqual(
            health["admission_status"], "FALCON_PAPER_RECONCILIATION_REQUIRED"
        )
        self.assertEqual(health["max_open_positions"], 4)
        self.assertTrue(health["position_limit_config_valid"])
        self.assertTrue(health["falcon_reconciliation_required"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_PRESENT")

    def test_epoch_footprint_without_selectors_cannot_reopen_shared_falcon(self):
        legacy = self._position("FALCON", "legacy-only")
        self.positions_file.write_text(json.dumps([legacy]), encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")
        (self.root / "paper_epochs").mkdir()
        before = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        plan = self._plan("lost-selectors")
        plan["payload"]["bot"] = "FALCON"
        with mock.patch.object(paper_executor, "DATA_DIR", self.root), mock.patch.object(
            paper_lifecycle, "DATA_DIR", self.root
        ), mock.patch.object(outcome_evaluator, "DATA_DIR", self.root):
            health = paper_executor.paper_integrated_health()
            self.assertFalse(health["admission_ready"])
            self.assertIsNone(health["open_positions"])
            self.assertIsNone(paper_executor.get_paper_integrated_open_positions()["positions"])
            for module in (paper_lifecycle, outcome_evaluator):
                self.assertTrue(module._is_quarantined_legacy_falcon_position(legacy))
                self.assertFalse(module._is_quarantined_legacy_falcon_position({"bot": "TURTLE"}))
            result = paper_executor.execute_paper_from_engine(plan)
            self.assertFalse(result["ok"])
            self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID")
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()})
        self.assertEqual(list((self.root / "paper_epochs").iterdir()), [])

    def test_partial_epoch_configuration_blocks_falcon_without_legacy_writes(self):
        self._initialize_state()
        positions_before = self.positions_file.read_bytes()
        seen_before = self.seen_file.read_bytes()
        plan = self._plan("falcon-epoch-partial-config")
        plan["payload"]["bot"] = "FALCON"

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-local-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "",
            },
        ):
            result = paper_executor.execute_paper_from_engine(plan)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID",
        )
        self.assertEqual(self.positions_file.read_bytes(), positions_before)
        self.assertEqual(self.seen_file.read_bytes(), seen_before)
        self.assertFalse(self.log_file.exists())

    def test_rejected_falcon_epoch_entries_never_write_shared_legacy_log(self):
        context, paths = self._configure_epoch_fixture("epoch-rejection-log-test")
        cases = (
            ("disabled", False, True, "PAPER_BLOCKED"),
            ("invalid", True, False, "PAPER_INVALID_PLAN"),
        )

        for suffix, enabled, valid, expected_status in cases:
            with self.subTest(case=suffix):
                plan = self._plan("falcon-epoch-rejected-" + suffix)
                plan["payload"]["bot"] = "FALCON"
                if not valid:
                    plan["requested_qty"] = 0
                with mock.patch.object(
                    paper_executor, "PAPER_EXECUTION_ENABLED", enabled
                ):
                    result = paper_executor.execute_paper_from_engine(plan)

                self.assertFalse(result["ok"])
                self.assertEqual(result["payload"]["status"], expected_status)
                self.assertFalse(self.log_file.exists())
                events = [
                    json.loads(line)
                    for line in paths["paper_log"].read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(events[-1]["event"], expected_status)
                self.assertEqual(events[-1]["bot"], "FALCON")
                self.assertEqual(events[-1]["mode"], "PAPER")
                self.assertEqual(events[-1]["paper_epoch_id"], context.epoch_id)
                readable_log = paper_executor.read_paper_integrated_log()
                self.assertTrue(readable_log["ok"], readable_log)
                self.assertEqual(readable_log["count"], len(events))

    def test_rejected_falcon_epoch_entry_with_invalid_manifest_does_not_fallback_log(self):
        plan = self._plan("falcon-epoch-invalid-manifest-rejection")
        plan["payload"]["bot"] = "FALCON"
        plan["requested_qty"] = 0
        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-invalid-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            side_effect=ValueError("invalid manifest"),
        ):
            result = paper_executor.execute_paper_from_engine(plan)

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_INVALID_PLAN")
        self.assertFalse(self.log_file.exists())

    def test_active_epoch_without_initialized_epoch_ledger_blocks_without_fallback(self):
        self._initialize_state()
        positions_before = self.positions_file.read_bytes()
        seen_before = self.seen_file.read_bytes()
        context, _paths = self._epoch_context("epoch-local-test")
        plan = self._plan(
            "FALCON-PAPER-EPOCH:epoch-local-test:active-before-integration"
        )
        plan["payload"].update(
            {
                "bot": "FALCON",
                "ny_date": "2026-12-08",
                "signal_id": "active-before-integration",
                "paper_epoch_id": context.epoch_id,
                "execution_mode": "PAPER",
            }
        )

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-local-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ):
            result = paper_executor.execute_paper_from_engine(plan)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "PAPER_STATE_UNINITIALIZED",
        )
        self.assertEqual(self.positions_file.read_bytes(), positions_before)
        self.assertEqual(self.seen_file.read_bytes(), seen_before)
        self.assertFalse(self.log_file.exists())

    @staticmethod
    def _epoch_plan(context, *, ny_date="2026-12-08", short=False, stop=95.0, symbol="BTCUSDT",
                    setup="FALCON15", entry=100.0, capture=None):
        ts = (context.signal_candle_cutoff_ms // 900_000 + 1) * 900_000
        signal = attach_falcon_signal_identity(
            dict(bot="FALCON", symbol=symbol, side="SHORT" if short else "LONG",
                 setup=setup, timeframe="15m", ny_date=ny_date, signal_ts=ts,
                 entry=entry, stop=105.0 if short else stop, tp50=90.0 if short else round(entry * 1.1, 8),
                 risk_pct=1.0, execution_mode="PAPER"),
            birth_facts=dict(closed_candle_ts=ts, closed_candle_close=entry,
                             closed_candle_high=round(entry * 1.01, 8), closed_candle_low=round(entry * .99, 8),
                             orb_range_high=105.0 if short else round(entry * .99, 8),
                             orb_range_low=101.0 if short else stop, orb_range_minutes=15,
                             orb_range_start_ny="09:30", orb_range_end_ny="09:45"),
        )
        if capture is not None:
            capture.update(signal)
        return build_falcon_paper_epoch_plan(
            signal, paper_epoch_id=context.epoch_id,
            signal_candle_cutoff_ms=context.signal_candle_cutoff_ms,
        )

    @staticmethod
    def _bound_manager(context, health):
        return SimpleNamespace(
            HEALTH=health, ENABLE_FALCON=True, MAX_OPEN_POSITIONS=10, TIMEFRAME="15m",
            _falcon_epoch_watchlist=lambda: ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"),
            FALCON_MODE="PAPER", FALCON_PAPER_EPOCH_CONFIGURED=True,
            FALCON_PAPER_EPOCH_CONTEXT=context, central_trade_registry=context.registry,
            _falcon_epoch_entry_evidence=_EPOCH_FIXTURE["synthetic_entry_evidence"],
            **{attr: context.redis_key(key) for attr, key in epoch_registry.EPOCH_REDIS_BINDINGS.items()},
        )

    def _entry_clock(self, ts):
        clock = self.enterContext(mock.patch("falcon_paper_epoch_sizing.time", wraps=time))
        clock.time_ns.return_value = (ts + 900_000) * 1_000_000
        self.entry_clock = clock

    def _install_ready_manager(self, context):
        self._entry_clock((context.signal_candle_cutoff_ms // 900_000 + 1) * 900_000)
        heartbeat = {
            "falcon_paper_epoch_manager_ready": True,
            "falcon_paper_epoch_runtime_integration_ready": True,
            "falcon_paper_epoch_manager_cycle_completed_monotonic": paper_executor.time.monotonic(),
            "falcon_paper_epoch_manager_cycle_max_age_seconds": 60.0,
        }
        runtime = SimpleNamespace(
            CENTRAL_RUNTIME_READY=True, LOADED_BOTS={"FALCON": self._bound_manager(context, heartbeat)}
        )
        module = mock.patch.dict(sys.modules, {"main": runtime})
        module.start()
        self.addCleanup(module.stop)
        return heartbeat

    def test_falcon_epoch_executor_isolates_files_and_idempotency(self):
        self._initialize_state()
        legacy_positions_before = self.positions_file.read_bytes()
        legacy_seen_before = self.seen_file.read_bytes()
        context, paths = self._epoch_context("epoch-local-test")
        self._install_ready_manager(context)
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        plan, pair = self._opening_proposal(context)

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-local-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ):
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
            duplicate = paper_executor.execute_paper_from_engine(plan)

        self.assertTrue(opened["ok"])
        self.assertEqual(opened["payload"]["status"], "PAPER_OPENED")
        self.assertEqual(opened["payload"]["position"]["paper_epoch_id"], context.epoch_id)
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
        epoch_positions = json.loads(
            paths["paper_positions"].read_text(encoding="utf-8")
        )
        epoch_seen = json.loads(paths["paper_seen"].read_text(encoding="utf-8"))
        self.assertEqual(len(epoch_positions), 1)
        self.assertEqual(epoch_positions[0]["bot"], "FALCON")
        self.assertEqual(epoch_positions[0]["mode"], "PAPER")
        self.assertEqual(epoch_positions[0]["paper_epoch_id"], context.epoch_id)
        self.assertEqual(epoch_positions[0]["ny_date"], "2026-12-08")
        self.assertEqual(len(epoch_seen), 1)
        self.assertEqual(self.positions_file.read_bytes(), legacy_positions_before)
        self.assertEqual(self.seen_file.read_bytes(), legacy_seen_before)
        self.assertFalse(self.log_file.exists())
        events = [
            json.loads(line)
            for line in paths["paper_log"].read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            [event["event"] for event in events],
            ["PAPER_TRADE_OPENED", "PAPER_DUPLICATE_BLOCKED"],
        )
        self.assertTrue(
            all(
                event.get("bot") == "FALCON"
                and event.get("mode") == "PAPER"
                and event.get("paper_epoch_id") == context.epoch_id
                for event in events
            )
        )

    def test_falcon_epoch_entry_audit_write_failure_blocks_retry_and_health(self):
        context, paths = self._configure_epoch_fixture("epoch-entry-log-failure")
        self._install_ready_manager(context)
        paths["paper_positions"].write_text("[]\n", encoding="utf-8")
        paths["paper_seen"].write_text("{}\n", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )
        plan, pair = self._opening_proposal(context, ny_date="2026-12-12")
        append_jsonl = paper_executor._append_jsonl

        def fail_open_event(path, payload, **kwargs):
            if payload.get("event") == "PAPER_TRADE_OPENED":
                return False
            return append_jsonl(path, payload, **kwargs)

        with mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ), mock.patch.object(
            paper_executor, "_append_jsonl", side_effect=fail_open_event
        ):
            failed = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
            retry = paper_executor.execute_paper_from_engine(plan)
            health = paper_executor.paper_integrated_health()

        self.assertFalse(failed["ok"])
        self.assertEqual(
            failed["payload"]["status"],
            "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED",
        )
        self.assertTrue(failed["payload"]["position_persisted"])
        self.assertFalse(failed["payload"]["entry_audit_log_persisted"])
        self.assertFalse(retry["ok"])
        self.assertIn(
            "FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID",
            retry["payload"]["status"],
        )
        self.assertEqual(len(json.loads(paths["paper_positions"].read_text())), 1)
        self.assertEqual(paths["paper_log"].read_text(encoding="utf-8"), "")
        self.assertFalse(health["falcon_paper_epoch_entry_log_ready"])
        self.assertFalse(health["falcon_paper_epoch_admission_ready"])
        self.assertIn(
            "FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID",
            health["falcon_paper_epoch_entry_log_status"],
        )

    def test_falcon_epoch_admission_and_entry_do_not_require_legacy_state_files(self):
        context, paths = self._configure_epoch_fixture("epoch-without-legacy-state")
        self._install_ready_manager(context)
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )
        plan, pair = self._opening_proposal(context, ny_date="2026-12-12")

        with mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={
                "blocked": False,
                "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED",
            },
        ):
            health = paper_executor.paper_integrated_health()
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)

        self.assertFalse(health["admission_ready"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_MISSING")
        self.assertTrue(health["falcon_paper_epoch_persistence_state_ready"])
        self.assertTrue(health["falcon_paper_epoch_admission_ready"])
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())
        self.assertTrue(opened["ok"], opened)
        self.assertEqual(opened["payload"]["status"], "PAPER_OPENED")
        self.assertEqual(
            json.loads(paths["paper_positions"].read_text(encoding="utf-8"))[0][
                "paper_epoch_id"
            ],
            context.epoch_id,
        )
        entry_events = [
            json.loads(line)
            for line in paths["paper_log"].read_text(encoding="utf-8").splitlines()
        ]
        entry_events[0]["execution_mode"] = "LIVE"
        paths["paper_log"].write_text(
            "\n".join(json.dumps(event) for event in entry_events) + "\n",
            encoding="utf-8",
        )
        invalid_entry_state = paper_executor._falcon_paper_epoch_runtime_state()
        self.assertFalse(invalid_entry_state["ready"])
        self.assertIn("FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID", invalid_entry_state["status"])
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())

    def test_falcon_epoch_scanner_direct_write_drain_waits_through_entry_log(self):
        from runtime_drain_v1 import RuntimeDrainState

        state = RuntimeDrainState()
        context, paths = self._configure_epoch_fixture("epoch-drain-write")
        self._install_ready_manager(context)
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        plan, pair = self._opening_proposal(context)
        append = paper_executor._append_jsonl
        observed = []

        def shutdown_during_log(path, payload, **kwargs):
            state.begin_draining()
            observed.append((state.wait_for_shutdown_work(0), state.active_live_entries()))
            return append(path, payload, **kwargs)

        with mock.patch.object(paper_executor, "RUNTIME_DRAIN", state), mock.patch.object(
            paper_executor, "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED"},
        ), mock.patch.object(
            paper_executor, "_append_jsonl", side_effect=shutdown_during_log
        ):
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
            self.assertTrue(opened["ok"], opened["payload"]["status"])
            self.assertEqual(observed, [(False, 0)])
            self.assertTrue(state.wait_for_shutdown_work(0))
            previous = {k: p.read_bytes() for k, p in paths.items() if p.is_file()}
            retry = paper_executor.execute_paper_from_engine(plan)
            self.assertFalse(retry["ok"])
            self.assertEqual(retry["payload"]["status"], "ENTRY_BLOCKED_RUNTIME_DRAIN")
            self.assertEqual(previous, {k: p.read_bytes() for k, p in paths.items() if p.is_file()})

    def test_concurrent_falcon_epoch_entry_opens_one_isolated_position(self):
        self._initialize_state()
        legacy_positions_before = self.positions_file.read_bytes()
        legacy_seen_before = self.seen_file.read_bytes()
        context, paths = self._epoch_context("epoch-concurrent-local-test")
        self._install_ready_manager(context)
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        plan, pair = self._opening_proposal(context)
        barrier = threading.Barrier(8)

        def execute_concurrently(_index):
            barrier.wait(timeout=3)
            return paper_executor.execute_paper_from_engine({"plan": plan}, _epoch_projection=pair)

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: context.epoch_id,
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(execute_concurrently, range(8)))

        self.assertEqual(sum(bool(result["ok"]) for result in results), 1)
        self.assertEqual(
            sum(
                result["payload"]["status"] == "PAPER_DUPLICATE_BLOCKED"
                for result in results
            ),
            7,
        )
        epoch_positions = json.loads(
            paths["paper_positions"].read_text(encoding="utf-8")
        )
        epoch_seen = json.loads(paths["paper_seen"].read_text(encoding="utf-8"))
        self.assertEqual(len(epoch_positions), 1)
        self.assertEqual(epoch_positions[0]["paper_epoch_id"], context.epoch_id)
        self.assertEqual(epoch_positions[0]["mode"], "PAPER")
        self.assertEqual(len(epoch_seen), 1)
        self.assertEqual(self.positions_file.read_bytes(), legacy_positions_before)
        self.assertEqual(self.seen_file.read_bytes(), legacy_seen_before)

    def test_falcon_epoch_executor_rejects_missing_ny_date_without_writes(self):
        self._initialize_state()
        legacy_positions_before = self.positions_file.read_bytes()
        legacy_seen_before = self.seen_file.read_bytes()
        context, paths = self._epoch_context("epoch-local-test")
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        epoch_positions_before = paths["paper_positions"].read_bytes()
        epoch_seen_before = paths["paper_seen"].read_bytes()
        plan = self._plan(
            "FALCON-PAPER-EPOCH:epoch-local-test:missing-ny-date-signal"
        )
        plan["payload"].update(
            {
                "bot": "FALCON",
                "signal_id": "missing-ny-date-signal",
                "paper_epoch_id": "epoch-local-test",
                "execution_mode": "PAPER",
            }
        )

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-local-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ):
            result = paper_executor.execute_paper_from_engine(plan)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "FALCON_PAPER_EPOCH_SIGNAL_DATE_INVALID",
        )
        self.assertFalse(result["payload"]["exchange_executor_called"])
        self.assertEqual(self.positions_file.read_bytes(), legacy_positions_before)
        self.assertEqual(self.seen_file.read_bytes(), legacy_seen_before)
        self.assertEqual(paths["paper_positions"].read_bytes(), epoch_positions_before)
        self.assertEqual(paths["paper_seen"].read_bytes(), epoch_seen_before)

    def test_epoch_health_and_open_positions_quarantine_legacy_falcon(self):
        context, paths = self._configure_epoch_fixture()
        legacy_positions = [
            self._position("DONKEY", "donkey-open"),
            self._position("FALCON", "falcon-legacy-open"),
        ]
        legacy_seen = {
            "donkey-open": {"bot": "DONKEY", "mode": "PAPER"},
            "falcon-legacy-open": {"bot": "FALCON", "mode": "PAPER"},
        }
        epoch_positions = [
            self._position("FALCON", "falcon-epoch-open", epoch_id=context.epoch_id)
        ]
        epoch_key = epoch_positions[0]["idempotency_key"]
        epoch_seen = {epoch_key: self._epoch_marker(epoch_positions[0])}
        self.positions_file.write_text(json.dumps(legacy_positions), encoding="utf-8")
        self.seen_file.write_text(json.dumps(legacy_seen), encoding="utf-8")
        paths["paper_positions"].write_text(json.dumps(epoch_positions), encoding="utf-8")
        self._write_openings(paths["paper_log"], epoch_positions)
        paths["paper_seen"].write_text(json.dumps(epoch_seen), encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )

        health = paper_executor.paper_integrated_health()
        self.assertTrue(health["state_files_valid"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_PRESENT")
        self.assertEqual(health["open_positions"], 2)
        self.assertEqual(health["total_positions"], 2)
        self.assertEqual(health["seen_count"], 3)
        self.assertEqual(health["quarantined_legacy_falcon_positions"], 1)
        self.assertTrue(health["falcon_paper_epoch_routing_ready"])
        self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertEqual(
            health["falcon_paper_epoch_runtime_integration_status"],
            "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
        )
        self.assertEqual(
            health["admission_status"],
            "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE",
        )
        self.assertFalse(health["admission_ready"])

        open_result = paper_executor.get_paper_integrated_open_positions()
        self.assertTrue(open_result["ok"])
        self.assertEqual(open_result["count"], 2)
        self.assertEqual(
            {position["idempotency_key"] for position in open_result["positions"]},
            {"donkey-open", epoch_key},
        )

    def test_epoch_health_fails_closed_on_missing_or_wrong_owner_epoch_files(self):
        context, paths = self._configure_epoch_fixture()
        self.positions_file.write_text("[]", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")

        missing = paper_executor.paper_integrated_health()
        self.assertEqual(
            missing["state_files_status"], "FALCON_PAPER_EPOCH_STATE_FILES_MISSING"
        )
        self.assertFalse(missing["state_files_valid"])
        self.assertIsNone(missing["open_positions"])

        paths["paper_positions"].write_text(
            json.dumps([self._position("FALCON", "wrong-epoch", epoch_id="other-epoch")]),
            encoding="utf-8",
        )
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        invalid = paper_executor.paper_integrated_health()
        self.assertEqual(invalid["state_files_status"], "PAPER_STATE_FILES_INVALID")
        self.assertFalse(invalid["state_files_valid"])
        self.assertIsNone(invalid["total_positions"])

    def test_epoch_health_fails_closed_on_inconsistent_simulated_fill_receipt(self):
        context, paths = self._configure_epoch_fixture()
        position = self._position(
            "FALCON", "epoch-fill-receipt", epoch_id=context.epoch_id
        )
        self._write_openings(paths["paper_log"], [position])
        paths["paper_positions"].write_text(
            json.dumps([position]), encoding="utf-8"
        )
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )

        valid = paper_executor.paper_integrated_health()
        self.assertTrue(valid["falcon_paper_epoch_persistence_state_ready"], valid)
        self.assertEqual(valid["falcon_paper_epoch_open_positions"], 1)

        for conflict in (
            {"execution_mode": "LIVE"},
            {"registry_mode": "REAL"},
            {"metadata": {"execution_mode": "LIVE"}},
        ):
            conflicting_position = {**position, **conflict}
            paths["paper_positions"].write_text(
                json.dumps([conflicting_position]), encoding="utf-8"
            )
            invalid = paper_executor.paper_integrated_health()
            self.assertFalse(
                invalid["falcon_paper_epoch_persistence_state_ready"],
                conflict,
            )
            self.assertEqual(
                invalid["falcon_paper_epoch_persistence_state_status"],
                "PAPER_STATE_FILES_INVALID",
                conflict,
            )

        position["simulated_fill"]["price"] = 101.0
        paths["paper_positions"].write_text(
            json.dumps([position]), encoding="utf-8"
        )
        invalid = paper_executor.paper_integrated_health()
        self.assertFalse(
            invalid["falcon_paper_epoch_persistence_state_ready"], invalid
        )
        self.assertEqual(
            invalid["falcon_paper_epoch_persistence_state_status"],
            "PAPER_STATE_FILES_INVALID",
        )
        self.assertIsNone(invalid["falcon_paper_epoch_open_positions"])

    def test_epoch_persisted_stops_cannot_lose_protection(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        for side, initial, weaker, tighter in (
            ("LONG", 95.0, 90.0, 105.0),
            ("SHORT", 105.0, 110.0, 95.0),
        ):
            base = self._position("FALCON", "protected", epoch_id=context.epoch_id, short=side == "SHORT")
            base.update(side=side, sl_initial=initial, sl_current=initial)
            base["simulated_disaster_stop"] = paper_executor.build_epoch_disaster_stop(base)
            self._write_openings(paths["paper_log"], [base])
            for change in (
                {"sl_current": weaker},
                {"sl_initial": tighter},
                {"sl_initial": 100.0},
                {"sl_current": True},
                {"sl_current": "95"},
                {"sl_initial": 10**400},
                {"breakeven": 0},
                {"trailing_active": "false"},
                {"breakeven": True, "trailing_active": True, "sl_current": 100.0},
                {"side": "INVALID"},
                {"breakeven": True},
                {"trailing_active": True, "sl_current": tighter},
                {"sl_current": tighter},
            ):
                with self.subTest(side=side, change=change):
                    paths["paper_positions"].write_text(
                        json.dumps([{**base, **change}]), encoding="utf-8"
                    )
                    state = paper_executor._falcon_paper_epoch_runtime_state()
                    self.assertFalse(state["ready"])
                    self.assertEqual(state["status"], "PAPER_STATE_FILES_INVALID")
            for change in (
                {},
                {"breakeven": True, "sl_current": 100.0},
                {"breakeven": True, "trailing_active": True, "sl_current": tighter},
            ):
                with self.subTest(side=side, valid=change):
                    paths["paper_positions"].write_text(
                        json.dumps([{**base, **change}]), encoding="utf-8"
                    )
                    self.assertTrue(paper_executor._falcon_paper_epoch_runtime_state()["ready"])

    def test_epoch_anonymous_position_without_opening_receipt_is_rejected(self):
        context, paths = self._configure_epoch_fixture()
        position = self._position("FALCON", "anonymous", epoch_id=context.epoch_id)
        position.pop("source", None)
        self.assertFalse(
            paper_executor._falcon_paper_epoch_entry_log_state(context, [position])["ready"]
        )

    def test_epoch_health_does_not_fallback_to_legacy_when_context_is_invalid(self):
        self.positions_file.write_text(
            json.dumps([self._position("FALCON", "legacy-only-open")]),
            encoding="utf-8",
        )
        self.seen_file.write_text("{}", encoding="utf-8")
        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: "epoch-invalid-test",
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(paper_executor, "DATA_DIR", self.root), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            side_effect=ValueError("invalid test context"),
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": True, "status": "FALCON_PAPER_EPOCH_CONFIGURATION_INVALID"},
        ):
            health = paper_executor.paper_integrated_health()
            open_result = paper_executor.get_paper_integrated_open_positions()

        self.assertFalse(health["state_files_valid"])
        self.assertIsNone(health["open_positions"])
        self.assertEqual(
            health["state_files_status"],
            "FALCON_PAPER_EPOCH_CONTEXT_LOAD_FAILED:ValueError",
        )
        self.assertFalse(open_result["ok"])
        self.assertIsNone(open_result["positions"])

    def test_epoch_reconciliation_gate_quarantines_unchanged_legacy_latch(self):
        context, _paths = self._epoch_context("epoch-gate-test")
        legacy_latch = self.root / "legacy-falcon-latch.json"
        legacy_latch.write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
                    "reconciliation_required": True,
                    "reason": "historical signal cannot be reconciled",
                }
            ),
            encoding="utf-8",
        )
        original_bytes = legacy_latch.read_bytes()
        runtime_main = SimpleNamespace(
            LOADED_BOTS={"FALCON": SimpleNamespace(HEALTH={})}
        )

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: context.epoch_id,
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(paper_executor, "DATA_DIR", self.root), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ), mock.patch.dict(paper_executor.sys.modules, {"main": runtime_main}):
            gate = paper_executor._falcon_paper_reconciliation_gate()

        self.assertEqual(
            gate,
            {
                "blocked": False,
                "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED",
            },
        )
        self.assertEqual(legacy_latch.read_bytes(), original_bytes)

    def test_epoch_reconciliation_gate_still_blocks_runtime_reconciliation_flag(self):
        context, _paths = self._epoch_context("epoch-in-memory-block-test")
        runtime_main = SimpleNamespace(
            LOADED_BOTS={
                "FALCON": SimpleNamespace(
                    HEALTH={"falcon_paper_persistence_reconciliation_required": True}
                )
            }
        )

        with mock.patch.dict(
            paper_executor.os.environ,
            {
                paper_executor.FALCON_PAPER_EPOCH_ID_ENV: context.epoch_id,
                paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: "a" * 40,
            },
        ), mock.patch.object(paper_executor, "DATA_DIR", self.root), mock.patch.object(
            paper_executor,
            "load_configured_active_falcon_paper_epoch_context",
            return_value=context,
        ), mock.patch.dict(paper_executor.sys.modules, {"main": runtime_main}):
            gate = paper_executor._falcon_paper_reconciliation_gate()

        self.assertEqual(
            gate,
            {
                "blocked": True,
                "status": "FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY",
            },
        )

    def test_epoch_persistence_health_is_separate_and_never_releases_admission(self):
        context, paths = self._configure_epoch_fixture()
        positions = [self._position("FALCON", "epoch-open", epoch_id=context.epoch_id)]
        positions[0]["ny_date"] = "2026-12-08"
        closed = self._position(
            "FALCON", "epoch-closed", status="CLOSED", epoch_id=context.epoch_id, ny_date="2026-12-07"
        )
        closed["ny_date"] = "2026-12-07"
        positions.append(closed)
        self._write_openings(paths["paper_log"], positions)
        seen = {row["idempotency_key"]: self._epoch_marker(row) for row in positions}
        paths["paper_positions"].write_text(json.dumps(positions), encoding="utf-8")
        paths["paper_seen"].write_text(json.dumps(seen), encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ):
            health = paper_executor.paper_integrated_health()
            epoch_positions = paper_executor.get_falcon_paper_epoch_positions()
            epoch_state = paper_executor.get_falcon_paper_epoch_state()

        self.assertTrue(health["falcon_paper_epoch_persistence_state_ready"])
        self.assertEqual(health["falcon_paper_epoch_persistence_state_status"], "FALCON_PAPER_EPOCH_STATE_READY")
        self.assertEqual(health["falcon_paper_epoch_open_positions"], 1)
        # Old shared state and the legacy reconciliation latch still gate the
        # whole executor. An isolated epoch snapshot is diagnostic, not a bypass.
        self.assertFalse(health["admission_ready"])
        self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertTrue(epoch_positions["ok"])
        self.assertEqual(epoch_positions["count"], 1)
        self.assertEqual(epoch_positions["positions"][0]["idempotency_key"], positions[0]["idempotency_key"])
        self.assertTrue(epoch_state["ok"])
        self.assertEqual(epoch_state["count"], 2)
        self.assertEqual(len(epoch_state["open_positions"]), 1)
        self.assertEqual(
            {position["ny_date"] for position in epoch_state["positions"]},
            {"2026-12-07", "2026-12-08"},
        )
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())

    def test_epoch_admission_uses_isolated_state_when_shared_ledger_is_missing(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={
                "blocked": False,
                "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED",
            },
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_epoch_manager_gate",
            return_value={"ready": True, "status": "MANAGEMENT_CYCLE_COMPLETE"},
        ):
            health = paper_executor.paper_integrated_health()

        # The shared multi-bot executor remains blocked; this says only that a
        # separately bound Falcon epoch has a valid isolated PAPER authority.
        self.assertFalse(health["state_files_valid"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_MISSING")
        self.assertFalse(health["admission_ready"])
        self.assertTrue(health["falcon_paper_epoch_persistence_state_ready"])
        self.assertTrue(health["falcon_paper_epoch_admission_ready"])
        self.assertTrue(health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertTrue(health["falcon_legacy_history_quarantined"])
        self.assertFalse(health["falcon_paper_epoch_registry_authoritative"])
        self.assertEqual(
            health["falcon_paper_epoch_registry_status"],
            "ISOLATED_REGISTRY_READ_ONLY_NOT_PROJECTED",
        )
        self.assertEqual(
            health["falcon_paper_epoch_runtime_integration_status"],
            "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED",
        )
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())

    def _ready_epoch(self, epoch_id="epoch-local-test"):
        context, paths = self._configure_epoch_fixture(epoch_id)
        self.enterContext(mock.patch.object(
            paper_executor, "_falcon_paper_reconciliation_gate", _FALCON_PAPER_RECONCILIATION_GATE_IMPL
        ))
        self._install_ready_manager(context)
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        return context, paths

    def test_epoch_fresh_heartbeat_does_not_authorize_another_storage_binding(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        reason = "FALCON_PAPER_EPOCH_MANAGER_BINDING_MISMATCH"
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_manager_ready"])
        pristine = {key: path.read_bytes() for key, path in paths.items()}
        changes = [
            (bot, "FALCON_PAPER_EPOCH_CONTEXT", None),
            (bot, "FALCON_PAPER_EPOCH_CONFIGURED", 1),
            (bot, "FALCON_MODE", "VERIFY"),
            (bot, "central_trade_registry", object()),
            (context.registry, "DATA_DIR", str(self.root)),
            (context.registry, "TRADE_REGISTRY_FILE", str(self.root / "shared.json")),
            (context.registry, "TRADE_REGISTRY_LEGACY_FILE", str(self.root / "shared.json")),
        ]
        for field, wrong in (
            ("epoch_id", "another-epoch"), ("epoch_dir", self.root),
            ("source_commit", "c" * 40), ("signal_candle_cutoff_ms", 1),
            ("legacy_latch_sha256", "d" * 64), ("legacy_history_status", "UNKNOWN"),
            ("registry", SimpleNamespace(**vars(context.registry))),
        ):
            stale = SimpleNamespace(**{**vars(context), field: wrong})
            changes.append((bot, "FALCON_PAPER_EPOCH_CONTEXT", stale))
        for attr, key in epoch_registry.EPOCH_REDIS_BINDINGS.items():
            changes.append((bot, attr, key))
            changes.append((bot, attr, context.redis_key(key).replace(context.epoch_id, "other-epoch")))
        for target, field, value in changes:
            with self.subTest(field=field, value=value), mock.patch.object(target, field, value):
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertEqual(health["falcon_paper_epoch_manager_status"], reason)
                denied = paper_executor.execute_paper_from_engine(plan)
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["payload"]["status"], reason)
                self.assertFalse(denied["payload"]["exchange_executor_called"])
                self.assertEqual(pristine, {key: path.read_bytes() for key, path in paths.items()})
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])

    def test_marked_epoch_plan_cannot_be_relabelled_or_fall_back_to_shared_state(self):
        context, paths = self._ready_epoch()
        self.positions_file.write_text("[]", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")
        def snapshot():
            return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        before = snapshot()
        for owner in ("DONKEY", " FALCON ", "falcon", None, "FALCON"):
            for marker in ("all", "idempotency_key", "paper_epoch_id", "signal_birth_json"):
                with self.subTest(owner=owner, marker=marker), mock.patch.dict(paper_executor.os.environ):
                    plan = self._epoch_plan(context)
                    plan["payload"]["bot"] = owner
                    if owner == "FALCON":
                        paper_executor.os.environ.pop(paper_executor.FALCON_PAPER_EPOCH_ID_ENV)
                        paper_executor.os.environ.pop(paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV)
                    if marker != "all":
                        if marker != "idempotency_key":
                            plan["idempotency_key"] = "unmarked"
                        for key in ("paper_epoch_id", "signal_birth_json", "signal_identity_receipt"):
                            if key != marker:
                                del plan["payload"][key]
                    denied = paper_executor.execute_paper_from_engine({"plan": plan})
                    self.assertFalse(denied["ok"])
                    self.assertEqual(denied["payload"]["status"], "FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH")
                    self.assertEqual(before, snapshot())

    def test_epoch_binds_execution_and_recovery_to_original_signal(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        def snapshot():
            return {name: path.read_bytes() for name, path in paths.items()}

        before = snapshot()
        for field, value in (
            ("signal_ts", context.signal_candle_cutoff_ms + 1),
            ("ny_date", "2026-12-09"), ("symbol", "SOLUSDT"),
            ("setup", "FALCON30"), ("timeframe", "30m"),
            ("signal_birth_json", None),
        ):
            with self.subTest(field=field), mock.patch.dict(plan["payload"], {field: value}):
                denial = paper_executor.execute_paper_from_engine(plan)
                self.assertFalse(denial["ok"])
                self.assertEqual(denial["payload"]["status"], "FALCON_PAPER_EPOCH_PLAN_BIRTH_MISMATCH")
                self.assertFalse(denial["payload"]["exchange_executor_called"])
                self.assertEqual(before, snapshot())

        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        with mock.patch.dict(paper_executor.os.environ, FALCON_PAPER_NOTIONAL_USDT="5"):
            self.assertTrue(paper_executor.get_falcon_paper_epoch_state()["ok"])
        pristine = snapshot()
        for fault in ("old-candle", "both-dates", "no-plan", "different-asset"):
            with self.subTest(fault=fault):
                row, = json.loads(pristine["paper_positions"])
                payload = row["raw_plan"]["payload"]
                if fault == "old-candle":
                    payload["signal_ts"] = context.signal_candle_cutoff_ms
                elif fault == "both-dates":
                    row["ny_date"] = payload["ny_date"] = "2026-12-09"
                elif fault == "no-plan":
                    del row["raw_plan"]
                else:
                    payload["symbol"] = "ETHUSDT"
                paths["paper_positions"].write_text(json.dumps([row]), encoding="utf-8")
                self._write_openings(paths["paper_log"], [row])
                evidence = snapshot()
                self.assertFalse(paper_executor.get_falcon_paper_epoch_state()["ok"])
                self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_entry_log_ready"])
                self.assertEqual(evidence, snapshot())

    def _opening_proposal(self, ctx, **facts):
        signal = {}
        plan = self._epoch_plan(ctx, capture=signal, **facts)
        return plan, _EPOCH_FIXTURE["synthetic_proposal"](ctx, plan, signal)

    def test_epoch_projection_requires_consistent_execution_facts_even_with_fresh_digest(self):
        from falcon_paper_epoch_sizing import epoch_entry_projections_match, epoch_projection_digest

        ctx, _ = self._ready_epoch()
        plan, (signal, event) = self._opening_proposal(ctx)
        decision = event["execution_decision"]
        trade = paper_executor._build_trade_id(plan)
        row = dict(raw_plan=plan, trade_id=trade, capital_allocated=plan["capital_allocated"])

        def matches(s, e):
            bound = dict(row, epoch_projection_sha256=epoch_projection_digest(s, e))
            return epoch_entry_projections_match(ctx, [bound], [s], [e])

        self.assertTrue(matches(signal, event))
        for name, change in (
            ("event-bot", {"bot": "OTHER"}),
            ("context-bot", {"context": {"bot": "OTHER"}}),
            ("event-side", {"direction": "SELL"}),
            ("entry-alias", {"initial_stop": 99.0}),
            ("event-signal", {"signal_id": "another-signal"}),
            ("event-idem", {"idempotency_key": "another-key"}),
            ("result", {"result": "DENY"}),
            ("risk-bool", {"risk_pct": True}),
            ("event-order", {"exchange_order_id": "foreign"}),
        ):
            with self.subTest(event=name):
                self.assertFalse(matches(signal, dict(event, **change)))
        for name, change in (
            ("unknown-fill", {"position_persisted": False}),
            ("pending", {"reconciliation_required": True}),
            ("owner", {"bot": "OTHER"}),
            ("reason", {"reasons": ["RISK_DENIED"]}),
            ("status", {"result": "DENY"}),
        ):
            with self.subTest(decision=name):
                self.assertFalse(matches(signal, dict(event, execution_decision=dict(decision, **change))))
        for name, change in (
            ("decision", {"execution_decision": {"allowed": False, "decision": "DENY"}}),
            ("context", {"context": {"bot": "OTHER"}}),
            ("order", {"exchange_order_id": "foreign"}),
            ("signal-side", {"direction": "SELL"}),
            ("signal-stop", {"initial_stop": 99.0}),
            ("bool-risk", {"risk_pct": True}),
        ):
            with self.subTest(signal=name):
                self.assertFalse(matches(dict(signal, **change), event))

    def test_epoch_conflicting_event_owner_rejected_before_first_write(self):
        ctx, _ = self._ready_epoch()
        plan, (signal, event) = self._opening_proposal(ctx)
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        result = paper_executor.execute_paper_from_engine(
            plan, _epoch_projection=(signal, dict(event, bot="OTHER")),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED")
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_unpaired_direct_plan_cannot_open(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        for envelope in (plan, {"plan": plan}, {"payload": {"plan": plan}}):
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            result = paper_executor.execute_paper_from_engine(envelope)
            self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
            self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_PROJECTION_REQUIRED")
            self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])

    def test_epoch_opening_cannot_replace_receipt_changed_after_admission_sample(self):
        ctx, paths = self._ready_epoch()
        first, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(first, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        rows = json.loads(paths["paper_positions"].read_bytes())
        next_plan, next_pair = self._opening_proposal(ctx, symbol="ETHUSDT")
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"

        def sample():
            digest = json.loads(receipt.read_bytes())["sha256"]
            return paper_executor.EpochAdmissionEvidence.capture(rows, [pair[1]], next_pair[1], digest)

        stale = sample()
        successor = paper_executor._read_receipt(ctx)
        successor["before"] = "b" * 64
        paper_executor._save_receipt(ctx, successor)
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        with mock.patch.object(bot, "_falcon_epoch_entry_evidence", return_value=stale):
            denied = paper_executor.execute_paper_from_engine(next_plan, _epoch_projection=next_pair)
        self.assertEqual(denied["payload"]["status"], "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED")
        self.assertFalse(denied["ok"] or denied["payload"]["exchange_executor_called"])
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})
        with mock.patch.object(bot, "_falcon_epoch_entry_evidence", return_value=sample()):
            self.assertTrue(paper_executor.execute_paper_from_engine(next_plan, _epoch_projection=next_pair)["ok"])
        self.assertEqual(len(json.loads(paths["paper_positions"].read_bytes())), 2)

    def test_epoch_proposal_never_creates_position_during_recovery(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        empty = paper_executor.get_falcon_paper_epoch_state(for_http=True)
        self.assertIs(empty.get("outcome_confirmed"), True)
        self.assertEqual(paper_executor.paper_integrated_health(for_http=True)[
            "falcon_paper_epoch_pending_outcome"], 0)
        before = {p: p.read_bytes() for p in paths.values()}
        with mock.patch.object(paper_executor, "_write_json", return_value=False):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_PERSISTENCE_FAILED")
        self.assertIsNone(result["payload"]["position_persisted"])
        self.assertIs(result["payload"]["reconciliation_required"], True)
        self.assertTrue((ctx.epoch_dir / "paper_opening_receipt.json").is_file())
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        with self.assertRaises(ValueError):
            paper_executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)
        self.assertIsNotNone(paper_executor.epoch_snapshot_error(ctx, []))
        http_state = paper_executor.get_falcon_paper_epoch_state(for_http=True)
        self.assertTrue(http_state.get("ok"))
        self.assertEqual(http_state["open_positions"], [])
        self.assertIs(http_state.get("outcome_confirmed"), False)
        self.assertIsNone(http_state.get("pending_outcome"))
        health = paper_executor.paper_integrated_health(for_http=True)
        self.assertIsNone(health["falcon_paper_epoch_pending_outcome"])
        self.assertTrue(health["falcon_reconciliation_required"])
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        self.assertEqual(before, {p: p.read_bytes() for p in paths.values()})

    def test_epoch_projection_publication_preserves_changed_authority(self):
        import hashlib

        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        rows = json.loads(paths["paper_positions"].read_bytes())
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        latch = ctx.state_path("reconciliation_latch")
        original = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        save = paper_executor.write_paper_bytes_atomically
        transition = paper_executor.epoch_pending_projection
        pending = transition(ctx, rows)
        for case in ("receipt", "latch", "latch_after", "successor"):
            if case == "successor":
                digest = transition(ctx, rows, finish="VERIFIED", expected=pending)
                original[receipt] = receipt.read_bytes()
            expected = original.copy()
            touched = []

            def publish(path, content, *, after_temp_fsync=None):
                def interfere():
                    touched.append(path)
                    if case in ("receipt", "successor"):
                        doc = paper_executor._read_receipt(ctx)
                        if case == "successor":
                            doc["before"] = "f" * 64
                        else:
                            doc["status"] = "CONFLICT"
                        doc["sha256"] = hashlib.sha256(paper_executor._entry_bytes(doc)).hexdigest()
                        expected[receipt] = paper_executor._entry_bytes(doc)
                        save(receipt, expected[receipt])
                    elif case == "latch":
                        expected[latch] = json.dumps(dict(json.loads(original[latch]),
                                                          reconciliation_required=True)).encode()
                        save(latch, expected[latch])
                    if after_temp_fsync:
                        after_temp_fsync()

                save(path, content, after_temp_fsync=interfere)
                if case == "latch_after":
                    expected[receipt] = content
                    expected[latch] = json.dumps(dict(json.loads(original[latch]),
                                                      reconciliation_required=True)).encode()
                    save(latch, expected[latch])

            with self.subTest(case=case), mock.patch.object(paper_executor, "write_paper_bytes_atomically", publish):
                if case == "successor":
                    with self.assertRaisesRegex(paper_executor.EpochProjectionConflict, "RECEIPT_CHANGED"):
                        paper_executor.confirm_epoch_projection(ctx, rows, digest, pair_unchanged=False)
                else:
                    with self.assertRaises(ValueError):
                        transition(ctx, rows, finish="ATTEMPTED", expected=pending)
                self.assertEqual(touched, [receipt])
                self.assertEqual(expected, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})
            for path in (receipt, latch):
                save(path, original[path])

    def test_epoch_latch_memory_only_vetoes_repair_and_projection(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        with mock.patch.object(paper_executor, "_append_jsonl", return_value=False):
            attempt = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(attempt["payload"]["status"], "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED")
        rows = json.loads(paths["paper_positions"].read_bytes())

        def snapshot():
            return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}

        veto = {"falcon_paper_persistence_reconciliation_required": True}
        before = snapshot()
        with mock.patch.dict(bot.HEALTH, veto):
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
            self.assertEqual(before, snapshot())
        pending = {"falcon_paper_epoch_projection_status": "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING"}
        with mock.patch.dict(bot.HEALTH, pending):
            self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
            token = paper_executor.epoch_pending_projection(ctx, rows)
            self.assertEqual(token[0], "PENDING")
        before = snapshot()
        with mock.patch.dict(bot.HEALTH, veto):
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
            self.assertEqual(paper_executor.get_falcon_paper_epoch_management_state()["positions"], rows)
            with self.assertRaises(ValueError):
                paper_executor.epoch_pending_projection(ctx, rows, finish="ATTEMPTED", expected=token)
            self.assertEqual(before, snapshot())

    def test_epoch_recovery_does_not_certify_a_different_selected_context(self):
        current, paths = self._ready_epoch()
        other, other_paths = self._epoch_context("previous-epoch")
        wrong_commit = SimpleNamespace(**{**vars(current), "source_commit": "e" * 40})
        before = {p: p.read_bytes() for p in [*paths.values(), *other_paths.values()] if p.is_file()}
        for stale in (other, wrong_commit, None):
            with self.subTest(stale=stale), mock.patch.object(paper_executor, "_opening_status",
                                                              wraps=paper_executor._opening_status) as proof:
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(stale))
                proof.assert_not_called()
                self.assertEqual(before, {p: p.read_bytes() for p in before})
        loader = paper_executor.load_configured_active_falcon_paper_epoch_context

        def changed_after_read(*_):
            loader.return_value = wrong_commit
            return None

        with mock.patch.object(paper_executor, "_opening_status", side_effect=changed_after_read) as proof:
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(current))
            proof.assert_called_once()
        loader.return_value = current
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(current))

    def test_epoch_recovery_rechecks_before_replacing_seen_or_journal(self):
        import stat

        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        seen, log = paths["paper_seen"], paths["paper_log"]
        positions = paths["paper_positions"]
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        latch = paths["reconciliation_latch"]
        write = paper_executor._write_json

        def skip_seen(path, data, **kwargs):
            return path != seen and write(path, data, **kwargs)

        with mock.patch.object(paper_executor, "_write_json", skip_seen):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_SEEN_WRITE_UNCONFIRMED")

        def snapshot():
            return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}

        original = snapshot()
        successor = self._advanced_opening_receipt(ctx)
        raised = dict(json.loads(original[latch]), reconciliation_required=True)
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        sync = paper_state_storage.os.fsync
        for stage in ("marker", "journal"):
            if stage == "journal":
                with mock.patch.object(paper_executor, "_append_jsonl", return_value=False):
                    self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                self.assertEqual(json.loads(seen.read_bytes()), {
                    plan["idempotency_key"]: json.loads(original[receipt])["marker"],
                })
            baseline = snapshot()
            for target, change in (
                (receipt, original[receipt][:-1]), (receipt, successor),
                (latch, json.dumps(raised).encode()),
                (paths["lifecycle_log"], b'{}\n'), (paths["outcome_stats"], b"{}"),
                (positions, b"[]"), (seen, b'{"other":{}}'), (log, b'{}\n'), (None, None),
            ):
                expected = baseline.copy()
                hits = []

                def interfere(fd):
                    sync(fd)
                    if not hits and stat.S_ISREG(paper_state_storage.os.fstat(fd).st_mode):
                        hits.append(stage)
                        if target is None:
                            bot.HEALTH["falcon_paper_persistence_reconciliation_required"] = True
                        else:
                            target.write_bytes(change)
                            expected[target] = change

                with self.subTest(stage=stage, target=target), mock.patch.dict(bot.HEALTH), \
                        mock.patch.object(paper_state_storage.os, "fsync", interfere):
                    self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                    self.assertEqual(hits, [stage])
                    self.assertEqual(expected, snapshot())
                for path in baseline:
                    if path.read_bytes() != baseline[path]:
                        path.write_bytes(baseline[path])
        for _ in range(2):
            self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(json.loads(log.read_bytes()), json.loads(original[receipt])["opening"])
        self.assertEqual(original[positions], positions.read_bytes())
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])

    @staticmethod
    def _advanced_opening_receipt(ctx):
        import hashlib

        doc = paper_executor._read_receipt(ctx)
        doc["status"] = "ATTEMPTED"
        doc["sha256"] = hashlib.sha256(paper_executor._entry_bytes(doc)).hexdigest()
        return paper_executor._entry_bytes(doc)

    def test_epoch_recovery_rejects_transient_journal_or_superseded_receipt(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        with mock.patch.object(paper_executor, "_append_jsonl", return_value=False):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED")
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        log = paths["paper_log"]
        successor = self._advanced_opening_receipt(ctx)

        def snapshot():
            return {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}

        # A transient prefix used to stage the journal can differ even if
        # the live file has already returned to its validated bytes at fsync.
        read = paper_state_storage.read_paper_text
        displaced = []

        def staged_read(path, **kwargs):
            if path == log:
                displaced.append(path)
                return '{}\n'
            return read(path, **kwargs)

        before = snapshot()
        with self.subTest("staged"), mock.patch.object(paper_state_storage, "read_paper_text", staged_read):
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
            self.assertEqual(displaced, [log])
            self.assertEqual(before, snapshot())

        log.write_bytes(before[log])
        append = paper_executor._append_jsonl

        def change_after_publish(*args, **kwargs):
            ok = append(*args, **kwargs)
            receipt.write_bytes(successor)
            return ok

        with mock.patch.object(paper_executor, "_append_jsonl", change_after_publish):
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(receipt.read_bytes(), successor)
        self.assertEqual(json.loads(log.read_bytes()), json.loads(before[receipt])["opening"])

    def test_epoch_recovery_cannot_complete_contradictory_rehashed_receipt(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        with mock.patch.object(paper_executor, "_append_jsonl", return_value=False):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED")
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        positions = paths["paper_positions"]
        valid_receipt, valid_rows = receipt.read_bytes(), positions.read_bytes()
        doc = paper_executor._read_receipt(ctx)
        self.assertEqual(doc["status"], "PENDING")
        doc["event"]["execution_decision"]["reconciliation_required"] = True
        digest = paper_executor.epoch_projection_digest(doc["signal"], doc["event"])
        doc["projection"] = digest
        doc["opening"]["result"]["position"]["epoch_projection_sha256"] = digest
        doc["event_sha256"] = paper_executor.EpochAdmissionEvidence.capture(
            [], [], doc["event"], None
        ).event_sha256
        row, = json.loads(valid_rows)
        row["epoch_projection_sha256"] = digest
        positions.write_bytes(paper_executor._entry_bytes([row]))
        paper_executor._save_receipt(ctx, doc)
        self.assertEqual(paper_executor._read_receipt(ctx), doc)
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        with self.assertRaisesRegex(ValueError, "EPOCH_RECEIPT_MISMATCH"):
            paper_executor._bound_receipt(ctx, [row])
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

        # Positive control: identical interruption with the original evidence.
        positions.write_bytes(valid_rows)
        receipt.write_bytes(valid_receipt)
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(json.loads(paths["paper_log"].read_bytes()), json.loads(valid_receipt)["opening"])

    def test_epoch_recovery_requires_intact_pending_receipt_and_prefix(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        with mock.patch.object(paper_executor, "_append_jsonl", return_value=False):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_ENTRY_AUDIT_LOG_FAILED")
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        valid = receipt.read_bytes()
        log = paths["paper_log"]
        for path, damaged in ((receipt, valid[:-1]), (receipt, b'{"status":"VERIFIED",' + valid[1:]),
                              (log, b'{"event":'), (log, b'{}\n')):
            with self.subTest(file=path.name):
                prior = path.read_bytes()
                path.write_bytes(damaged)
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})
                path.write_bytes(prior)
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        rows = json.loads(paths["paper_positions"].read_bytes())
        self.assertEqual(json.loads(log.read_bytes()), json.loads(valid)["opening"])
        pending = paper_executor.epoch_pending_projection(ctx, rows)
        self.assertEqual(pending[0], "PENDING")
        with self.assertRaises(ValueError):
            paper_executor.epoch_pending_projection(ctx, rows, finish="ACKNOWLEDGED", expected=pending)
        attempted = paper_executor.epoch_pending_projection(ctx, rows, finish="ATTEMPTED", expected=pending)
        ack = paper_executor.epoch_pending_projection(ctx, rows, finish="ACKNOWLEDGED", expected=attempted)
        self.assertEqual(ack, ("ACKNOWLEDGED", *pending[1:3], json.loads(receipt.read_bytes())["sha256"]))
        self.assertEqual(len({pending[-1], attempted[-1], ack[-1]}), 3)
        acknowledged = receipt.read_bytes()
        successor = paper_executor._read_receipt(ctx)
        successor["before"] = "a" * 64
        paper_executor._save_receipt(ctx, successor)
        replaced = receipt.read_bytes()
        for finish in ("VERIFIED", "CONFLICT"):
            with self.assertRaises(paper_executor.EpochProjectionConflict):
                paper_executor.epoch_pending_projection(ctx, rows, finish=finish, expected=ack)
            self.assertEqual(receipt.read_bytes(), replaced)
        receipt.write_bytes(acknowledged)
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        for stale in (None, pending, ("ACKNOWLEDGED", {}, ack[2])):
            with self.assertRaises(paper_executor.EpochProjectionConflict):
                paper_executor.epoch_pending_projection(ctx, rows, finish="VERIFIED", expected=stale)
        with self.assertRaises(ValueError):
            paper_executor.epoch_pending_projection(ctx, rows, finish="ACKNOWLEDGED", expected=ack)
        self.assertEqual(paper_executor.epoch_pending_projection(ctx, rows), ack)
        digest = paper_executor.epoch_pending_projection(ctx, rows, finish="VERIFIED", expected=ack)
        verified = receipt.read_bytes()
        self.assertEqual(json.loads(verified)["sha256"], digest)
        confirm = paper_executor.confirm_epoch_projection
        confirm(ctx, rows, digest, pair_unchanged=True)
        with self.assertRaises(paper_executor.EpochProjectionConflict):
            confirm(ctx, rows, "stale", pair_unchanged=False)
        for ambiguous in (0, 1, None):
            with self.assertRaises(ValueError):
                confirm(ctx, rows, digest, pair_unchanged=ambiguous)
        with self.assertRaisesRegex(ValueError, "LEDGER_CHANGED"):
            confirm(ctx, [], digest, pair_unchanged=False)
        seen = paths["paper_seen"]
        saved = seen.read_bytes()
        seen.write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "SEEN_MISMATCH"):
            confirm(ctx, rows, digest, pair_unchanged=False)
        seen.write_bytes(saved)
        self.assertEqual(receipt.read_bytes(), verified)
        with self.assertRaises(paper_executor.EpochProjectionConflict):
            paper_executor.epoch_pending_projection(ctx, rows, finish="CONFLICT", expected=ack)
        log.write_bytes(b"")
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(log.read_bytes(), b"")

    def test_epoch_receipt_without_prefix_cannot_certify_or_replace_history(self):
        import hashlib

        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        doc = json.loads(receipt.read_bytes())
        self.assertEqual(doc.pop("version"), "FALCON_PAPER_OPENING_V2")
        doc.pop("sha256")
        count = doc.pop("event_count")
        digest = doc.pop("event_sha256")
        self.assertEqual(count, 1)
        self.assertEqual(digest, hashlib.sha256(paper_executor._entry_bytes([pair[1]])).hexdigest())
        for extra in (
            dict(version="FALCON_PAPER_OPENING_V1"),
            dict(version="FALCON_PAPER_OPENING_V2"),
            dict(version="FALCON_PAPER_OPENING_V2", event_count=True, event_sha256=digest),
            dict(version="FALCON_PAPER_OPENING_V2", event_count=count, event_sha256=digest[:-1]),
        ):
            with self.subTest(fields=tuple(extra)):
                body = dict(doc, **extra)
                body["sha256"] = hashlib.sha256(paper_executor._entry_bytes(body)).hexdigest()
                receipt.write_bytes(paper_executor._entry_bytes(body))
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertEqual(health["falcon_paper_epoch_admission_status"],
                                 "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")
                self.assertEqual(len(paper_executor.get_falcon_paper_epoch_management_state()["positions"]), 1)
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_damaged_opening_never_makes_aggregate_snapshot_ready(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        log = paths["paper_log"]
        intact = log.read_bytes()
        invalid = json.loads(intact)
        invalid["result"]["position"]["requested_qty"] *= 2
        for label, content in (("missing-event", b""), ("truncated", intact[:-1]),
                               ("different-fill", paper_executor._entry_bytes(invalid) + b"\n")):
            log.write_bytes(content)
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            for http in (False, True):
                with self.subTest(case=label, http=http):
                    health = paper_executor.paper_integrated_health(for_http=http)
                    opened = paper_executor.get_paper_integrated_open_positions(for_http=http)
                    self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                    self.assertEqual((health["ok"], health["admission_ready"], opened["ok"]),
                                     (False, False, False))
                    self.assertIsNone(health["open_positions"])
                    self.assertIsNone(opened["positions"])
                    self.assertEqual(opened["status"], health["state_files_status"])
                    self.assertIn("ENTRY_LOG_INVALID", health["falcon_paper_epoch_admission_status"])
            self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_log_uses_strict_json_and_lf_for_both_readers(self):
        ctx, paths = self._ready_epoch()
        log = paths["paper_log"]
        row = dict(event="DENIED", bot="FALCON", mode="PAPER", paper_epoch_id=ctx.epoch_id)
        plain = paper_executor._entry_bytes(row)
        special = dict(row, detail="a\u2028b\u0085c")
        for label, raw, expected in (
            ("valid", plain + b"\n", [row]),
            ("unicode", paper_executor._entry_bytes(special) + b"\n", [special]),
            ("incomplete", plain, None),
            ("duplicate", b'{"mode":"LIVE",' + plain[1:] + b"\n", None),
            ("nested", b'{"info":{"a":0,"\\u0061":1},' + plain[1:] + b"\n", None),
            ("nonfinite", b'{"value":1e999,' + plain[1:] + b"\n", None),
        ):
            log.write_bytes(raw)
            for http in (False, True):
                with self.subTest(case=label, http=http):
                    result = paper_executor.read_paper_integrated_log(for_http=http)
                    self.assertIs(result["ok"], expected is not None)
                    self.assertEqual(result["items"], expected)
                    if expected is None:
                        self.assertIsNone(result["count"])
                        self.assertEqual(result["status"], "FALCON_PAPER_EPOCH_LOG_INVALID")
                    self.assertEqual(log.read_bytes(), raw)

    def test_epoch_aggregate_never_grants_admission_on_unconfirmed_runtime(self):
        self._initialize_state()
        ctx, _ = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        heartbeat = sys.modules["main"].LOADED_BOTS["FALCON"].HEALTH

        def blocked(case, reason):
            for http in (False, True):
                with self.subTest(case=case, http=http):
                    report = paper_executor.paper_integrated_health(for_http=http)
                    self.assertTrue(report["state_files_valid"])
                    self.assertFalse(report["falcon_paper_epoch_runtime_integration_ready"])
                    self.assertEqual(report["falcon_paper_epoch_runtime_integration_status"], reason)
                    self.assertFalse(report["falcon_paper_epoch_admission_ready"])
                    self.assertEqual(report["falcon_paper_epoch_admission_status"], reason)
                    opened = paper_executor.get_paper_integrated_open_positions(for_http=http)
                    self.assertTrue(opened["ok"])
                    self.assertEqual(opened["count"], 1)
                    self.assertEqual(opened["positions"][0]["trade_id"], pair[0]["paper_executor_trade_id"])
                    self.assertEqual((report["ok"], report["admission_ready"], report["admission_status"]),
                                     (False, False, reason))

        blocked("pending", "FALCON_PAPER_EPOCH_REDIS_PROJECTION_PENDING")
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        with mock.patch.dict(heartbeat, falcon_paper_epoch_manager_ready=False):
            blocked("cold", "FALCON_PAPER_EPOCH_MANAGER_NOT_READY")
        with mock.patch.dict(heartbeat, falcon_paper_epoch_manager_cycle_completed_monotonic=time.monotonic() - 120.0):
            blocked("stale", "FALCON_PAPER_EPOCH_MANAGER_STALE")
        with mock.patch.object(paper_executor.RUNTIME_DRAIN, "is_draining", return_value=True):
            blocked("drain", "ENTRY_BLOCKED_RUNTIME_DRAIN")
        with mock.patch.object(paper_executor, "PAPER_EXECUTION_ENABLED", False):
            blocked("disabled", "PAPER_EXECUTOR_DISABLED")
        for http in (False, True):
            report = paper_executor.paper_integrated_health(for_http=http)
            self.assertTrue(report["ok"] and report["admission_ready"])
            self.assertTrue(report["falcon_paper_epoch_runtime_integration_ready"])

    def test_epoch_health_rechecks_runtime_after_opening_proof(self):
        from runtime_drain_v1 import RuntimeDrainState

        self._initialize_state()
        ctx, _ = self._ready_epoch()
        heartbeat = sys.modules["main"].LOADED_BOTS["FALCON"].HEALTH
        check = paper_executor._opening_status
        for opened in (False, True):
            if opened:
                plan, pair = self._opening_proposal(ctx)
                result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
                self.assertTrue(result["ok"])
                _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)

            for http in (False, True):
                self.assertTrue(paper_executor.paper_integrated_health(for_http=http)["ok"])
                for reason in ("ENTRY_BLOCKED_RUNTIME_DRAIN", "FALCON_PAPER_EPOCH_MANAGER_STALE"):
                    with self.subTest(opened=opened, http=http, reason=reason), mock.patch.dict(heartbeat):
                        drain = RuntimeDrainState()

                        def finish(*args):
                            error = check(*args)
                            if reason == "ENTRY_BLOCKED_RUNTIME_DRAIN":
                                drain.begin_draining()
                            else:
                                heartbeat["falcon_paper_epoch_manager_cycle_completed_monotonic"] = time.monotonic() - 120
                            return error

                        with mock.patch.object(paper_executor, "RUNTIME_DRAIN", drain), mock.patch.object(
                            paper_executor, "_opening_status", side_effect=finish
                        ) as proof:
                            report = paper_executor.paper_integrated_health(for_http=http)
                        self.assertTrue(proof.called)
                        self.assertEqual(report["open_positions"], int(opened))
                        self.assertFalse(report["ok"])
                        self.assertFalse(report["admission_ready"])
                        self.assertEqual(report["admission_status"], reason)
                        self.assertFalse(report["falcon_paper_epoch_runtime_integration_ready"])
                        self.assertEqual(report["falcon_paper_epoch_runtime_integration_status"], reason)
                        if reason == "FALCON_PAPER_EPOCH_MANAGER_STALE":
                            self.assertFalse(report["falcon_paper_epoch_manager_ready"])
                        if opened or drain.is_draining():
                            self.assertFalse(report["falcon_paper_epoch_admission_ready"])

    def test_epoch_receipt_conflict_blocks_aggregate_and_epoch_health(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        receipt = paper_executor._read_receipt(ctx)
        for http in (False, True):
            with self.subTest(http=http):
                paper_executor._save_receipt(ctx, receipt)
                ok = paper_executor.paper_integrated_health(for_http=http)
                self.assertTrue(ok["ok"] and ok["admission_ready"])
                self.assertTrue(ok["falcon_paper_epoch_admission_ready"])
                altered = json.loads(json.dumps(receipt))
                altered["opening"]["result"]["real_execution_enabled"] = True
                paper_executor._save_receipt(ctx, altered)
                failed = paper_executor.paper_integrated_health(for_http=http)
                self.assertTrue(failed["falcon_reconciliation_required"])
                self.assertFalse(failed["falcon_paper_epoch_admission_ready"])
                self.assertEqual(failed["admission_status"], "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")
                self.assertEqual((failed["ok"], failed["admission_ready"]), (False, False))

    def test_epoch_log_prefix_is_bound_after_opening_including_valid_denials(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        rejected = paper_executor.execute_paper_from_engine(dict(plan, requested_qty=0))
        self.assertEqual(rejected["payload"]["status"], "PAPER_INVALID_PLAN")
        log = paths["paper_log"]
        prefix = log.read_bytes()
        self.assertTrue(prefix.endswith(b"\n"))
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        pending = paper_executor._read_receipt(ctx)
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        verified = paper_executor._read_receipt(ctx)
        rows = json.loads(paths["paper_positions"].read_bytes())
        opening = log.read_bytes()[len(prefix):]
        duplicate = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(duplicate["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        for receipt in (pending, verified):
            paper_executor._save_receipt(ctx, receipt)
            for case, raw in (("lost", opening), ("moved", opening + prefix),
                              ("rewritten", b" " + prefix + opening), ("copied", prefix * 2 + opening)):
                with self.subTest(status=receipt["status"], case=case):
                    log.write_bytes(raw)
                    before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                    self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                    for http in (False, True):
                        health = paper_executor.paper_integrated_health(for_http=http)
                        self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                        self.assertTrue(health["falcon_reconciliation_required"])
                    with self.assertRaises(ValueError):
                        paper_executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)
                    managed = paper_executor.get_falcon_paper_epoch_management_state()
                    self.assertTrue(managed["falcon_paper_epoch_management_only"])
                    self.assertEqual(managed["positions"], rows)
                    self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_log_prefix_must_follow_ledger_order_even_with_matching_digest(self):
        import hashlib

        ctx, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        history = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            plan, pair = self._opening_proposal(ctx, symbol=symbol)
            rows = json.loads(paths["paper_positions"].read_bytes())
            pending, version = paper_executor.epoch_projection_version(ctx, rows)
            self.assertIsNone(pending)
            sample = paper_executor.EpochAdmissionEvidence.capture(rows, history, pair[1], version)
            with mock.patch.object(bot, "_falcon_epoch_entry_evidence", return_value=sample):
                self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
            _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
            history.append(pair[1])
        log = paths["paper_log"]
        first, second = log.read_bytes().splitlines(keepends=True)
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        log.write_bytes(second + first)
        receipt = paper_executor._read_receipt(ctx)
        receipt["log_before"] = hashlib.sha256(b"").hexdigest()
        paper_executor._save_receipt(ctx, receipt)
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        health = paper_executor.paper_integrated_health()
        self.assertEqual(health["falcon_paper_epoch_admission_status"],
                         "FALCON_PAPER_EPOCH_OPENING_RECORD_CONFLICT")
        self.assertTrue(paper_executor.get_falcon_paper_epoch_management_state()[
            "falcon_paper_epoch_management_only"])
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_log_prefix_cannot_downgrade_when_projection_proof_is_lost(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        rows = json.loads(paths["paper_positions"].read_bytes())
        opening = json.loads(paths["paper_log"].read_bytes())
        http_state = paper_executor.get_falcon_paper_epoch_state(for_http=True)
        self.assertTrue(http_state.get("outcome_confirmed"), http_state.get("status"))
        digest = rows[0].pop("epoch_projection_sha256")
        self.assertEqual(opening["result"]["position"].pop("epoch_projection_sha256"), digest)
        paths["paper_positions"].write_bytes(paper_executor._entry_bytes(rows))
        paths["paper_log"].write_bytes(paper_executor._entry_bytes(opening) + b"\n")
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        receipt.rename(ctx.epoch_dir / "lost-receipt.offline")
        http_state = paper_executor.get_falcon_paper_epoch_state(for_http=True)
        self.assertTrue(http_state.get("ok"))
        self.assertEqual(http_state["open_positions"], rows)
        self.assertIs(http_state.get("outcome_confirmed"), False)
        self.assertIsNone(http_state.get("pending_outcome"))
        health = paper_executor.paper_integrated_health(for_http=True)
        self.assertIsNone(health["falcon_paper_epoch_pending_outcome"])
        self.assertEqual(health["falcon_paper_epoch_open_positions"], 1)
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        with self.assertRaises(ValueError):
            paper_executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)
        self.assertIsNotNone(paper_executor.epoch_snapshot_error(ctx, rows))
        self.assertTrue(paper_executor.get_falcon_paper_epoch_management_state()[
            "falcon_paper_epoch_management_only"])
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        for http in (False, True):
            state = paper_executor.paper_integrated_health(for_http=http)
            self.assertFalse(state["falcon_paper_epoch_admission_ready"])
            self.assertTrue(state["falcon_reconciliation_required"])
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_receipt_mismatch_blocks_reports_and_writes_without_losing_protection(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        rows = json.loads(paths["paper_positions"].read_bytes())
        self.assertEqual(paper_executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)[0], rows)
        self.assertIsNone(paper_executor.epoch_snapshot_error(ctx, rows))
        good = paper_executor._read_receipt(ctx)
        # A negative acknowledgement in Redis alone does not contradict the
        # local execution, but can never authorize another opening.
        paper_executor._save_receipt(ctx, dict(good, status="CONFLICT"))
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertIsNone(paper_executor.epoch_snapshot_error(ctx, rows))
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        for field in ("opening", "marker", "signal", "event", "projection"):
            with self.subTest(field=field):
                broken = json.loads(json.dumps(good))
                if field == "opening":
                    broken[field]["result"]["real_execution_enabled"] = True
                elif field == "marker":
                    broken[field]["symbol"] = "ETHUSDT"
                elif field == "projection":
                    broken[field] = "a" * 64
                else:
                    broken[field]["paper_executor_trade_id"] = "different"
                paper_executor._save_receipt(ctx, broken)
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                with self.assertRaises(ValueError):
                    paper_executor.falcon_paper_epoch_report_snapshot(ctx.epoch_id)
                self.assertIsNotNone(paper_executor.epoch_snapshot_error(ctx, rows))
                managed = paper_executor.get_falcon_paper_epoch_management_state()
                self.assertTrue(managed["falcon_paper_epoch_management_only"])
                self.assertEqual(managed["positions"], rows)
                self.assertFalse(managed["falcon_paper_epoch_admission_ready"])
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_refusal_log_cannot_hide_opening_or_execution(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        log = paths["paper_log"]
        original = log.read_bytes()
        duplicate = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(duplicate["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
        denied = json.loads(log.read_bytes()[len(original):])
        rows = json.loads(paths["paper_positions"].read_bytes())
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        for field, altered in (("idempotency_key", "another"), ("trade_id", "other"),
                               ("previous_seen_at", "wrong")):
            with self.subTest(field=field):
                changed = dict(denied, payload={**denied["payload"], field: altered})
                raw = original + paper_executor._entry_bytes(changed) + b"\n"
                log.write_bytes(raw)
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
                self.assertEqual(log.read_bytes(), raw)
        for case, event in (
            ("renamed", dict(json.loads(original), event="PAPER_INVALID_PLAN")),
            ("foreign", dict(denied, event="PAPER_TRADE_CLOSED")),
            ("accepted", dict(denied, payload=dict(denied["payload"], ok=True))),
            ("called", dict(denied, payload=dict(denied["payload"], exchange_executor_called=True))),
            ("contradiction", dict(denied, payload=dict(denied["payload"], status="PAPER_OPENED"))),
            ("position", dict(denied, payload=dict(denied["payload"], position=rows[0]))),
        ):
            with self.subTest(case=case):
                log.write_bytes(original + paper_executor._entry_bytes(event) + b"\n")
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                for http in (False, True):
                    health = paper_executor.paper_integrated_health(for_http=http)
                    self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                    self.assertTrue(health["falcon_reconciliation_required"])
                    self.assertIsNone(paper_executor.read_paper_integrated_log(for_http=http)["items"])
                managed = paper_executor.get_falcon_paper_epoch_management_state()
                self.assertTrue(managed["falcon_paper_epoch_management_only"])
                self.assertEqual(managed["positions"], rows)
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_proof_shape_required_for_health_and_recovery(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        rows = json.loads(paths["paper_positions"].read_bytes())
        good = paper_executor._read_receipt(ctx)
        for status in ("PENDING", "VERIFIED"):
            for field, bad in (("before", None), ("log_before", None), ("before", True),
                               ("log_before", "z" * 64), ("real_execution_enabled", True)):
                with self.subTest(status=status, field=field, bad=bad):
                    doc = dict(good, status=status)
                    if bad is None:
                        del doc[field]
                    else:
                        doc[field] = bad
                    paper_executor._save_receipt(ctx, doc)
                    before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                    self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                    with self.assertRaises(ValueError):
                        paper_executor.epoch_projection_version(ctx, rows)
                    for http in (False, True):
                        health = paper_executor.paper_integrated_health(for_http=http)
                        self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                        self.assertTrue(health["falcon_reconciliation_required"])
                    managed = paper_executor.get_falcon_paper_epoch_management_state()
                    self.assertEqual(managed["positions"], rows)
                    self.assertFalse(managed["falcon_paper_epoch_admission_ready"])
                    self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_latch_ambiguous_clear_preserves_only_bound_protection(self):
        self._initialize_state()
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        rows = json.loads(paths["paper_positions"].read_bytes())
        latch = dict(self._epoch_latch_payload(ctx), reason="FALCON_EPOCH_SIGNAL_HISTORY_WRITE_FAILED")
        paths["reconciliation_latch"].write_text(json.dumps(latch), encoding="utf-8")
        managed = paper_executor.get_falcon_paper_epoch_management_state()
        self.assertTrue(managed["ok"] and managed["falcon_paper_epoch_management_only"])
        self.assertFalse(managed["falcon_paper_epoch_admission_ready"])
        self.assertEqual(managed["positions"], rows)
        self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
        latch["source_commit"] = "0" * 40
        paths["reconciliation_latch"].write_text(json.dumps(latch), encoding="utf-8")
        self.assertFalse(paper_executor.get_falcon_paper_epoch_management_state()["ok"])

    def test_epoch_latch_clear_cannot_contain_failure_fields(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        for field in ("reason", "created_at", "signal_identity_receipt"):
            with self.subTest(field=field):
                latch = self._epoch_latch_payload(ctx)
                latch[field] = "unconfirmed"
                paths["reconciliation_latch"].write_text(json.dumps(latch), encoding="utf-8")
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
                result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
                self.assertFalse(result["ok"])
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_opening_evidence_cannot_contradict_the_fill(self):
        ctx, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        rows = json.loads(paths["paper_positions"].read_bytes())
        log = paths["paper_log"]
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        intact = {p: p.read_bytes() for p in (receipt, log)}
        for source in (receipt, log):
            for defect in ("quantity", "time", "outcome", "mode", "trade", "stop"):
                with self.subTest(source=source.name, defect=defect):
                    for p, original in intact.items():
                        p.write_bytes(original)
                    doc = json.loads(intact[source])
                    event = doc["opening"] if source == receipt else doc
                    result = event["result"]
                    opened = result["position"]
                    if defect == "quantity":
                        opened["requested_qty"] *= 2
                    elif defect == "time":
                        event["epoch"] += 1
                    elif defect == "outcome":
                        opened["outcome_evaluated"] = True
                    elif defect == "mode":
                        result["real_execution_enabled"] = True
                    elif defect == "trade":
                        result["trade_id"] = "other"
                    else:
                        opened["simulated_disaster_stop"]["quantity"] *= 2
                    if source == receipt:
                        del doc["sha256"]
                        paper_executor._save_receipt(ctx, doc)
                    else:
                        log.write_bytes(paper_executor._entry_bytes(doc) + b"\n")
                    before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                    health = paper_executor.paper_integrated_health()
                    self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                    self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                    self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                    if source == receipt:
                        self.assertTrue(health["falcon_reconciliation_required"])
                        self.assertEqual(paper_executor.get_falcon_paper_epoch_management_state()["positions"], rows)
                        with self.assertRaises(ValueError):
                            paper_executor.epoch_projection_version(ctx, rows)
                    elif defect in ("time", "outcome", "mode"):
                        self.assertTrue(health["falcon_reconciliation_required"])
                        managed = paper_executor.get_falcon_paper_epoch_management_state()
                        self.assertTrue(managed["ok"] and managed["falcon_paper_epoch_management_only"])
                        self.assertEqual(managed["positions"], rows)
                    else:
                        self.assertFalse(paper_executor.get_falcon_paper_epoch_management_state()["ok"])
                    self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_rejects_changed_admission_fields_in_opening_history(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        position, = json.loads(paths["paper_positions"].read_bytes())
        for field, value in (("ny_date", "2026-12-07"), ("setup", "FALCON30"),
                             ("opened_epoch", 1), ("risk_pct", True)):
            with self.subTest(field=field):
                paths["paper_positions"].write_text(
                    json.dumps([{**position, field: value}]), encoding="utf-8"
                )
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                self.assertFalse(health["falcon_paper_epoch_entry_log_ready"])
                self.assertFalse(paper_executor.get_falcon_paper_epoch_state()["ok"])

    def test_epoch_direct_executor_respects_symbol_limits_after_idempotency_check(self):
        context, paths = self._ready_epoch()
        long, pair = self._opening_proposal(context)
        short = self._epoch_plan(context, short=True)
        self.assertNotEqual(short["idempotency_key"], long["idempotency_key"])
        self.assertTrue(paper_executor.execute_paper_from_engine(long, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        self.assertEqual(paper_executor.execute_paper_from_engine(long)["payload"]["status"],
                         "PAPER_DUPLICATE_BLOCKED")
        before = {name: path.read_bytes() for name, path in paths.items()}
        denial = paper_executor.execute_paper_from_engine(short)
        self.assertFalse(denial["ok"])
        self.assertEqual(denial["payload"]["status"], "FALCON_POSITION_ALREADY_OPEN")
        self.assertEqual(before, {name: path.read_bytes() for name, path in paths.items()})

    def test_epoch_direct_plan_must_be_current_on_both_sides_of_lock_wait(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        pristine = {k: path.read_bytes() for k, path in paths.items()}
        first_ns = self.entry_clock.time_ns.return_value
        lock = paper_executor._PAPER_EXECUTION_LOCK
        waiting = threading.Event()

        class ObservedLock:
            def __enter__(self):
                waiting.set()
                lock.acquire()

            def __exit__(self, *_):
                lock.release()

        with (
            mock.patch.object(paper_executor, "_PAPER_EXECUTION_LOCK", ObservedLock()),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            for boundary in (first_ns + 900_000_000_000, first_ns):
                waiting.clear()
                with lock:
                    self.entry_clock.time_ns.return_value = boundary - 1
                    job = pool.submit(paper_executor.execute_paper_from_engine, {"plan": plan})
                    self.assertTrue(waiting.wait(5))
                    self.assertFalse(job.done())
                    self.entry_clock.time_ns.return_value = boundary
                denied = job.result(timeout=5)
                self.assertEqual(denied["payload"]["status"], "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT", boundary)
                self.assertFalse(denied["ok"] or denied["payload"]["exchange_executor_called"])
                self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})

        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        self.entry_clock.time_ns.return_value += 900_000_000_000
        self.assertEqual(paper_executor.execute_paper_from_engine(plan)["payload"]["status"],
                         "PAPER_DUPLICATE_BLOCKED")
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])

    def test_epoch_manager_timeframe_required_for_runtime_and_engine_envelope(self):
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        plan, pair = self._opening_proposal(context)
        envelope = {"payload": {"plan": plan}}
        pristine = {k: path.read_bytes() for k, path in paths.items()}
        for invalid in (None, True, "", "0m", "15M", "1" * 5000 + "m"):
            with self.subTest(period=str(invalid)[:10]), mock.patch.object(bot, "TIMEFRAME", invalid):
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                expected = "FALCON_PAPER_EPOCH_MANAGER_TIMEFRAME_INVALID"
                self.assertEqual(health["falcon_paper_epoch_runtime_integration_status"], expected)
                attempt = paper_executor.execute_paper_from_engine(envelope)
                self.assertFalse(attempt["ok"] or attempt["payload"]["exchange_executor_called"])
                self.assertEqual(attempt["payload"]["status"], expected)
                self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})
        with mock.patch.object(bot, "TIMEFRAME", "1h"):
            mismatch = paper_executor.execute_paper_from_engine(envelope)
            self.assertFalse(mismatch["ok"] or mismatch["payload"]["exchange_executor_called"])
            self.assertEqual(mismatch["payload"]["status"], "FALCON_PAPER_ENTRY_CANDLE_NOT_CURRENT")
            self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})
        self.entry_clock.time_ns.return_value += 900_000_000_000 - 1
        self.assertTrue(paper_executor.execute_paper_from_engine(envelope, _epoch_projection=pair)["ok"])

    def test_epoch_fill_rejects_quote_sampled_during_preflight(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        before = 1_790_000_000.0
        filled = before + 5.0
        guard = paper_executor._paper_persistence_guard
        with mock.patch.object(paper_executor, "time", wraps=time) as clock:
            clock.time.return_value = before

            def storage_check():
                if guard.call_count == 2:
                    clock.time.return_value = filled
                return guard.return_value

            with mock.patch.object(guard, "side_effect", storage_check):
                opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertTrue(opened["ok"], opened)
        # Two preflight checks, two around the receipt, then position, marker and journal.
        self.assertEqual(guard.call_count, 7)
        position, = json.loads(paths["paper_positions"].read_bytes())
        initial = {k: path.read_bytes() for k, path in paths.items()}
        with (
            mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context", return_value=(context, None)),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
            mock.patch.object(paper_lifecycle.time, "time_ns", return_value=int(filled + 1) * 10**9),
        ):
            result = paper_lifecycle.update_paper_position_price(
                trade_id=position["trade_id"], price=94., _ticker_ms=int(filled * 1000) - 1,
                _falcon_manager_cycle=True, _be_trigger_r=1.5,
            )
        self.assertEqual(result["status"], "FALCON_PAPER_EPOCH_TICKER_SEQUENCE_INVALID")
        self.assertFalse(result["ok"])
        self.assertEqual(initial, {k: path.read_bytes() for k, path in paths.items()})
        self.assertEqual(position["opened_epoch"], filled)
        timestamp = paper_executor.datetime.fromtimestamp(filled).strftime("%d/%m/%Y %H:%M:%S")
        self.assertEqual(position["opened_at"], timestamp)
        self.assertEqual(position["simulated_fill"]["filled_at"], timestamp)
        self.assertEqual(position["simulated_disaster_stop"]["armed_at"], timestamp)
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_entry_log_ready"])

    def test_epoch_receipt_fsync_preserves_prior_verified_opening(self):
        import hashlib

        ctx, paths = self._ready_epoch()
        first, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(first, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        rows = json.loads(paths["paper_positions"].read_bytes())
        plan, proposal = self._opening_proposal(ctx, symbol="ETHUSDT")
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        prior = json.loads(receipt.read_bytes())
        self.assertEqual(prior["status"], "VERIFIED")
        sample = paper_executor.EpochAdmissionEvidence.capture(rows, [pair[1]], proposal[1], prior["sha256"])
        save = paper_executor.write_paper_bytes_atomically

        for case in ("lower-limit", "replaced"):
            before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
            observed = []

            def publish(path, content, *, after_temp_fsync):
                def interfere():
                    observed.append(receipt.read_bytes())
                    if case == "lower-limit":
                        bot.MAX_OPEN_POSITIONS = 1
                    else:
                        successor = json.loads(before[receipt])
                        successor.pop("sha256")
                        successor["status"] = "CONFLICT"
                        encoded = paper_executor._entry_bytes(successor)
                        successor["sha256"] = hashlib.sha256(encoded).hexdigest()
                        before[receipt] = paper_executor._entry_bytes(successor)
                        save(receipt, before[receipt])
                    after_temp_fsync()

                save(path, content, after_temp_fsync=interfere)

            with self.subTest(case=case), mock.patch.object(bot, "MAX_OPEN_POSITIONS", 10), mock.patch.object(
                bot, "_falcon_epoch_entry_evidence", return_value=sample
            ), mock.patch.object(paper_executor, "write_paper_bytes_atomically", publish):
                original = receipt.read_bytes()
                denied = paper_executor.execute_paper_from_engine(plan, _epoch_projection=proposal)
                self.assertEqual(observed, [original])
                self.assertEqual(denied["payload"]["status"], "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED")
                self.assertFalse(denied["ok"] or denied["payload"]["exchange_executor_called"])
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_new_opening_respects_each_durable_prefix(self):
        import stat

        ctx, paths = self._ready_epoch()
        first, pair = self._opening_proposal(ctx)
        self.assertTrue(paper_executor.execute_paper_from_engine(first, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
        plan, proposal = self._opening_proposal(ctx, symbol="ETHUSDT")
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        positions, seen, log = (paths[k] for k in ("paper_positions", "paper_seen", "paper_log"))
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        latch = paths["reconciliation_latch"]
        files = tuple(ctx.epoch_dir.iterdir())

        def snapshot():
            return {p: p.read_bytes() for p in files}

        base = snapshot()
        sample = paper_executor.EpochAdmissionEvidence.capture(
            json.loads(base[positions]), [pair[1]], proposal[1], json.loads(base[receipt])["sha256"],
        )
        sync = paper_state_storage.os.fsync
        for stage in (receipt, positions, seen, log):
            targets = (receipt, positions, seen, log, latch, paths["lifecycle_log"], paths["outcome_stats"])
            if stage in (receipt, positions):
                targets += (None,)
            for target in targets:
                frozen = {}

                def displace(fd):
                    sync(fd)
                    if (frozen or not stat.S_ISREG(paper_state_storage.os.fstat(fd).st_mode)
                            or not any(ctx.epoch_dir.glob("." + stage.name + ".*.tmp"))):
                        return
                    if target is None:
                        bot.MAX_OPEN_POSITIONS = 1
                    elif target == latch:
                        target.write_text(json.dumps(dict(json.loads(base[latch]), reconciliation_required=True)),
                                          encoding="utf-8")
                    elif target == receipt:
                        target.write_bytes(self._advanced_opening_receipt(ctx))
                    else:
                        target.write_bytes(b"{}" if target != positions else b"[]")
                    frozen.update(snapshot())

                with self.subTest(stage=stage.name, target=target), mock.patch.object(
                    bot, "_falcon_epoch_entry_evidence", return_value=sample
                ), mock.patch.object(bot, "MAX_OPEN_POSITIONS", 10), mock.patch.object(
                    paper_state_storage.os, "fsync", displace
                ):
                    result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=proposal)
                    self.assertTrue(frozen)
                    self.assertEqual([p.name for p, body in snapshot().items() if body != frozen[p]], [])
                    self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
                for path, content in base.items():
                    if path.read_bytes() != content:
                        path.write_bytes(content)
        self.assertTrue(paper_executor.recover_falcon_epoch_opening(ctx))
        self.assertEqual(snapshot(), base)

    def test_epoch_receipt_fsync_cannot_spend_withdrawn_central_limit(self):
        self._assert_receipt_barrier("limit", published=False)

    def test_epoch_receipt_publish_cannot_spend_withdrawn_central_limit(self):
        self._assert_receipt_barrier("limit", published=True)

    def test_epoch_receipt_fsync_cannot_publish_a_stale_candle(self):
        self._assert_receipt_barrier("stale", published=False)

    def test_epoch_receipt_fsync_rechecks_manager_heartbeat(self):
        self._assert_receipt_barrier("manager", published=False)

    def test_epoch_receipt_fsync_rechecks_manager_timeframe(self):
        self._assert_receipt_barrier("timeframe", published=False)

    def test_epoch_receipt_fsync_rechecks_in_memory_reconciliation(self):
        self._assert_receipt_barrier("memory", published=False)

    def test_epoch_receipt_fsync_rechecks_current_epoch_latch(self):
        self._assert_receipt_barrier("latch", published=False)

    def test_epoch_receipt_publish_rechecks_current_epoch_latch(self):
        self._assert_receipt_barrier("latch", published=True)

    def test_epoch_receipt_changed_after_publication_prevents_fill(self):
        self._assert_receipt_barrier("replaced", published=True)

    def _assert_receipt_barrier(self, case, *, published):
        ctx, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        latch = paths["reconciliation_latch"]
        plan, pair = self._opening_proposal(ctx)
        receipt = ctx.epoch_dir / "paper_opening_receipt.json"
        before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
        save = paper_executor.write_paper_bytes_atomically
        observations = []

        def publish(path, content, **kwargs):
            self.assertEqual(path, receipt)
            check = kwargs.get("after_temp_fsync")

            def withdraw():
                observations.append(receipt.exists())
                if case == "limit":
                    paper_executor.os.environ["CENTRAL_PAPER_MAX_OPEN_POSITIONS"] = "0"
                elif case == "replaced":
                    # A valid, resealed successor is still not this admission.
                    import hashlib
                    other = json.loads(receipt.read_bytes())
                    other.pop("sha256")
                    other["before"] = "a" * 64
                    other["sha256"] = hashlib.sha256(paper_executor._entry_bytes(other)).hexdigest()
                    save(receipt, paper_executor._entry_bytes(other))
                elif case == "memory":
                    bot.HEALTH["falcon_paper_persistence_reconciliation_required"] = True
                elif case == "latch":
                    changed = dict(json.loads(latch.read_bytes()), reconciliation_required=True)
                    latch.write_text(json.dumps(changed), encoding="utf-8")
                    before[latch] = latch.read_bytes()
                elif case == "timeframe":
                    bot.TIMEFRAME = "1h"
                elif case == "manager":
                    bot.HEALTH["falcon_paper_epoch_manager_cycle_completed_monotonic"] -= 61
                else:
                    self.entry_clock.time_ns.return_value += 900_000_000_000

            def synced():
                if not published:
                    withdraw()
                if check is not None:
                    check()

            save(path, content, **dict(kwargs, after_temp_fsync=synced))
            if published:
                withdraw()

        with mock.patch.object(paper_executor, "write_paper_bytes_atomically", publish), mock.patch.dict(
            paper_executor.os.environ, CENTRAL_PAPER_MAX_OPEN_POSITIONS="10"
        ):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertEqual(observations, [published])
        self.assertFalse(result["ok"], result["payload"]["status"])
        self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_OPENING_NOT_PREPARED")
        self.assertFalse(result["payload"]["exchange_executor_called"])
        self.assertIs(result["payload"].get("reconciliation_required", False), published)
        self.assertEqual(receipt.exists(), published)
        self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir() if p != receipt})
        if published:
            raw = receipt.read_bytes()
            self.assertEqual(json.loads(raw)["status"], "PENDING")
            if case == "replaced":
                self.assertEqual(json.loads(raw)["before"], "a" * 64)
            self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
            self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
            self.assertEqual(raw, receipt.read_bytes())
        elif case == "limit":
            self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])

    def test_epoch_manager_expires_during_last_disk_check(self):
        self._verify_late_refusal("stale", "FALCON_PAPER_EPOCH_MANAGER_STALE")

    def test_epoch_manager_disabled_during_last_disk_check(self):
        self._verify_late_refusal("limit", "FALCON_MAX_OPEN_POSITIONS_REACHED")

    def test_epoch_scanner_disabled_during_last_disk_check(self):
        self._verify_late_refusal("scanner", "FALCON_PAPER_EPOCH_SCANNER_DISABLED")

    def test_epoch_watchlist_revoked_during_last_disk_check(self):
        self._verify_late_refusal("watchlist", "FALCON_PAPER_EPOCH_SYMBOL_NOT_WATCHED")

    def test_epoch_watchlist_required_for_health_and_direct_opening(self):
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        plan, pair = self._opening_proposal(context)
        pristine = {k: path.read_bytes() for k, path in paths.items()}
        invalid = "FALCON_PAPER_EPOCH_WATCHLIST_INVALID"
        for reader in (None, lambda: (), lambda: "BTCUSDT", lambda: (None,),
                       mock.Mock(side_effect=OSError("synthetic"))):
            with self.subTest(reader=reader), mock.patch.object(bot, "_falcon_epoch_watchlist", reader):
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertEqual(health["falcon_paper_epoch_runtime_integration_status"], invalid)
                result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
                self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
                self.assertEqual(result["payload"]["status"], invalid)
                self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})
        with mock.patch.object(bot, "_falcon_epoch_watchlist", lambda: ("ETHUSDT",)):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
            self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
            self.assertEqual(result["payload"]["status"], "FALCON_PAPER_EPOCH_SYMBOL_NOT_WATCHED")
            self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])

    def test_epoch_central_disabled_during_last_disk_check(self):
        self._verify_late_refusal("central", "PAPER_MAX_OPEN_POSITIONS_REACHED")

    def test_epoch_shutdown_during_last_disk_check(self):
        self._verify_late_refusal("drain", "ENTRY_BLOCKED_RUNTIME_DRAIN")

    def _verify_late_refusal(self, case, expected):
        from runtime_drain_v1 import RuntimeDrainState

        context, paths = self._ready_epoch()
        plan = self._epoch_plan(context)
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        pristine = {k: path.read_bytes() for k, path in paths.items()}
        drain = RuntimeDrainState()
        checks = []

        def storage_check():
            checks.append(True)
            if len(checks) == 2:
                if case == "stale":
                    bot.HEALTH["falcon_paper_epoch_manager_cycle_completed_monotonic"] -= 61
                elif case == "limit":
                    bot.MAX_OPEN_POSITIONS = 0
                elif case == "scanner":
                    bot.ENABLE_FALCON = False
                elif case == "watchlist":
                    bot._falcon_epoch_watchlist = lambda: ("ETHUSDT",)
                elif case == "central":
                    paper_executor.os.environ["CENTRAL_PAPER_MAX_OPEN_POSITIONS"] = "0"
                else:
                    drain.begin_draining()
            return {"allowed": True}

        with (
            mock.patch.object(paper_executor, "RUNTIME_DRAIN", drain),
            mock.patch.object(paper_executor, "_paper_persistence_guard", side_effect=storage_check),
            mock.patch.dict(paper_executor.os.environ, CENTRAL_PAPER_MAX_OPEN_POSITIONS="10"),
        ):
            result = paper_executor.execute_paper_from_engine(plan)
        self.assertEqual(len(checks), 2)
        self.assertEqual(result["payload"]["status"], expected)
        self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
        self.assertTrue(drain.wait_for_shutdown_work(0))
        self.assertEqual(pristine, {k: path.read_bytes() for k, path in paths.items()})

    def test_epoch_disabled_or_unknown_scanner_denies_even_a_valid_direct_proposal(self):
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        plan, pair = self._opening_proposal(context)
        pristine = {key: path.read_bytes() for key, path in paths.items()}
        reason = "FALCON_PAPER_EPOCH_SCANNER_DISABLED"
        for value in (False, None, 1, "true", "missing"):
            with self.subTest(value=value), mock.patch.object(bot, "ENABLE_FALCON", value):
                if value == "missing":
                    del bot.ENABLE_FALCON
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertEqual(health["falcon_paper_epoch_runtime_integration_status"], reason)
                result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
                self.assertFalse(result["ok"] or result["payload"]["exchange_executor_called"])
                self.assertEqual(result["payload"]["status"], reason)
                self.assertEqual(pristine, {key: path.read_bytes() for key, path in paths.items()})
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])

    def test_epoch_linked_ledger_blocks_cached_context_health_and_entry(self):
        self._initialize_state()
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        alias = self.root / "other-positions.json"
        alias.hardlink_to(paths["paper_positions"])
        pristine = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        health = paper_executor.paper_integrated_health()
        denied = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertFalse(health["falcon_paper_epoch_admission_ready"])
        self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertIsNone(health["falcon_paper_epoch_open_positions"])
        self.assertFalse(denied["ok"] or denied["payload"]["exchange_executor_called"])
        self.assertTrue(alias.samefile(paths["paper_positions"]))
        self.assertEqual(pristine, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_epoch_rechecks_file_links_after_temp_sync(self):
        import stat

        _, paths = self._ready_epoch()
        for writer in ("bytes", "json"):
            for descriptor_root in (False, True):
                if descriptor_root and paper_state_storage.os.name == "nt":
                    continue
                name = writer + str(descriptor_root)
                path = paths["paper_seen"].with_name(name + ".json")
                path.write_bytes(b"{}")
                alias = self.root / path.name
                real_sync = paper_state_storage.os.fsync

                def link_after_sync(fd):
                    real_sync(fd)
                    if stat.S_ISREG(paper_state_storage.os.fstat(fd).st_mode) and not alias.exists():
                        alias.hardlink_to(path)

                with self.subTest(name=name), mock.patch.object(paper_state_storage.os, "fsync", link_after_sync):
                    options = {"data_root": self.root, "require_mount": False} if descriptor_root else {}
                    if writer == "bytes":
                        with self.assertRaisesRegex(OSError, "FALCON_PAPER_EPOCH_.*LINK"):
                            paper_state_storage.write_paper_bytes_atomically(path, b"[]", **options)
                    else:
                        publish = (paper_state_storage._write_json_atomically_under_data
                                   if descriptor_root else paper_state_storage.write_json_atomically)
                        self.assertFalse(publish(path, [], **options))
                    self.assertTrue(path.samefile(alias))
                    self.assertEqual(alias.read_bytes(), b"{}")

    def test_epoch_paused_health_blocks_empty_and_retains_manager_failure(self):
        self._initialize_state()
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        reason = "FALCON_MAX_OPEN_POSITIONS_REACHED"
        failure = "FALCON_PAPER_EPOCH_MANAGER_CYCLE_INCOMPLETE:PAPER_PRICE_UNAVAILABLE"
        for opened in (False, True):
            if opened:
                plan, pair = self._opening_proposal(context)
                self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
                _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
            pristine = {name: path.read_bytes() for name, path in paths.items()}
            for http in (False, True):
                with self.subTest(opened=opened, http=http), mock.patch.object(
                    bot, "MAX_OPEN_POSITIONS", 0
                ), mock.patch.dict(paper_executor.os.environ, CENTRAL_PAPER_MAX_OPEN_POSITIONS="10"):
                    with mock.patch.dict(bot.HEALTH, falcon_paper_epoch_manager_ready=not opened,
                                         falcon_paper_epoch_manager_status=failure if opened else "MANAGEMENT_CYCLE_COMPLETE"):
                        health = paper_executor.paper_integrated_health(for_http=http)
                    self.assertFalse(health["admission_ready"])
                    self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                    self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                    self.assertEqual(health["falcon_paper_epoch_admission_status"], reason)
                    self.assertEqual(health["falcon_paper_epoch_manager_status"], failure if opened else reason)
                    self.assertEqual(health["falcon_paper_epoch_max_open_positions"], 0)
                    self.assertEqual(health["max_open_positions"], 10)
                    self.assertEqual(health["falcon_paper_epoch_open_positions"], int(opened))
                    self.assertEqual(pristine, {name: path.read_bytes() for name, path in paths.items()})
                self.assertTrue(paper_executor.paper_integrated_health(for_http=http)["falcon_paper_epoch_admission_ready"])

    def test_epoch_direct_entry_cannot_override_manager_kill_switch(self):
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        plan = self._epoch_plan(context)
        pristine = {name: path.read_bytes() for name, path in paths.items()}
        with mock.patch.dict(paper_executor.os.environ, CENTRAL_PAPER_MAX_OPEN_POSITIONS="10"):
            for limit in (0, -1, False, True, None, "1", 1.5):
                with self.subTest(limit=limit), mock.patch.object(bot, "MAX_OPEN_POSITIONS", limit):
                    health = paper_executor.paper_integrated_health()
                    self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                    attempt = paper_executor.execute_paper_from_engine(plan)
                    self.assertFalse(attempt["ok"])
                    status = ("FALCON_MAX_OPEN_POSITIONS_REACHED" if type(limit) is int and limit == 0
                              else "FALCON_PAPER_EPOCH_MANAGER_LIMIT_INVALID")
                    self.assertEqual(attempt["payload"]["status"], status)
                    self.assertEqual(health["falcon_paper_epoch_manager_status"], status)
                    self.assertEqual(pristine, {name: path.read_bytes() for name, path in paths.items()})

    def test_epoch_parallel_symbols_obey_tighter_manager_cap(self):
        self._assert_epoch_parallel_cap(central=10, falcon=1)

    def test_epoch_parallel_symbols_obey_tighter_central_cap(self):
        self._assert_epoch_parallel_cap(central=1, falcon=10)

    def _assert_epoch_parallel_cap(self, *, central, falcon):
        context, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        plans = [self._opening_proposal(context, symbol=s) for s in ("BTCUSDT", "ETHUSDT")]
        barrier = threading.Barrier(2)

        def admit(proposal):
            plan, pair = proposal
            barrier.wait(timeout=5)
            return paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["payload"]["status"]

        with mock.patch.dict(
            paper_executor.os.environ, CENTRAL_PAPER_MAX_OPEN_POSITIONS=str(central)
        ), mock.patch.object(bot, "MAX_OPEN_POSITIONS", falcon), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(admit, plans)),
                                  ["PAPER_OPENED", "PAPER_MAX_OPEN_POSITIONS_REACHED"])
            health = paper_executor.paper_integrated_health()
            self.assertEqual(health["max_open_positions"], central)
            self.assertEqual(health["falcon_paper_epoch_max_open_positions"], 1)
            self.assertEqual(health["falcon_paper_epoch_open_positions"], 1)
            self.assertTrue(health["falcon_paper_epoch_entry_log_ready"])
            position, = json.loads(paths["paper_positions"].read_bytes())
            marker, = json.loads(paths["paper_seen"].read_bytes()).values()
            self.assertEqual(marker["trade_id"], position["trade_id"])

    def test_epoch_concurrent_distinct_signals_share_the_symbol_limit(self):
        context, paths = self._ready_epoch()
        plans = [self._opening_proposal(context, short=short) for short in (False, True)]
        barrier = threading.Barrier(2)

        def admit(proposal):
            plan, pair = proposal
            barrier.wait(timeout=5)
            return paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["payload"]["status"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(admit, plans)),
                                  ["PAPER_OPENED", "FALCON_POSITION_ALREADY_OPEN"])
        position, = json.loads(paths["paper_positions"].read_bytes())
        marker, = json.loads(paths["paper_seen"].read_bytes()).values()
        self.assertEqual(marker["trade_id"], position["trade_id"])
        self.assertEqual(len(paths["paper_log"].read_bytes().splitlines()), 1)

    def test_epoch_conflicting_seen_blocks_admission_without_rewriting_evidence(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        seen = json.loads(paths["paper_seen"].read_bytes())
        (key, marker), = seen.items()
        other = self._epoch_plan(context, symbol="ETHUSDT")
        variants = {
            "orphan": {**seen, "orphan": dict(marker, trade_id="unrelated")},
            "wrong-key": {"wrong-key": marker},
            "no-trade": {key: {k: v for k, v in marker.items() if k != "trade_id"}},
            "no-setup": {key: {k: v for k, v in marker.items() if k != "setup"}},
        }
        for field in ("trade_id", "symbol", "side", "setup", "idempotency_key"):
            variants[field] = {key: {**marker, field: "unrelated"}}
        reason = "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"
        for case, data in variants.items():
            with self.subTest(case=case):
                paths["paper_seen"].write_text(json.dumps(data), encoding="utf-8")
                before = {name: path.read_bytes() for name, path in paths.items()}
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                self.assertTrue(health["falcon_reconciliation_required"])
                self.assertEqual(health["falcon_paper_epoch_admission_status"], reason)
                self.assertFalse(paper_executor.get_falcon_paper_epoch_state()["ok"])
                managed = paper_executor.get_falcon_paper_epoch_management_state()
                self.assertTrue(managed["ok"] and managed["falcon_paper_epoch_management_only"])
                self.assertFalse(managed["falcon_paper_epoch_admission_ready"])
                self.assertEqual(managed["positions"][0]["trade_id"], marker["trade_id"])
                for candidate in (plan, other):
                    attempt = paper_executor.execute_paper_from_engine(candidate)
                    self.assertFalse(attempt["ok"])
                    self.assertEqual(attempt["payload"]["status"], reason)
                self.assertEqual(before, {name: path.read_bytes() for name, path in paths.items()})
        paths["paper_log"].write_bytes(b"")
        self.assertFalse(paper_executor.get_falcon_paper_epoch_management_state()["ok"])

    def test_epoch_previous_markers_cannot_disappear_behind_latest_receipt(self):
        ctx, paths = self._ready_epoch()
        bot = sys.modules["main"].LOADED_BOTS["FALCON"]
        history = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            plan, pair = self._opening_proposal(ctx, symbol=symbol)
            rows = json.loads(paths["paper_positions"].read_bytes())
            pending, version = paper_executor.epoch_projection_version(ctx, rows)
            self.assertIsNone(pending)
            sample = paper_executor.EpochAdmissionEvidence.capture(rows, history, pair[1], version)
            with mock.patch.object(bot, "_falcon_epoch_entry_evidence", return_value=sample):
                self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
            _EPOCH_FIXTURE["confirm_synthetic_projection"](ctx, pair)
            history.append(pair[1])
        rows = json.loads(paths["paper_positions"].read_bytes())
        key = rows[0]["idempotency_key"]
        seen = json.loads(paths["paper_seen"].read_bytes())
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        conflict = "FALCON_PAPER_EPOCH_SEEN_IDENTITY_CONFLICT"
        for defect, variant in (
            ("missing", {k: m for k, m in seen.items() if k != key}),
            ("time", {**seen, key: dict(seen[key], seen_at="different")}),
            ("fallback", {**seen, key: dict(seen[key], recovered_from_position_ledger=True)}),
        ):
            with self.subTest(defect=defect):
                paths["paper_seen"].write_bytes(paper_executor._entry_bytes(variant))
                before = {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()}
                state = paper_executor.paper_integrated_health()
                self.assertEqual(state["falcon_paper_epoch_admission_status"], conflict)
                self.assertFalse(state["falcon_paper_epoch_runtime_integration_ready"])
                self.assertFalse(paper_executor.recover_falcon_epoch_opening(ctx))
                managed = paper_executor.get_falcon_paper_epoch_management_state()
                self.assertTrue(managed["ok"] and managed["falcon_paper_epoch_management_only"])
                self.assertEqual(managed["positions"], rows)
                rejected = paper_executor.execute_paper_from_engine(self._epoch_plan(ctx, symbol="SOLUSDT"))
                self.assertEqual(rejected["payload"]["status"], conflict)
                self.assertEqual(before, {p: p.read_bytes() for p in ctx.epoch_dir.iterdir()})

    def test_epoch_lost_seen_write_keeps_audited_position_authoritative(self):
        self._seen_write_uncertain(replaced=False)

    def test_epoch_seen_write_lost_confirmation_never_replaces_marker(self):
        self._seen_write_uncertain(replaced=True)

    def _seen_write_uncertain(self, *, replaced):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        write = paper_executor._write_json

        def lose_marker(path, data, **kwargs):
            if path != paths["paper_seen"]:
                return write(path, data, **kwargs)
            if replaced:
                self.assertTrue(write(path, data, **kwargs))
            return False

        with mock.patch.object(paper_executor, "_write_json", side_effect=lose_marker):
            result = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertFalse(result["ok"])
        failure = result["payload"]
        self.assertEqual(failure["status"], "FALCON_PAPER_EPOCH_SEEN_WRITE_UNCONFIRMED")
        self.assertTrue(failure["position_persisted"])
        self.assertFalse(failure["entry_audit_log_persisted"] or failure["exchange_executor_called"])
        receipt = json.loads((context.epoch_dir / "paper_opening_receipt.json").read_bytes())
        self.assertEqual(receipt["status"], "PENDING")
        expected = {plan["idempotency_key"]: receipt["marker"]}
        self.assertEqual(json.loads(paths["paper_seen"].read_bytes()), expected if replaced else {})
        self.assertEqual(paths["paper_log"].read_bytes(), b"")
        before = {p: p.read_bytes() for p in context.epoch_dir.iterdir()}
        retry = paper_executor.execute_paper_from_engine(plan)
        self.assertIn("FALCON_PAPER_EPOCH_ENTRY_LOG_INVALID", retry["payload"]["status"])
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        self.assertEqual(before, {p: p.read_bytes() for p in context.epoch_dir.iterdir()})
        with mock.patch.object(paper_executor, "_write_json", wraps=write) as writes:
            for _ in range(2):
                self.assertTrue(paper_executor.recover_falcon_epoch_opening(context))
            self.assertEqual(writes.call_count, 0 if replaced else 1)
        self.assertEqual(json.loads(paths["paper_seen"].read_bytes()), expected)
        self.assertEqual(json.loads(paths["paper_log"].read_bytes()), receipt["opening"])
        self.assertEqual(before[paths["paper_positions"]], paths["paper_positions"].read_bytes())
        self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        duplicate = paper_executor.execute_paper_from_engine(plan)["payload"]
        self.assertEqual(duplicate["status"], "PAPER_DUPLICATE_BLOCKED")
        self.assertEqual(duplicate["trade_id"], failure["trade_id"])
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])

    def test_epoch_rechecks_durable_results_even_with_fresh_manager(self):
        context, paths = self._ready_epoch()
        plan = self._epoch_plan(context)
        self.assertTrue(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
        status = "FALCON_PAPER_EPOCH_OUTCOME_RECONCILIATION_INVALID"
        for name, invalid in (
            ("outcome_stats", "{}"),
            ("outcome_stats", '{"falcon_paper_epoch_id":"foreign"}'),
            ("outcome_log", "{"),
            ("outcome_log", '{"event":"PAPER_OUTCOME_EVALUATED","paper_epoch_id":"foreign"}'),
        ):
            with self.subTest(name=name, invalid=invalid):
                original = paths[name].read_bytes()
                paths[name].write_text(invalid, encoding="utf-8")
                before = {key: path.read_bytes() for key, path in paths.items()}
                health = paper_executor.paper_integrated_health()
                self.assertFalse(health["falcon_paper_epoch_admission_ready"])
                self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
                self.assertEqual(health["falcon_paper_epoch_admission_status"], status)
                attempt = paper_executor.execute_paper_from_engine(plan)
                self.assertFalse(attempt["ok"])
                self.assertEqual(attempt["payload"]["status"], status)
                self.assertEqual(before, {key: path.read_bytes() for key, path in paths.items()})
                paths[name].write_bytes(original)

    def test_epoch_health_blocks_pending_or_invalid_lifecycle_storage(self):
        context, paths = self._ready_epoch()
        plan, pair = self._opening_proposal(context)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        position, = json.loads(paths["paper_positions"].read_bytes())
        closed_position = {
            **position,
            "status": "CLOSED",
            "closed_at": "12/12/2026 10:00:00",
            "closed_epoch": 1797073200.0,
            "exit_price": 99.0,
            "close_reason": "STOP_HIT",
            "pnl_pct": -1.0,
            "r_result": -1.0,
            "last_price": 99.0,
            "tp50_hit": False,
            "breakeven": False,
            "trailing_active": False,
        }
        event = paper_lifecycle._build_lifecycle_event(
            "PAPER_TRADE_CLOSED", closed_position, position, 99.0
        )
        event["event_id"] = "epoch-lifecycle-event-1"

        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED"},
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_epoch_manager_gate",
            return_value={"ready": True, "status": "MANAGEMENT_CYCLE_COMPLETE"},
        ):
            ready = paper_executor.paper_integrated_health()
            pending_position = {
                **closed_position,
                "_lifecycle_pending_events": [event],
            }
            paths["paper_positions"].write_text(
                json.dumps([pending_position]), encoding="utf-8"
            )
            pending = paper_executor.paper_integrated_health()
            conflicting_pending_position = {
                **closed_position,
                "_lifecycle_pending_events": [
                    {**event, "execution_mode": "LIVE"}
                ],
            }
            paths["paper_positions"].write_text(
                json.dumps([conflicting_pending_position]), encoding="utf-8"
            )
            conflicting_pending = paper_executor.paper_integrated_health()
            paths["paper_positions"].write_text(
                json.dumps([closed_position]), encoding="utf-8"
            )
            missing_close_event = paper_executor.paper_integrated_health()
            paths["lifecycle_log"].write_text(
                json.dumps(event) + "\n", encoding="utf-8"
            )
            recorded_close = paper_executor.paper_integrated_health()
            paths["lifecycle_log"].write_text(
                json.dumps({**event, "execution_mode": "LIVE"}) + "\n",
                encoding="utf-8",
            )
            conflicting_logged_event = paper_executor.paper_integrated_health()
            paths["lifecycle_log"].write_text(
                json.dumps({**event, "exit_price": 1000.0}) + "\n",
                encoding="utf-8",
            )
            altered_close_event = paper_executor.paper_integrated_health()
            bool_numeric_position = {
                **closed_position, "exit_price": 1.0, "last_price": 1.0,
                "close_reason": "PAPER_DISASTER_STOP",
            }
            bool_numeric_event = {
                **event,
                "price": 1.0, "last_price": 1.0, "close_reason": "PAPER_DISASTER_STOP",
                "exit_price": True,
                "after": bool_numeric_position,
            }
            paths["paper_positions"].write_text(
                json.dumps([bool_numeric_position]), encoding="utf-8"
            )
            paths["lifecycle_log"].write_text(
                json.dumps(bool_numeric_event) + "\n", encoding="utf-8"
            )
            bool_numeric_close_event = paper_executor.paper_integrated_health()
            paths["paper_positions"].write_text(
                json.dumps([position]),
                encoding="utf-8",
            )
            paths["lifecycle_log"].write_text(
                json.dumps({**event, "paper_epoch_id": "wrong-epoch"}) + "\n",
                encoding="utf-8",
            )
            invalid = paper_executor.paper_integrated_health()
            paths["lifecycle_log"].unlink()
            missing_log = paper_executor.paper_integrated_health()

        self.assertTrue(ready["falcon_paper_epoch_admission_ready"])
        self.assertEqual(ready["falcon_paper_epoch_lifecycle_outbox_pending"], 0)
        self.assertFalse(pending["falcon_paper_epoch_admission_ready"])
        self.assertFalse(pending["falcon_paper_epoch_runtime_integration_ready"])
        self.assertEqual(
            pending["falcon_paper_epoch_admission_status"],
            "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING",
        )
        self.assertEqual(pending["falcon_paper_epoch_lifecycle_outbox_pending"], 1)
        self.assertFalse(conflicting_pending["falcon_paper_epoch_admission_ready"])
        self.assertFalse(
            conflicting_pending["falcon_paper_epoch_lifecycle_log_ready"]
        )
        self.assertIn(
            "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID",
            conflicting_pending["falcon_paper_epoch_lifecycle_log_status"],
        )
        self.assertFalse(missing_close_event["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertIn(
            "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID",
            missing_close_event["falcon_paper_epoch_lifecycle_log_status"],
        )
        self.assertTrue(recorded_close["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertFalse(
            conflicting_logged_event["falcon_paper_epoch_admission_ready"]
        )
        self.assertFalse(
            conflicting_logged_event["falcon_paper_epoch_lifecycle_log_ready"]
        )
        self.assertFalse(altered_close_event["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertIn(
            "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID",
            altered_close_event["falcon_paper_epoch_lifecycle_log_status"],
        )
        self.assertFalse(
            bool_numeric_close_event["falcon_paper_epoch_lifecycle_log_ready"]
        )
        self.assertIn(
            "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID",
            bool_numeric_close_event["falcon_paper_epoch_lifecycle_log_status"],
        )
        self.assertFalse(invalid["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertFalse(invalid["falcon_paper_epoch_admission_ready"])
        self.assertIn(
            "FALCON_PAPER_EPOCH_LIFECYCLE_STORAGE_INVALID",
            invalid["falcon_paper_epoch_lifecycle_log_status"],
        )
        self.assertFalse(missing_log["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertEqual(
            missing_log["falcon_paper_epoch_lifecycle_log_status"],
            "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_MISSING",
        )
        self.assertFalse(missing_log["falcon_paper_epoch_admission_ready"])

    def test_epoch_manager_readiness_is_required_for_epoch_integration(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "LEGACY_HISTORY_QUARANTINED"},
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_epoch_manager_gate",
            return_value={"ready": False, "status": "MANAGER_NOT_READY"},
        ):
            health = paper_executor.paper_integrated_health()

        self.assertTrue(health["falcon_paper_epoch_admission_ready"])
        self.assertFalse(health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertEqual(
            health["falcon_paper_epoch_runtime_integration_status"],
            "MANAGER_NOT_READY",
        )

    def test_epoch_manager_gate_rejects_missing_or_stale_cycle_heartbeat(self):
        context, _ = self._epoch_context("epoch-heartbeat")

        def runtime_health(**overrides):
            health = {
                "falcon_paper_epoch_manager_ready": True,
                "falcon_paper_epoch_manager_status": "MANAGEMENT_CYCLE_COMPLETE",
                "falcon_paper_epoch_runtime_integration_ready": True,
                "falcon_paper_epoch_runtime_integration_status": (
                    "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED"
                ),
                "falcon_paper_epoch_manager_cycle_completed_monotonic": (
                    time_monotonic
                ),
                "falcon_paper_epoch_manager_cycle_max_age_seconds": 60.0,
            }
            health.update(overrides)
            return self._bound_manager(context, health)

        time_monotonic = paper_executor.time.monotonic()
        runtime = SimpleNamespace(LOADED_BOTS={"FALCON": runtime_health()})
        with mock.patch.dict(sys.modules, {"main": runtime}):
            self.assertFalse(paper_executor._falcon_paper_epoch_manager_gate(context)["ready"])
            for value in (None, False, 1, "true"):
                runtime.CENTRAL_RUNTIME_READY = value
                result = paper_executor._falcon_paper_epoch_manager_gate(context)
                self.assertFalse(result["ready"])
                self.assertEqual(result["status"], "FALCON_PAPER_EPOCH_CENTRAL_RUNTIME_NOT_READY")
            runtime.CENTRAL_RUNTIME_READY = True
            self.assertTrue(paper_executor._falcon_paper_epoch_manager_gate(context)["ready"])

        for health, expected_status in (
            (
                runtime_health(
                    falcon_paper_epoch_manager_cycle_completed_monotonic=None
                ),
                "FALCON_PAPER_EPOCH_MANAGER_HEARTBEAT_UNAVAILABLE",
            ),
            (
                runtime_health(
                    falcon_paper_epoch_manager_cycle_completed_monotonic=(
                        time_monotonic - 61.0
                    )
                ),
                "FALCON_PAPER_EPOCH_MANAGER_STALE",
            ),
        ):
            with mock.patch.dict(
                sys.modules,
                {"main": SimpleNamespace(CENTRAL_RUNTIME_READY=True, LOADED_BOTS={"FALCON": health})},
            ):
                result = paper_executor._falcon_paper_epoch_manager_gate(context)
            self.assertFalse(result["ready"])
            self.assertEqual(result["status"], expected_status)

    def test_epoch_persistence_health_rejects_missing_or_required_latch(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")

        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ):
            missing = paper_executor._falcon_paper_epoch_runtime_state()
            paths["reconciliation_latch"].write_text(
                json.dumps(self._epoch_latch_payload(
                    context, reconciliation_required=True
                )),
                encoding="utf-8",
            )
            required = paper_executor._falcon_paper_epoch_runtime_state()

        self.assertFalse(missing["ready"])
        self.assertEqual(missing["status"], "FALCON_PAPER_EPOCH_LATCH_MISSING")
        self.assertFalse(required["ready"])
        self.assertEqual(required["status"], "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED")

    def test_projection_latch_allows_only_management_reader_for_exact_reasons(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ):
            for reason in (
                "FALCON_EPOCH_EVENT_HISTORY_WRITE_FAILED",
                "FALCON_EPOCH_SIGNAL_HISTORY_WRITE_FAILED",
            ):
                payload = self._epoch_latch_payload(
                    context, reconciliation_required=True
                )
                payload["reason"] = reason
                paths["reconciliation_latch"].write_text(
                    json.dumps(payload), encoding="utf-8"
                )

                ordinary = paper_executor._falcon_paper_epoch_runtime_state()
                management = paper_executor.get_falcon_paper_epoch_management_state()

                self.assertFalse(ordinary["ready"])
                self.assertEqual(
                    ordinary["status"],
                    "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED",
                )
                self.assertTrue(management["ok"])
                self.assertTrue(management["falcon_paper_epoch_management_only"])
                self.assertFalse(management["falcon_paper_epoch_admission_ready"])
                self.assertEqual(
                    management["falcon_paper_epoch_persistence_state_status"],
                    "FALCON_PAPER_EPOCH_MANAGEMENT_ONLY_RECONCILIATION_REQUIRED",
                )

            payload["reason"] = "UNRECOGNIZED_FAILURE"
            paths["reconciliation_latch"].write_text(
                json.dumps(payload), encoding="utf-8"
            )
            rejected = paper_executor.get_falcon_paper_epoch_management_state()
        self.assertFalse(rejected["ok"])
        self.assertIsNone(rejected["positions"])

    def test_epoch_persistence_health_rejects_changed_legacy_attestations(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_positions"].write_text("[]", encoding="utf-8")
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        with mock.patch.object(
            paper_executor,
            "_paper_file_access_verified",
            side_effect=lambda path: Path(path).resolve().is_relative_to(self.root.resolve()),
        ):
            for key, value in (
                ("legacy_history_status", "RECONCILED"),
                ("legacy_latch_sha256", "c" * 64),
                ("source_commit", "d" * 40),
            ):
                payload = self._epoch_latch_payload(context)
                payload[key] = value
                paths["reconciliation_latch"].write_text(
                    json.dumps(payload), encoding="utf-8"
                )
                state = paper_executor._falcon_paper_epoch_runtime_state()
                self.assertFalse(state["ready"], key)
                self.assertEqual(
                    state["status"], "FALCON_PAPER_EPOCH_LATCH_INVALID", key
                )

    def test_epoch_log_reads_only_isolated_epoch_log(self):
        context, paths = self._configure_epoch_fixture()
        paths["paper_log"].unlink()
        missing = paper_executor.read_paper_integrated_log()
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["status"], "FALCON_PAPER_EPOCH_LOG_MISSING")
        self.assertIsNone(missing["count"])
        self.assertIsNone(missing["items"])

        self.log_file.write_text(
            json.dumps({"event": "LEGACY_FALCON_EVENT"}) + "\n"
            + json.dumps({"event": "LEGACY_OTHER_BOT_EVENT"}) + "\n",
            encoding="utf-8",
        )
        epoch_event = {
            "event": "PAPER_TRADE_OPENED",
            "bot": "FALCON",
            "mode": "PAPER",
            "paper_epoch_id": context.epoch_id,
        }
        paths["paper_log"].write_text(json.dumps(epoch_event) + "\n", encoding="utf-8")

        result = paper_executor.read_paper_integrated_log()
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"], [epoch_event])
        self.assertTrue(result["legacy_shared_log_excluded"])
        self.assertEqual(result["falcon_paper_epoch_id"], context.epoch_id)

        paths["paper_log"].write_text(
            json.dumps({**epoch_event, "execution_mode": "LIVE"}) + "\n",
            encoding="utf-8",
        )
        conflicting_mode = paper_executor.read_paper_integrated_log()
        self.assertFalse(conflicting_mode["ok"])
        self.assertEqual(conflicting_mode["status"], "FALCON_PAPER_EPOCH_LOG_INVALID")

        paths["paper_log"].write_text(
            json.dumps({
                "event": "BAD_OWNER",
                "bot": "FALCON",
                "mode": "PAPER",
                "paper_epoch_id": "other-epoch",
            }) + "\n",
            encoding="utf-8",
        )
        invalid = paper_executor.read_paper_integrated_log()
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["status"], "FALCON_PAPER_EPOCH_LOG_INVALID")

    def test_health_does_not_report_zero_for_corrupt_or_unidentified_state(self):
        self.positions_file.write_text("{invalid", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")
        health = paper_executor.paper_integrated_health()
        self.assertFalse(health["ok"])
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_INVALID")
        self.assertFalse(health["state_files_valid"])
        self.assertIsNone(health["open_positions"])

        self.positions_file.write_text(json.dumps([{"status": "OPEN"}]), encoding="utf-8")
        health = paper_executor.paper_integrated_health()
        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_INVALID")
        self.assertIsNone(health["total_positions"])

    def test_open_positions_query_does_not_turn_missing_state_into_empty_positions(self):
        result = paper_executor.get_paper_integrated_open_positions()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "PAPER_STATE_FILES_MISSING")
        self.assertIsNone(result["count"])
        self.assertIsNone(result["positions"])

    def test_missing_position_ledger_blocks_without_initializing_or_logging(self):
        self.seen_file.write_text("{}", encoding="utf-8")
        self.positions_file.unlink(missing_ok=True)

        result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_UNINITIALIZED")
        self.assertEqual(result["payload"]["errors"], ["PAPER_POSITION_LEDGER_MISSING"])
        self.assertTrue(self.seen_file.exists())
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.log_file.exists())

    def test_missing_seen_ledger_blocks_without_initializing_or_logging(self):
        self._initialize_state()
        positions_before = self.positions_file.read_bytes()
        self.seen_file.unlink()

        result = paper_executor.execute_paper_from_engine(
            {"plan": self._plan("paper-seen-ledger-missing-v1")}
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_UNINITIALIZED")
        self.assertEqual(result["payload"]["errors"], ["PAPER_IDEMPOTENCY_STATE_MISSING"])
        self.assertEqual(self.positions_file.read_bytes(), positions_before)
        self.assertFalse(self.seen_file.exists())
        self.assertFalse(self.log_file.exists())

    def test_position_ledger_disappearing_after_presence_check_fails_closed(self):
        self._initialize_state()
        original_read = paper_executor._read_state_json

        def remove_required_ledger_before_open(path, default, *, required=False):
            if Path(path) == self.positions_file and required:
                self.positions_file.unlink(missing_ok=True)
            return original_read(path, default, required=required)

        with mock.patch.object(
            paper_executor,
            "_read_state_json",
            side_effect=remove_required_ledger_before_open,
        ):
            result = paper_executor.execute_paper_from_engine(
                {"plan": self._plan("paper-ledger-disappeared-v1")}
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")
        self.assertFalse(self.positions_file.exists())
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})
        self.assertFalse(self.log_file.exists())

    def test_open_positions_endpoint_fails_closed_if_ledger_disappears_after_health(self):
        self._initialize_state()
        original_read = paper_executor._read_state_json
        removed = False

        def remove_after_health(path, default, *, required=False):
            nonlocal removed
            if Path(path) == self.positions_file and required and not removed:
                # The first required read is inside health; remove it only after
                # health has completed, immediately before the endpoint's read.
                removed = True
                return original_read(path, default, required=required)
            if Path(path) == self.positions_file and required:
                self.positions_file.unlink(missing_ok=True)
            return original_read(path, default, required=required)

        with mock.patch.object(
            paper_executor, "_read_state_json", side_effect=remove_after_health
        ):
            result = paper_executor.get_paper_integrated_open_positions()

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "PAPER_STATE_FILES_INVALID")
        self.assertIsNone(result["count"])
        self.assertIsNone(result["positions"])

    def test_executor_blocks_when_exact_state_file_path_is_not_verified(self):
        self._initialize_state()
        original_guard = paper_executor._paper_file_access_verified

        def guard(path):
            return False if Path(path) == self.positions_file else original_guard(path)

        with mock.patch.object(paper_executor, "_paper_file_access_verified", side_effect=guard):
            result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_DATA_MOUNT_NOT_VERIFIED")
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})
        self.assertFalse(self.log_file.exists())

    def test_empty_ledgers_open_only_a_paper_position_without_exchange_order(self):
        self._initialize_state()

        result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertTrue(result["ok"])
        payload = result["payload"]
        self.assertEqual(payload["status"], "PAPER_OPENED")
        self.assertTrue(payload["paper_execution_enabled"])
        self.assertFalse(payload["real_execution_enabled"])
        self.assertFalse(payload["exchange_executor_called"])
        self.assertEqual(len(self._positions()), 1)
        position = self._positions()[0]
        self.assertEqual(position["status"], "OPEN")
        self.assertEqual(position["mode"], "PAPER")
        self.assertFalse(position["exchange_executor_called"])
        self.assertIsNone(position["real_exchange_order_id"])

    def test_integrated_paper_entry_stop_and_outcome_cycle_uses_only_temp_state(self):
        """Exercise the integrated executor, lifecycle, and outcome on temp files."""
        self._initialize_state()
        lifecycle_log = self.root / "lifecycle.jsonl"
        outcome_log = self.root / "outcome.jsonl"
        outcome_stats = self.root / "outcome_stats.json"

        def temp_path_guard(path, **_kwargs):
            try:
                Path(path).resolve().relative_to(self.root.resolve())
            except (OSError, ValueError, TypeError):
                return False
            return True

        patches = [
            mock.patch.object(paper_executor, "DATA_DIR", self.root),
            mock.patch.object(
                paper_executor,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                paper_state_storage,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
            mock.patch.object(
                paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file
            ),
            mock.patch.object(
                paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", lifecycle_log
            ),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(
                paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False
            ),
            mock.patch.object(
                paper_lifecycle,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(
                outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file
            ),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", outcome_log),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", outcome_stats),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
            mock.patch.object(
                outcome_evaluator,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.assertTrue(paper_executor._paper_file_access_verified(self.positions_file))
        self.assertFalse(
            paper_executor._paper_file_access_verified(
                self.root.parent / "outside-paper-state.json"
            )
        )

        opened = paper_executor.execute_paper_from_engine(
            {"plan": self._plan("paper-cycle-stop-outcome-v1")}
        )
        self.assertTrue(opened["ok"], opened)
        self.assertEqual(opened["payload"]["status"], "PAPER_OPENED")
        self.assertFalse(opened["payload"]["exchange_executor_called"])

        tp50 = paper_lifecycle.update_paper_position_price(
            trade_id=opened["payload"]["trade_id"],
            price=110.0,
        )
        self.assertTrue(tp50["ok"], tp50)
        self.assertEqual(tp50["status"], "PAPER_LIFECYCLE_UPDATED")
        after_tp50 = self._positions()[0]
        self.assertEqual(after_tp50["status"], "OPEN")
        self.assertTrue(after_tp50["tp50_hit"])
        self.assertTrue(after_tp50["breakeven"])
        self.assertEqual(after_tp50["sl_current"], 100.0)

        stopped = paper_lifecycle.update_paper_position_price(
            trade_id=opened["payload"]["trade_id"],
            price=99.0,
        )
        self.assertTrue(stopped["ok"], stopped)
        self.assertEqual(stopped["status"], "PAPER_LIFECYCLE_UPDATED")
        closed = self._positions()[0]
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(closed["close_reason"], "STOP_HIT")
        self.assertEqual(closed["exit_price"], 99.0)
        self.assertFalse(closed["exchange_executor_called"])
        self.assertIsNone(closed["real_exchange_order_id"])

        evaluated = outcome_evaluator.evaluate_closed_paper_trades()
        self.assertTrue(evaluated["ok"], evaluated)
        self.assertEqual(evaluated["status"], "OUTCOME_EVALUATION_DONE")
        self.assertEqual(evaluated["evaluated_count"], 1)
        final_position = self._positions()[0]
        self.assertTrue(final_position["outcome_evaluated"])
        self.assertEqual(evaluated["stats"]["global"]["trades"], 1)
        self.assertTrue(lifecycle_log.is_file())
        self.assertTrue(outcome_log.is_file())
        self.assertTrue(outcome_stats.is_file())

    def test_falcon_epoch_scanner_entry_manager_and_outcome_are_isolated(self):
        """Run one real scanner cycle through isolated PAPER entry/management files."""
        import os
        from datetime import datetime, timezone
        from redis_bandwidth import build_bounded_event_history_payload

        epoch_id = "epoch-e2e-local"
        source_commit = "a" * 40
        epoch_dir = self.root / epoch_registry.EPOCHS_DIRECTORY / epoch_id
        paths = {
            key: epoch_dir / filename
            for key, filename in epoch_registry.EPOCH_STATE_FILES.items()
        }
        legacy_latch = self.root / epoch_registry.LEGACY_LATCH_FILENAME
        legacy_latch_text = json.dumps(
            {
                "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
                "reconciliation_required": True,
                "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
            },
            separators=(",", ":"),
        )
        legacy_latch.write_text(legacy_latch_text, encoding="utf-8")
        # Use the real staging and activation APIs, not a hand-built ACTIVE
        # manifest. Pin the activation clock before the synthetic signal.
        epoch_env = {
            paper_executor.FALCON_PAPER_EPOCH_ID_ENV: epoch_id,
            paper_executor.FALCON_PAPER_EPOCH_SOURCE_COMMIT_ENV: source_commit,
            "FALCON_PAPER_NOTIONAL_USDT": "10",
            "FALCON_MODE": "PAPER",
            "CENTRAL_PAPER_EXECUTION_ENABLED": "true",
            "BROKER_DRY_RUN": "true",
            "ENABLE_REAL_TRADING": "false",
            "CENTRAL_REAL_EXECUTION_ENABLED": "false",
            "CENTRAL_REAL_PILOT_ENABLED": "false",
        }
        env = mock.patch.dict(os.environ, epoch_env)
        env.start()
        self.addCleanup(env.stop)
        frozen_clock = mock.Mock()
        frozen_clock.now.return_value = datetime(2026, 12, 9, tzinfo=timezone.utc)
        with (
            mock.patch.object(epoch_activation, "datetime", frozen_clock),
            mock.patch.object(epoch_staging, "datetime", frozen_clock),
        ):
            staged = epoch_staging.prepare_falcon_paper_epoch(
                data_root=self.root, epoch_id=epoch_id, source_commit=source_commit,
                signal_candle_cutoff_ms=1_796_773_500_000,
            )
            activated = epoch_activation.activate_falcon_paper_epoch(
                data_root=self.root, epoch_id=epoch_id, source_commit=source_commit,
                confirm_epoch_id=epoch_id, confirm_source_commit=source_commit,
                confirm_prepared_sha256=staged["prepared_sha256"],
            )
        self.assertTrue(activated["ok"], activated)

        def temp_path_guard(path, **_kwargs):
            try:
                Path(path).resolve().relative_to(self.root.resolve())
            except (OSError, ValueError, TypeError):
                return False
            return True

        with mock.patch.object(
            epoch_registry,
            "paper_data_mount_verified",
            side_effect=temp_path_guard,
        ), mock.patch.object(
            epoch_registry,
            "paper_file_exists",
            side_effect=lambda path: Path(path).is_file(),
        ), mock.patch.object(
            epoch_registry,
            "read_paper_text",
            side_effect=lambda path, *, encoding="utf-8", **_kwargs: Path(path).read_text(
                encoding=encoding
            ),
        ):
            context = epoch_registry.load_active_falcon_paper_epoch_context(
                epoch_id,
                expected_source_commit=source_commit,
                data_root=self.root,
            )
        self.assertEqual(context.epoch_dir, epoch_dir.resolve())
        self.assertEqual(context.signal_candle_cutoff_ms, 1_796_774_400_000)

        shared_positions = self.positions_file
        shared_positions.write_text("[]", encoding="utf-8")
        shared_seen = self.seen_file
        shared_seen.write_text("{}", encoding="utf-8")
        shared_positions_before = shared_positions.read_bytes()
        shared_seen_before = shared_seen.read_bytes()

        patchers = [
            mock.patch.object(paper_executor, "DATA_DIR", self.root),
            mock.patch.object(paper_executor, "PAPER_EXECUTION_ENABLED", True),
            mock.patch.object(paper_executor, "REAL_EXECUTION_ENABLED", False),
            mock.patch.object(
                paper_executor,
                "_paper_file_access_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                paper_executor, "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                paper_state_storage, "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                paper_executor,
                "_paper_persistence_guard",
                return_value={"allowed": True, "status": "TEMP_DISK_READY"},
            ),
            mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", shared_positions),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False),
            mock.patch.object(
                paper_lifecycle,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", shared_positions),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
            mock.patch.object(
                outcome_evaluator,
                "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                epoch_registry, "paper_data_mount_verified",
                side_effect=temp_path_guard,
            ),
            mock.patch.object(
                epoch_registry, "paper_file_exists",
                side_effect=lambda path: Path(path).is_file(),
            ),
            mock.patch.object(
                epoch_registry, "read_paper_text",
                side_effect=lambda path, *, encoding="utf-8", **_kwargs: Path(path).read_text(
                    encoding=encoding
                ),
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        # The real health gate reads this in-process manager state, just as
        # paper_integrated_health does in the single Gunicorn worker.
        runtime_health = {}
        runtime_health[
            "falcon_paper_epoch_manager_cycle_max_age_seconds"
        ] = 60.0
        falcon_runtime = self._bound_manager(context, runtime_health)
        self._entry_clock(1_796_775_300_000)
        fake_main = SimpleNamespace(CENTRAL_RUNTIME_READY=True, LOADED_BOTS={"FALCON": falcon_runtime})
        main_patch = mock.patch.dict(sys.modules, {"main": fake_main})
        main_patch.start()
        self.addCleanup(main_patch.stop)

        signal = attach_falcon_signal_identity(
            {
                "bot": "FALCON",
                "symbol": "BTCUSDT",
                "setup": "FALCON15",
                "side": "LONG",
                "timeframe": "15m",
                "ny_date": "2026-12-09",
                "signal_ts": 1_796_775_300_000,
                "entry": 100.0,
                "stop": 95.0,
                "tp50": 110.0,
                "risk_pct": 1.0,
                "execution_mode": "PAPER",
            },
            birth_facts={
                "closed_candle_ts": 1_796_775_300_000,
                "closed_candle_high": 101.0,
                "closed_candle_low": 99.0,
                "closed_candle_close": 100.0,
                "orb_range_high": 99.0,
                "orb_range_low": 95.0,
                "orb_range_minutes": 15,
                "orb_range_start_ny": "09:30",
                "orb_range_end_ny": "09:45",
            },
        )

        falcon_source = (ROOT / "bots" / "falcon.py").read_text(encoding="utf-8")
        falcon_tree = ast.parse(falcon_source)
        selected = []
        for function_name in (
            "_falcon_process_paper_entry_serialized",
            "_falcon_runtime_drain_denial",
            "_falcon_process_paper_epoch_entry",
            "_epoch_projection_sample",
            "_epoch_pair_args",
            "_append_epoch_denial",
            "_recover_epoch_redis_suffix",
            "_falcon_epoch_entry_evidence",
            "_falcon_manage_paper_epoch_cycle",
            "scanner_loop",
            "_is_falcon_paper_legacy_state_key",
            "_is_falcon_paper_global_summary_dedup_key",
            "redis_get_json",
            "redis_set_json",
            "_set_falcon_events_persist_health",
            "_falcon_events_exception_code",
            "_fail_falcon_events_persist",
            "_decode_falcon_events_value",
            "_build_falcon_events_payload",
            "_append_falcon_event_bounded",
            "_falcon_event_mode",
            "_falcon_event_declared_modes",
            "_falcon_paper_epoch_history_rows",
            "redis_list_append",
            "record_event",
            "read_falcon_paper_epoch_events",
        ):
            definitions = [
                node for node in falcon_tree.body
                if isinstance(node, ast.FunctionDef) and node.name == function_name
            ]
            self.assertTrue(definitions, function_name)
            selected.append(definitions[-1])

        # The first price is consumed by the simulated post-restart manager
        # pass; the next reaches TP50 and the final one triggers the stop.
        prices = iter((100.0, 110.0, 99.0))
        from runtime_drain_v1 import RuntimeDrainState
        runtime_drain = RuntimeDrainState()
        drain_checks = {"count": 0}

        def drain_after_one_scan():
            drain_checks["count"] += 1
            return drain_checks["count"] > 1

        class ClosedCandleFixture:
            def __init__(self):
                self.iloc = self

            def __len__(self):
                return 1

            def __getitem__(self, _index):
                return {"ts": 2_000}

        def safe_float(value, default=None):
            try:
                parsed = float(value)
            except (TypeError, ValueError, OverflowError):
                return default
            return parsed if math.isfinite(parsed) else default

        epoch_redis_values = {}
        # Recreate an independent scanner observation before the scanner annotates its input.
        fresh_replay = json.loads(json.dumps(signal))
        epoch_signal_key = f"falcon:paper_epochs:{epoch_id}:signals"

        epoch_event_key = context.redis_key("falcon:events")

        def sample_redis(script, *, keys):
            self.assertEqual(keys, [epoch_signal_key, epoch_event_key])
            self.assertIn("PTTL", script)
            return [field for key in keys for field in
                    (epoch_redis_values.get(key, ""), -1 if key in epoch_redis_values else -2)]

        def redis_read(_client, key, *, caller, no_cache=False):
            self.assertIn(key, {epoch_signal_key, epoch_event_key})
            self.assertTrue(no_cache)
            return epoch_redis_values.get(key)

        def redis_write(_client, key, payload, *, caller, skip_unchanged=True, cache_ttl_seconds=None):
            self.assertIn(key, {epoch_signal_key, epoch_event_key})
            self.assertFalse(skip_unchanged)
            self.assertEqual(cache_ttl_seconds, 0)
            epoch_redis_values[key] = payload
            return True

        namespace = {
            "position_mutation_lock": threading.RLock(),
            "FALCON_PAPER_EPOCH_CONFIGURED": True,
            "FALCON_PAPER_EPOCH_CONTEXT": context,
            "load_configured_active_falcon_paper_epoch_context": lambda: context,
            "FALCON_MODE": "PAPER",
            "MAX_OPEN_POSITIONS": 10,
            "HEALTH": runtime_health,
            "TIMEFRAME": "15m",
            "epoch_entry_candle_is_current": epoch_entry_candle_is_current,
            "paper_integrated_health": paper_executor.paper_integrated_health,
            "get_falcon_paper_epoch_positions": paper_executor.get_falcon_paper_epoch_positions,
            "execute_paper_from_engine": paper_executor.execute_paper_from_engine,
            "build_falcon_paper_epoch_plan": build_falcon_paper_epoch_plan,
            "safe_float": safe_float,
            "safe_fetch_price": lambda _symbol, *, epoch_position: (
                (next(prices), time.time_ns() // 1_000_000)
                if epoch_position.get("opened_epoch", 0) > 0 else None
            ),
            "r_for_side": lambda side, entry, stop, price: (
                (price - entry) / abs(entry - stop)
                if side == "LONG"
                else (entry - price) / abs(entry - stop)
            ),
            "calc_chandelier_stop": lambda _position: 100.0,
            "BE_TRIGGER_R": 1.5,
            "TRAIL_TRIGGER_R": 2.0,
            "math": math,
            "data_hora_sp_str": lambda: "08/12/2026 12:00:00",
            "falcon_open_position_count_for_runtime": lambda rows: sum(
                1 for row in rows.values() if row.get("status") == "OPEN"
            ),
            "has_open_position_for_symbol": lambda *_args, **_kwargs: False,
            "had_trade_today": lambda *_args, **_kwargs: False,
            "SIGNALS_KEY": f"falcon:paper_epochs:{epoch_id}:signals",
            "TRADES_KEY": context.redis_key("falcon:trades"),
            "EVENTS_KEY": "falcon:events",
            "FALCON_PAPER_EPOCH_EVENTS_KEY": epoch_event_key,
            "FALCON_PAPER_GLOBAL_EVENTS_KEY": "falcon:events",
            "_FALCON_PAPER_EPOCH_LEGACY_STATE_KEYS": frozenset(epoch_registry.EPOCH_REDIS_KEYS),
            "DAILY_SUMMARY_KEY": "falcon:daily_summary_sent",
            "MONTHLY_SUMMARY_KEY": "falcon:monthly_summary_sent",
            "FALCON_EVENTS_MAX_COUNT": 5000,
            "FALCON_EVENTS_MAX_SERIALIZED_BYTES": 4 * 1024 * 1024,
            "redis": _EPOCH_FIXTURE["synthetic_reader"](SimpleNamespace(eval_ro=sample_redis)),
            "PAPER_STATE_LOCK": paper_executor._PAPER_EXECUTION_LOCK,
            "redis_lock": threading.Lock(),
            "events_redis_lock": threading.Lock(),
            "manual_close_outcome_projection_lock": threading.RLock(),
            "json": json,
            "bandwidth_redis_get": redis_read,
            "bandwidth_redis_set": redis_write,
            "bandwidth_build_bounded_event_history_payload": build_bounded_event_history_payload,
            "falcon_paper_epoch_modes_are_paper": epoch_registry.falcon_paper_epoch_modes_are_paper,
            "cq_framework": None,
            "falcon_log_super_history": lambda *_args, **_kwargs: None,
            "funnel_inc": lambda *_args, **_kwargs: None,
            "safe_send_telegram": lambda *_args, **_kwargs: None,
            "signal_message": lambda _signal: "paper-only fixture",
            "RUNTIME_DRAIN": SimpleNamespace(
                is_draining=drain_after_one_scan,
                try_enter_management_cycle=runtime_drain.try_enter_management_cycle,
                leave_management_cycle=runtime_drain.leave_management_cycle,
            ),
            "ENABLE_FALCON": True,
            "STARTUP_GUARD_SECONDS": -1,
            "SCAN_SLEEP_SECONDS": 0,
            "SETUPS": {"FALCON15": {}},
            "get_positions": lambda: {},
            "load_watchlist": lambda: ["BTCUSDT"],
            "get_last_candles_by_symbol": lambda: {},
            "safe_fetch_ohlcv": lambda _symbol, *, for_entry: ClosedCandleFixture() if for_entry else None,
            "closed_candles": lambda candles: candles,
            "analyze_symbol_setup": lambda *_args: signal,
            "save_last_candles_by_symbol": lambda _value: None,
            "refresh_health_stats": lambda: None,
            "time": SimpleNamespace(
                time=lambda: 100.0,
                monotonic=paper_executor.time.monotonic,
                sleep=lambda _seconds: None,
            ),
        }
        module = ast.Module(body=sorted(selected, key=lambda node: node.lineno), type_ignores=[])
        exec(compile(module, str(ROOT / "bots" / "falcon.py"), "exec"), namespace)

        falcon_runtime._falcon_epoch_entry_evidence = namespace["_falcon_epoch_entry_evidence"]
        # A real initial manager pass must establish runtime readiness before
        # the health endpoint and scanner are allowed to admit an entry.
        initial_manager_cycle = namespace["_falcon_manage_paper_epoch_cycle"]()
        self.assertTrue(initial_manager_cycle["ok"], initial_manager_cycle)
        initial_health = paper_executor.paper_integrated_health()
        self.assertTrue(initial_health["falcon_paper_epoch_admission_ready"])
        self.assertTrue(initial_health["falcon_paper_epoch_runtime_integration_ready"])
        self.assertEqual(
            initial_health["falcon_paper_epoch_runtime_integration_status"],
            "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATED",
        )
        self.assertTrue(initial_health["falcon_legacy_history_quarantined"])
        self.assertEqual(legacy_latch.read_bytes(), legacy_latch_text.encode("utf-8"))

        positions = {}

        def submit(_client, *, epoch_id, keys, args):
            self.assertEqual(epoch_id, context.epoch_id)
            self.assertEqual(keys, [epoch_signal_key, epoch_event_key])
            self.assertEqual(args[:2] + args[4:], ["", "", "0", "0"])
            self.assertFalse(epoch_redis_values)
            epoch_redis_values.update(zip(keys, args[2:4]))
            return 1

        with mock.patch("redis_bandwidth.submit_falcon_epoch_recovery_once", side_effect=submit) as cas:
            namespace["scanner_loop"]()
        cas.assert_called_once()
        decision = signal.get("execution_decision")
        self.assertEqual(drain_checks["count"], 2)
        self.assertEqual(namespace["HEALTH"].get("last_signals_sent"), 1)
        self.assertIsNone(namespace["HEALTH"].get("last_error"))
        self.assertIsInstance(decision, dict)
        self.assertTrue(decision.get("allowed"), decision)
        self.assertEqual(decision["status"], "PAPER_OPENED")
        self.assertFalse(decision["exchange_executor_called"])
        self.assertAlmostEqual(decision["paper_notional_usdt"], 10.0)
        self.assertEqual(list(epoch_redis_values), [epoch_signal_key, epoch_event_key])
        projected_signals = json.loads(epoch_redis_values[epoch_signal_key])
        self.assertEqual(len(projected_signals), 1)
        self.assertEqual(projected_signals[0]["paper_epoch_id"], epoch_id)
        self.assertEqual(projected_signals[0]["execution_mode"], "PAPER")
        read_status, projected_events = namespace["read_falcon_paper_epoch_events"]()
        self.assertEqual(read_status, "CONFIGURED")
        self.assertEqual(len(projected_events), 1)
        self.assertEqual(projected_events[0]["event_type"], "SIGNAL")
        self.assertEqual(projected_events[0]["paper_epoch_id"], epoch_id)
        opened = paper_executor.get_falcon_paper_epoch_positions()
        self.assertTrue(opened["ok"], opened)
        self.assertEqual(opened["count"], 1)
        trade_id = opened["positions"][0]["trade_id"]
        self.assertEqual(projected_signals[0]["paper_executor_trade_id"], trade_id)
        self.assertEqual(projected_events[0]["paper_executor_trade_id"], trade_id)

        # A post-fill sample must replace the manager's zero-entry sample.
        # Direct engine admission must never reuse its five-minute window.
        sample = namespace["_falcon_epoch_entry_evidence"]
        self.assertEqual(runtime_health["falcon_paper_epoch_projection_count"], 1)
        self.assertEqual(runtime_health["falcon_paper_epoch_projection_status"], "VERIFIED")
        saved = dict(epoch_redis_values)
        entry = projected_signals[0]
        event = projected_events[0]
        for key, rows in (
            (epoch_signal_key, []),
            (epoch_signal_key, [entry, entry]),
            (epoch_signal_key, [{**entry, "paper_executor_trade_id": "wrong"}]),
            (epoch_signal_key, [{**entry, "stop": 91.0}]),
            (epoch_event_key, []),
            (epoch_event_key, [{**event, "entry": 90.0}]),
            (epoch_event_key, [{**event, "execution_decision": {
                **event["execution_decision"], "sent": True,
            }}]),
        ):
            with self.subTest(key=key, size=len(rows)):
                epoch_redis_values[key] = json.dumps(rows)
                self.assertIsNone(sample(context))
                self.assertFalse(paper_executor.paper_integrated_health()["falcon_paper_epoch_admission_ready"])
                epoch_redis_values.update(saved)
        self.assertEqual(sample(context), (trade_id,))
        with mock.patch.object(namespace["redis"], "eval_ro", side_effect=OSError("private")):
            self.assertTrue(sample(context, manager_count=1))
            self.assertIsNone(sample(context, manager_count=2))
            self.assertNotIn("private", runtime_health.get("last_warning", ""))
        self.assertEqual(sample(context), (trade_id,))
        runtime_health["falcon_paper_epoch_projection_checked_monotonic"] -= 301
        with mock.patch.object(namespace["redis"], "eval_ro", side_effect=OSError("private")):
            self.assertIsNone(sample(context, manager_count=1))
            self.assertNotIn("private", runtime_health.get("last_warning", ""))
        self.assertEqual(epoch_redis_values, saved)

        # Simulate a process restart after durable entry: discard in-memory
        # manager readiness, reload the ACTIVE authority from its manifest,
        # and require a fresh manager pass before replaying the same signal.
        runtime_health.clear()
        runtime_health[
            "falcon_paper_epoch_manager_cycle_max_age_seconds"
        ] = 60.0
        with mock.patch.object(
            epoch_registry,
            "paper_data_mount_verified",
            side_effect=temp_path_guard,
        ), mock.patch.object(
            epoch_registry,
            "paper_file_exists",
            side_effect=lambda path: Path(path).is_file(),
        ), mock.patch.object(
            epoch_registry,
            "read_paper_text",
            side_effect=lambda path, *, encoding="utf-8", **_kwargs: Path(path).read_text(
                encoding=encoding
            ),
        ):
            restarted_context = epoch_registry.load_active_falcon_paper_epoch_context(
                epoch_id,
                expected_source_commit=source_commit,
                data_root=self.root,
            )
        self.assertEqual(restarted_context.epoch_id, epoch_id)
        namespace["FALCON_PAPER_EPOCH_CONTEXT"] = restarted_context
        unready_after_restart = paper_executor.paper_integrated_health()
        self.assertFalse(
            unready_after_restart["falcon_paper_epoch_runtime_integration_ready"]
        )
        restart_manager_cycle = namespace["_falcon_manage_paper_epoch_cycle"]()
        self.assertTrue(restart_manager_cycle["ok"], restart_manager_cycle)
        ready_after_restart = paper_executor.paper_integrated_health()
        self.assertTrue(
            ready_after_restart["falcon_paper_epoch_runtime_integration_ready"]
        )
        epoch_positions_before_replay = paths["paper_positions"].read_bytes()
        epoch_seen_before_replay = paths["paper_seen"].read_bytes()
        # A previously decided object is not a fresh observation. Independently
        # verify that the original, undecided signal still hits duplicate protection.
        decided_allowed, decided = namespace["_falcon_process_paper_epoch_entry"](dict(signal), {})
        self.assertFalse(decided_allowed)
        self.assertEqual(decided["status"], "FALCON_PAPER_EPOCH_SIGNAL_SCOPE_INVALID")
        self.assertEqual(paths["paper_positions"].read_bytes(), epoch_positions_before_replay)
        self.assertEqual(paths["paper_seen"].read_bytes(), epoch_seen_before_replay)
        replay_allowed, replay_decision = namespace[
            "_falcon_process_paper_epoch_entry"
        ](fresh_replay, {})
        self.assertFalse(replay_allowed)
        self.assertIn(
            replay_decision["status"],
            {"PAPER_DUPLICATE_BLOCKED", "FALCON_POSITION_ALREADY_OPEN"},
        )
        self.assertEqual(
            paths["paper_positions"].read_bytes(), epoch_positions_before_replay
        )
        self.assertEqual(paths["paper_seen"].read_bytes(), epoch_seen_before_replay)
        self.assertEqual(shared_positions.read_bytes(), shared_positions_before)
        self.assertEqual(shared_seen.read_bytes(), shared_seen_before)

        tp50_cycle = namespace["_falcon_manage_paper_epoch_cycle"]()
        self.assertTrue(tp50_cycle["ok"], tp50_cycle)
        after_tp50 = json.loads(paths["paper_positions"].read_text(encoding="utf-8"))
        managed = next(row for row in after_tp50 if row["trade_id"] == trade_id)
        self.assertEqual(managed["status"], "OPEN")
        self.assertTrue(managed["tp50_hit"])

        # A failed derived Redis projection blocks new entries and readiness,
        # but the validated local epoch ledger must still be managed safely.
        projection_latch = context.state_path("reconciliation_latch")
        projection_failure = self._epoch_latch_payload(
            context, reconciliation_required=True
        )
        projection_failure["reason"] = "FALCON_EPOCH_SIGNAL_HISTORY_WRITE_FAILED"
        projection_latch.write_text(
            json.dumps(projection_failure, separators=(",", ":")),
            encoding="utf-8",
        )
        quarantined_health = paper_executor.paper_integrated_health()
        self.assertTrue(quarantined_health["falcon_legacy_history_quarantined"])
        self.assertTrue(quarantined_health["falcon_reconciliation_required"])
        self.assertEqual(
            quarantined_health["falcon_reconciliation_status"],
            "FALCON_PAPER_EPOCH_RECONCILIATION_REQUIRED",
        )
        self.assertFalse(quarantined_health["falcon_paper_epoch_admission_ready"])
        self.assertFalse(
            quarantined_health["falcon_paper_epoch_runtime_integration_ready"]
        )
        positions_before_latch_replay = paths["paper_positions"].read_bytes()
        seen_before_latch_replay = paths["paper_seen"].read_bytes()
        latch_replay_allowed, latch_replay_decision = namespace[
            "_falcon_process_paper_epoch_entry"
        ](signal, {})
        self.assertFalse(latch_replay_allowed)
        self.assertEqual(latch_replay_decision["decision"], "DENY")
        self.assertEqual(
            paths["paper_positions"].read_bytes(), positions_before_latch_replay
        )
        self.assertEqual(paths["paper_seen"].read_bytes(), seen_before_latch_replay)

        stopped_cycle = namespace["_falcon_manage_paper_epoch_cycle"]()
        self.assertTrue(stopped_cycle["ok"], stopped_cycle)
        self.assertEqual(
            stopped_cycle["status"], "MANAGED_WITH_RECONCILIATION_REQUIRED"
        )
        self.assertFalse(
            runtime_health["falcon_paper_epoch_runtime_integration_ready"]
        )

        epoch_positions = json.loads(paths["paper_positions"].read_text(encoding="utf-8"))
        closed = next(row for row in epoch_positions if row["trade_id"] == trade_id)
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(closed["close_reason"], "STOP_HIT")
        self.assertEqual(closed["exit_price"], 99.0)
        self.assertFalse(closed["exchange_executor_called"])
        self.assertIsNone(closed["real_exchange_order_id"])
        self.assertFalse(closed["outcome_evaluated"])
        self.assertTrue(
            json.loads(projection_latch.read_text(encoding="utf-8"))["reconciliation_required"]
        )

        # Test-only reconciliation: simulate an independently reviewed and
        # cleared projection latch, then verify the outstanding outcome.
        projection_latch.write_text(
            json.dumps(
                self._epoch_latch_payload(
                    context, reconciliation_required=False
                ),
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        reconciled_manager_cycle = namespace["_falcon_manage_paper_epoch_cycle"]()
        self.assertTrue(reconciled_manager_cycle["ok"], reconciled_manager_cycle)
        self.assertEqual(
            reconciled_manager_cycle["status"],
            "MANAGEMENT_CYCLE_COMPLETE",
            {
                "manager": reconciled_manager_cycle,
                "runtime_health": runtime_health,
                "epoch_state": paper_executor._falcon_paper_epoch_runtime_state(),
                "outcome_health": outcome_evaluator.outcome_evaluator_health(),
            },
        )
        epoch_positions = json.loads(paths["paper_positions"].read_text(encoding="utf-8"))
        closed = next(row for row in epoch_positions if row["trade_id"] == trade_id)
        self.assertTrue(closed["outcome_evaluated"])
        self.assertEqual(legacy_latch.read_bytes(), legacy_latch_text.encode("utf-8"))
        lifecycle_events = [
            json.loads(line)
            for line in paths["lifecycle_log"].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        close_events = [
            event
            for event in lifecycle_events
            if event.get("paper_event") == "PAPER_TRADE_CLOSED"
            and event.get("trade_id") == trade_id
        ]
        self.assertEqual(len(close_events), 1)
        self.assertEqual(close_events[0]["close_reason"], "STOP_HIT")
        self.assertEqual(close_events[0]["exit_price"], 99.0)
        self.assertEqual(close_events[0]["paper_epoch_id"], epoch_id)
        self.assertTrue(close_events[0].get("event_id"))
        final_health = paper_executor.paper_integrated_health()
        self.assertTrue(final_health["falcon_paper_epoch_lifecycle_log_ready"])
        self.assertEqual(final_health["falcon_paper_epoch_lifecycle_outbox_pending"], 0)
        self.assertEqual(shared_positions.read_bytes(), shared_positions_before)
        self.assertEqual(shared_seen.read_bytes(), shared_seen_before)
        self.assertTrue(paths["lifecycle_log"].is_file())
        self.assertTrue(paths["outcome_log"].is_file())

    def test_lifecycle_quarantines_legacy_falcon_but_keeps_other_bot_management(self):
        falcon_position = {
            "trade_id": "FALCON-LEGACY-1",
            "bot": "FALCON",
            "status": "OPEN",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "tp50_hit": False,
        }
        other_position = {
            "trade_id": "OTHER-BOT-1",
            "bot": "LOCAL-TEST",
            "status": "OPEN",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "tp50_hit": False,
        }
        self.positions_file.write_text(
            json.dumps([falcon_position, other_position], indent=2),
            encoding="utf-8",
        )
        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", self.root / "lifecycle.jsonl"),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            result = paper_lifecycle.update_paper_position_price(
                symbol="BTCUSDT", price=90.0, close=True, close_reason="TEST_CLOSE"
            )

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated_trade_ids"], ["OTHER-BOT-1"])
        self.assertEqual(result["quarantined_legacy_falcon_count"], 1)
        positions = json.loads(self.positions_file.read_text(encoding="utf-8"))
        self.assertEqual(positions[0], falcon_position)
        self.assertEqual(positions[1]["status"], "CLOSED")

    def test_lifecycle_exact_falcon_target_is_denied_without_rewriting_legacy_file(self):
        falcon_position = {
            "trade_id": "FALCON-LEGACY-EXACT",
            "bot": "FALCON",
            "status": "OPEN",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "tp50_hit": False,
        }
        original = json.dumps([falcon_position], indent=2) + "\n"
        self.positions_file.write_text(original, encoding="utf-8")
        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", self.root / "lifecycle.jsonl"),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            result = paper_lifecycle.update_paper_position_price(
                trade_id="FALCON-LEGACY-EXACT",
                price=90.0,
                close=True,
                close_reason="TEST_CLOSE",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["status"], "FALCON_PAPER_EPOCH_RUNTIME_INTEGRATION_INCOMPLETE"
        )
        self.assertEqual(self.positions_file.read_text(encoding="utf-8"), original)
        self.assertFalse((self.root / "lifecycle.jsonl").exists())

    def test_lifecycle_routes_active_epoch_falcon_to_separate_temp_files(self):
        falcon_legacy = {
            "trade_id": "FALCON-HISTORICAL-KEEP",
            "bot": "FALCON",
            "status": "OPEN",
            "symbol": "ETHUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "tp50_hit": False,
        }
        other_legacy = {
            "trade_id": "OTHER-BOT-KEEP",
            "bot": "LOCAL-TEST",
            "status": "OPEN",
            "symbol": "SOLUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "tp50_hit": False,
        }
        context, paths = self._ready_epoch("falcon-epoch-test")
        plan, pair = self._opening_proposal(context)
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        epoch_position, = json.loads(paths["paper_positions"].read_bytes())
        legacy_original = json.dumps([falcon_legacy, other_legacy], indent=2) + "\n"
        self.positions_file.write_text(legacy_original, encoding="utf-8")
        epoch_positions_file = self.root / "epoch_positions.json"
        epoch_log_file = self.root / "epoch_lifecycle.jsonl"
        paths.update(paper_positions=epoch_positions_file, lifecycle_log=epoch_log_file)
        epoch_positions_file.write_text(
            json.dumps([epoch_position], indent=2) + "\n", encoding="utf-8"
        )
        epoch_log_file.write_text("", encoding="utf-8")

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                return {
                    "paper_positions": epoch_positions_file,
                    "lifecycle_log": epoch_log_file,
                }[name]

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context", return_value=(EpochContext(), None)),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", self.root / "legacy_lifecycle.jsonl"),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", True),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            receipt = paper_executor._read_receipt(context)
            altered = dict(receipt, marker=dict(receipt["marker"], symbol="OTHER"))
            paper_executor._save_receipt(context, altered)
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            denied = paper_lifecycle.update_paper_position_price(
                trade_id=epoch_position["trade_id"], price=111.0,
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["status"], "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
            paper_executor._save_receipt(context, receipt)
            result = paper_lifecycle.update_paper_position_price(
                trade_id=epoch_position["trade_id"],
                price=111.0,
            )

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated_trade_ids"], [epoch_position["trade_id"]])
        self.assertEqual(self.positions_file.read_text(encoding="utf-8"), legacy_original)
        epoch_after = json.loads(epoch_positions_file.read_text(encoding="utf-8"))
        self.assertTrue(epoch_after[0]["tp50_hit"])
        self.assertTrue(epoch_after[0]["breakeven"])
        self.assertFalse((self.root / "legacy_lifecycle.jsonl").exists())
        epoch_events = [
            json.loads(line) for line in epoch_log_file.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            {event["trade_id"] for event in epoch_events}, {epoch_position["trade_id"]}
        )

        persisted_epoch_position = json.loads(
            epoch_positions_file.read_text(encoding="utf-8")
        )[0]
        persisted_epoch_position["paper_epoch_id"] = "another-epoch"
        epoch_positions_file.write_text(
            json.dumps([persisted_epoch_position], indent=2) + "\n",
            encoding="utf-8",
        )
        mismatched_epoch_original = epoch_positions_file.read_text(encoding="utf-8")
        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                paper_lifecycle,
                "_load_falcon_paper_epoch_context",
                return_value=(EpochContext(), None),
            ),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            denied = paper_lifecycle.update_paper_position_price(
                trade_id=epoch_position["trade_id"],
                price=112.0,
            )
        self.assertFalse(denied["ok"])
        self.assertEqual(
            denied["status"], "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID"
        )
        self.assertEqual(
            epoch_positions_file.read_text(encoding="utf-8"), mismatched_epoch_original
        )

    def test_lifecycle_epoch_health_and_position_read_use_isolated_store(self):
        legacy_positions = [
            {"trade_id": "FALCON-OLD", "bot": "FALCON", "status": "OPEN"},
            {"trade_id": "DONKEY-1", "bot": "DONKEY", "status": "OPEN"},
            {"trade_id": "DONKEY-2", "bot": "DONKEY", "status": "CLOSED"},
        ]
        epoch_positions = [
            {
                **self._position("FALCON", "health", epoch_id="falcon-epoch-test"),
                "trade_id": "FALCON-EPOCH-1",
                "bot": "FALCON",
                "mode": "PAPER",
                "paper_epoch_id": "falcon-epoch-test",
                "status": "OPEN",
            },
        ]
        epoch_positions[0]["simulated_disaster_stop"] = paper_executor.build_epoch_disaster_stop(epoch_positions[0])
        epoch_positions_file = self.root / "epoch_positions.json"

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                if name == "paper_positions":
                    return epoch_positions_file
                raise AssertionError(name)

        def read_positions(path):
            if Path(path) == self.positions_file:
                return legacy_positions, "PAPER_STATE_FILES_PRESENT"
            if Path(path) == epoch_positions_file:
                return epoch_positions, "PAPER_STATE_FILES_PRESENT"
            raise AssertionError(path)

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context", return_value=(EpochContext(), None)),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "read_paper_positions_state", side_effect=read_positions),
            mock.patch.object(paper_lifecycle, "paper_file_exists", return_value=True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            health = paper_lifecycle.paper_lifecycle_health()
            listed = paper_lifecycle.get_paper_lifecycle_positions()
            epoch_positions[0]["mode"] = "LIVE"
            invalid_health = paper_lifecycle.paper_lifecycle_health()
            invalid_listed = paper_lifecycle.get_paper_lifecycle_positions()
            epoch_positions[0]["mode"] = "PAPER"
            epoch_positions[0]["paper_epoch_id"] = "another-epoch"
            mismatched_epoch_health = paper_lifecycle.paper_lifecycle_health()
            mismatched_epoch_listed = paper_lifecycle.get_paper_lifecycle_positions()

        self.assertTrue(health["ok"], health)
        self.assertTrue(health["falcon_paper_epoch_routing_ready"])
        self.assertEqual(health["open_positions"], 2)
        self.assertEqual(health["total_positions"], 3)
        self.assertEqual(health["quarantined_legacy_falcon_open_positions"], 1)
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(
            {position["trade_id"] for position in listed["positions"]},
            {"DONKEY-1", "DONKEY-2", "FALCON-EPOCH-1"},
        )
        self.assertFalse(invalid_health["falcon_paper_epoch_routing_ready"])
        self.assertEqual(
            invalid_health["falcon_paper_epoch_routing_status"],
            "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
        )
        self.assertFalse(invalid_listed["ok"])
        self.assertEqual(
            invalid_listed["status"], "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID"
        )
        self.assertFalse(mismatched_epoch_health["falcon_paper_epoch_routing_ready"])
        self.assertEqual(
            mismatched_epoch_health["falcon_paper_epoch_routing_status"],
            "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
        )
        self.assertFalse(mismatched_epoch_listed["ok"])
        self.assertEqual(
            mismatched_epoch_listed["status"],
            "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID",
        )

    def test_lifecycle_epoch_log_read_excludes_legacy_falcon_events(self):
        legacy_log = self.root / "legacy_lifecycle.jsonl"
        epoch_log = self.root / "epoch_lifecycle.jsonl"
        legacy_log.write_text(
            json.dumps({"bot": "FALCON", "mode": "PAPER", "trade_id": "FALCON-OLD", "epoch": 1})
            + "\n"
            + json.dumps({"bot": "DONKEY", "mode": "PAPER", "trade_id": "DONKEY-1", "epoch": 2})
            + "\n",
            encoding="utf-8",
        )
        epoch_log.write_text(
            json.dumps({
                "bot": "FALCON",
                "mode": "PAPER",
                "paper_epoch_id": "falcon-epoch-test",
                "trade_id": "FALCON-EPOCH-1",
                "epoch": 3,
            })
            + "\n",
            encoding="utf-8",
        )

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                if name == "lifecycle_log":
                    return epoch_log
                raise AssertionError(name)

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context", return_value=(EpochContext(), None)),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", legacy_log),
            mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            result = paper_lifecycle.read_paper_lifecycle_log(limit=10)
            epoch_log.write_text(
                json.dumps({
                    "bot": "FALCON",
                    "mode": "PAPER",
                    "execution_mode": "LIVE",
                    "paper_epoch_id": "falcon-epoch-test",
                    "trade_id": "CONFLICTING-MODE",
                    "epoch": 4,
                })
                + "\n",
                encoding="utf-8",
            )
            conflicting_mode_result = paper_lifecycle.read_paper_lifecycle_log(limit=10)
            epoch_log.write_text(
                json.dumps({"bot": "FALCON", "mode": "LIVE", "trade_id": "BAD", "epoch": 4})
                + "\n",
                encoding="utf-8",
            )
            invalid_result = paper_lifecycle.read_paper_lifecycle_log(limit=10)
            epoch_log.write_text(
                json.dumps({
                    "bot": "FALCON",
                    "mode": "PAPER",
                    "paper_epoch_id": "another-epoch",
                    "trade_id": "OTHER-EPOCH",
                    "epoch": 5,
                })
                + "\n",
                encoding="utf-8",
            )
            mismatched_epoch_result = paper_lifecycle.read_paper_lifecycle_log(limit=10)

        self.assertTrue(result["ok"], result)
        self.assertEqual(
            {event["trade_id"] for event in result["items"]},
            {"DONKEY-1", "FALCON-EPOCH-1"},
        )
        self.assertTrue(result["quarantined_legacy_falcon_events_excluded"])
        self.assertFalse(conflicting_mode_result["ok"])
        self.assertEqual(
            conflicting_mode_result["status"],
            "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_INVALID",
        )
        self.assertFalse(invalid_result["ok"])
        self.assertEqual(
            invalid_result["status"], "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_INVALID"
        )
        self.assertFalse(mismatched_epoch_result["ok"])
        self.assertEqual(
            mismatched_epoch_result["status"],
            "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_INVALID",
        )

    def test_lifecycle_epoch_log_read_is_bounded_and_fails_closed(self):
        legacy_log = self.root / "legacy_lifecycle.jsonl"
        epoch_log = self.root / "epoch_lifecycle.jsonl"
        legacy_log.write_text("{}\n", encoding="utf-8")
        epoch_log.write_text("{}\n", encoding="utf-8")

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                if name == "lifecycle_log":
                    return epoch_log
                raise AssertionError(name)

        original_read = paper_lifecycle.read_paper_text
        bounded_paths = []

        def oversized_read(path, **kwargs):
            bounded_paths.append(Path(path))
            assert kwargs.get("max_bytes") == 16 * 1024 * 1024
            if Path(path) == epoch_log:
                raise OSError("PAPER_FILE_SIZE_LIMIT_EXCEEDED")
            return original_read(path, **kwargs)

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                paper_lifecycle,
                "_load_falcon_paper_epoch_context",
                return_value=(EpochContext(), None),
            ),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_LOG_FILE", legacy_log),
            mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
            mock.patch.object(
                paper_lifecycle, "paper_data_mount_verified", return_value=True
            ),
            mock.patch.object(paper_lifecycle, "read_paper_text", side_effect=oversized_read),
        ):
            result = paper_lifecycle.read_paper_lifecycle_log(limit=10)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["status"], "FALCON_PAPER_EPOCH_LIFECYCLE_LOG_INVALID"
        )
        self.assertEqual(bounded_paths, [legacy_log, epoch_log])

    def test_outcome_evaluator_does_not_rewrite_quarantined_falcon_history(self):
        original = (
            '[\n  {"trade_id":"FALCON-CLOSED-LEGACY", "bot":"FALCON", '
            '"status":"CLOSED", "pnl_pct":1.0, "r_result":1.0}\n]\n'
        )
        self.positions_file.write_text(original, encoding="utf-8")
        stats_file = self.root / "outcome_stats.json"
        outcome_log = self.root / "outcome.jsonl"
        epoch_positions_file = self.root / "epoch_positions.json"
        epoch_positions_file.write_text("[]\n", encoding="utf-8")
        context, paths = self._configure_epoch_fixture("falcon-epoch-test")
        paths["paper_positions"] = epoch_positions_file
        paths["paper_seen"].write_text("{}", encoding="utf-8")
        (self.root / "epoch_outcome_stats.json").write_text(json.dumps({
            "falcon_paper_epoch_id": context.epoch_id, "evaluated_closed_executions": [],
        }), encoding="utf-8")
        (self.root / "epoch_outcome.jsonl").touch()
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                return {
                    "paper_positions": epoch_positions_file,
                    "outcome_stats": self.root / "epoch_outcome_stats.json",
                    "outcome_log": self.root / "epoch_outcome.jsonl",
                }[name]

        with (
            mock.patch.dict(
                outcome_evaluator.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                outcome_evaluator,
                "load_configured_active_falcon_paper_epoch_context",
                return_value=EpochContext(),
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", stats_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", outcome_log),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
            mock.patch.object(outcome_evaluator, "paper_data_mount_verified", return_value=True),
            mock.patch.object(
                outcome_evaluator, "_write_json",
                side_effect=AssertionError("quarantined history must not be rewritten"),
            ) as write_json,
        ):
            result = outcome_evaluator.evaluate_closed_paper_trades()

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["evaluated_count"], 0)
        self.assertEqual(result["quarantined_legacy_falcon_count"], 1)
        write_json.assert_not_called()
        self.assertEqual(self.positions_file.read_text(encoding="utf-8"), original)
        self.assertFalse(stats_file.exists())
        self.assertFalse(outcome_log.exists())

    def test_outcome_evaluator_routes_falcon_epoch_to_separate_temp_ledgers(self):
        def closed_position(bot, trade_id):
            return {
                "trade_id": trade_id,
                "status": "CLOSED",
                "mode": "PAPER",
                "bot": bot,
                "setup": "OFFLINE_TEST",
                "symbol": "XRPUSDT",
                "side": "LONG",
                "entry": 1.0,
                "exit_price": 1.01,
                "pnl_pct": 1.0,
                "r_result": 0.5,
                "opened_at": "08/12/2026 01:00:00",
                "closed_at": "08/12/2026 01:01:00",
                "qty": 10,
            }

        legacy_positions = [
            closed_position("FALCON", "FALCON-LEGACY-CLOSED"),
            closed_position("DONKEY", "DONKEY-CLOSED-1"),
        ]
        context, paths = self._ready_epoch("falcon-epoch-test")
        plan, pair = self._opening_proposal(context, entry=1.0, stop=0.98, symbol="XRPUSDT", setup="OFFLINE_TEST")
        self.assertTrue(paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)["ok"])
        _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
        opening = paths["paper_log"].read_bytes()
        paths["paper_log"].write_bytes(b"")
        epoch_positions = json.loads(paths["paper_positions"].read_bytes())
        position, = epoch_positions
        before_close = dict(position)
        position.update(status="CLOSED", exit_price=1.01, last_price=1.01, pnl_pct=1.0,
                        r_result=0.5, closed_at="08/12/2026 01:01:00",
                        closed_epoch=1796691660.0, close_reason="MANUAL_CLOSE")
        event = paper_lifecycle._build_lifecycle_event("PAPER_TRADE_CLOSED", position, before_close, 1.01)
        event["event_id"] = "outcome-routing-test"
        paths["lifecycle_log"].write_text(json.dumps(event) + "\n", encoding="utf-8")
        legacy_original = json.dumps(legacy_positions, indent=2) + "\n"
        self.positions_file.write_text(legacy_original, encoding="utf-8")
        epoch_positions_file = self.root / "epoch_positions.json"
        paths["paper_positions"] = epoch_positions_file
        epoch_positions_file.write_text(
            json.dumps(epoch_positions, indent=2) + "\n", encoding="utf-8"
        )
        epoch_stats_file = self.root / "epoch_outcome_stats.json"
        epoch_stats_file.write_text(json.dumps({
            "falcon_paper_epoch_id": context.epoch_id, "evaluated_closed_executions": [],
        }), encoding="utf-8")
        epoch_log_file = self.root / "epoch_outcome.jsonl"
        epoch_log_file.write_text("", encoding="utf-8")
        legacy_stats_file = self.root / "legacy_outcome_stats.json"
        legacy_log_file = self.root / "legacy_outcome.jsonl"

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                return {
                    "paper_positions": epoch_positions_file,
                    "outcome_stats": epoch_stats_file,
                    "outcome_log": epoch_log_file,
                }[name]

        with (
            mock.patch.dict(
                outcome_evaluator.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                outcome_evaluator,
                "load_configured_active_falcon_paper_epoch_context",
                return_value=EpochContext(),
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", legacy_stats_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", legacy_log_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
            mock.patch.object(outcome_evaluator, "paper_data_mount_verified", return_value=True),
        ):
            for defect in ("missing-opening", "altered-exit", "altered-receipt"):
                with self.subTest(defect=defect):
                    if defect == "altered-exit":
                        paths["paper_log"].write_bytes(opening)
                        paths["lifecycle_log"].write_text(
                            json.dumps(dict(event, exit_price=123.0)) + "\n", encoding="utf-8"
                        )
                    if defect == "altered-receipt":
                        paths["lifecycle_log"].write_text(json.dumps(event) + "\n", encoding="utf-8")
                        corrupted = json.loads(json.dumps(epoch_positions))
                        corrupted[0]["simulated_disaster_stop"]["quantity"] = True
                        epoch_positions_file.write_text(json.dumps(corrupted), encoding="utf-8")
                    before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
                    denied = outcome_evaluator.evaluate_closed_paper_trades()
                    self.assertFalse(denied["ok"], denied)
                    self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
            epoch_positions_file.write_text(json.dumps(epoch_positions), encoding="utf-8")
            receipt = paper_executor._read_receipt(context)
            altered = dict(receipt, signal=dict(receipt["signal"], paper_executor_trade_id="other"))
            paper_executor._save_receipt(context, altered)
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            denied = outcome_evaluator.evaluate_closed_paper_trades()
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["epoch_result"]["status"], "FALCON_PAPER_EPOCH_OPENING_UNCONFIRMED")
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
            paper_executor._save_receipt(context, receipt)
            result = outcome_evaluator.evaluate_closed_paper_trades()

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["evaluated_count"], 2)
        self.assertEqual(
            {item["trade_id"] for item in result["evaluated"]},
            {position["trade_id"], "DONKEY-CLOSED-1"},
        )
        legacy_after = json.loads(self.positions_file.read_text(encoding="utf-8"))
        self.assertFalse(legacy_after[0].get("outcome_evaluated", False))
        self.assertTrue(legacy_after[1]["outcome_evaluated"])
        epoch_after = json.loads(epoch_positions_file.read_text(encoding="utf-8"))
        self.assertTrue(epoch_after[0]["outcome_evaluated"])
        self.assertTrue(epoch_stats_file.is_file())
        self.assertTrue(legacy_stats_file.is_file())
        epoch_events = [
            json.loads(line) for line in epoch_log_file.read_text(encoding="utf-8").splitlines()
        ]
        legacy_events = [
            json.loads(line) for line in legacy_log_file.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            {event["outcome"]["trade_id"] for event in epoch_events},
            {position["trade_id"]},
        )
        self.assertEqual(
            {event["outcome"]["trade_id"] for event in legacy_events},
            {"DONKEY-CLOSED-1"},
        )
        with (
            mock.patch.dict(
                outcome_evaluator.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                outcome_evaluator,
                "load_configured_active_falcon_paper_epoch_context",
                return_value=EpochContext(),
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", legacy_stats_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", legacy_log_file),
            mock.patch.object(outcome_evaluator, "paper_data_mount_verified", return_value=True),
        ):
            health = outcome_evaluator.outcome_evaluator_health()
            stats_result = outcome_evaluator.get_outcome_stats()
            log_result = outcome_evaluator.read_outcome_log(limit=10)

        self.assertTrue(health["ok"], health)
        self.assertTrue(health["falcon_paper_epoch_routing_ready"])
        self.assertEqual(health["closed_positions"], 2)
        self.assertEqual(health["pending_evaluation"], 0)
        self.assertTrue(stats_result["ok"], stats_result)
        self.assertEqual(
            stats_result["stats"]["falcon_paper_epoch"]["global"]["trades"], 1
        )
        self.assertEqual(stats_result["stats"]["global"]["trades"], 1)
        self.assertTrue(log_result["ok"], log_result)
        self.assertEqual(
            {event["outcome"]["trade_id"] for event in log_result["items"]},
            {"DONKEY-CLOSED-1", position["trade_id"]},
        )

    def test_outcome_evaluator_blocks_mixed_mode_epoch_without_any_writes(self):
        legacy_original = json.dumps(
            [{"trade_id": "DONKEY-CLOSED", "bot": "DONKEY", "mode": "PAPER", "status": "CLOSED"}],
            indent=2,
        ) + "\n"
        epoch_original = json.dumps(
            [{"trade_id": "FALCON-BAD", "bot": "FALCON", "mode": "LIVE", "status": "CLOSED"}],
            indent=2,
        ) + "\n"
        self.positions_file.write_text(legacy_original, encoding="utf-8")
        epoch_positions_file = self.root / "epoch_positions.json"
        epoch_positions_file.write_text(epoch_original, encoding="utf-8")
        legacy_stats_file = self.root / "legacy_stats.json"
        legacy_log_file = self.root / "legacy_log.jsonl"
        epoch_stats_file = self.root / "epoch_stats.json"
        epoch_log_file = self.root / "epoch_log.jsonl"

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                return {
                    "paper_positions": epoch_positions_file,
                    "outcome_stats": epoch_stats_file,
                    "outcome_log": epoch_log_file,
                }[name]

        with (
            mock.patch.dict(
                outcome_evaluator.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                outcome_evaluator,
                "load_configured_active_falcon_paper_epoch_context",
                return_value=EpochContext(),
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", legacy_stats_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", legacy_log_file),
            mock.patch.object(outcome_evaluator, "paper_data_mount_verified", return_value=True),
        ):
            result = outcome_evaluator.evaluate_closed_paper_trades()

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID")
        self.assertEqual(self.positions_file.read_text(encoding="utf-8"), legacy_original)
        self.assertEqual(epoch_positions_file.read_text(encoding="utf-8"), epoch_original)
        for path in (legacy_stats_file, legacy_log_file, epoch_stats_file, epoch_log_file):
            self.assertFalse(path.exists(), path)

    def test_outcome_evaluator_rejects_wrong_epoch_id_without_writes(self):
        self.positions_file.write_text("[]\n", encoding="utf-8")
        epoch_positions_file = self.root / "epoch_positions.json"
        epoch_original = json.dumps(
            [{
                "trade_id": "FALCON-OTHER-EPOCH",
                "bot": "FALCON",
                "mode": "PAPER",
                "status": "CLOSED",
                "paper_epoch_id": "another-epoch",
                "entry": 100.0,
                "exit_price": 101.0,
            }],
            indent=2,
        ) + "\n"
        epoch_positions_file.write_text(epoch_original, encoding="utf-8")
        epoch_stats_file = self.root / "epoch_stats.json"
        epoch_log_file = self.root / "epoch_log.jsonl"
        legacy_stats_file = self.root / "legacy_stats.json"
        legacy_log_file = self.root / "legacy_log.jsonl"

        class EpochContext:
            epoch_id = "falcon-epoch-test"

            @staticmethod
            def state_path(name):
                return {
                    "paper_positions": epoch_positions_file,
                    "outcome_stats": epoch_stats_file,
                    "outcome_log": epoch_log_file,
                }[name]

        with (
            mock.patch.dict(
                outcome_evaluator.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-test",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                outcome_evaluator,
                "load_configured_active_falcon_paper_epoch_context",
                return_value=EpochContext(),
            ),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_STATS_FILE", legacy_stats_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_LOG_FILE", legacy_log_file),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
            mock.patch.object(outcome_evaluator, "paper_data_mount_verified", return_value=True),
        ):
            health = outcome_evaluator.outcome_evaluator_health()
            result = outcome_evaluator.evaluate_closed_paper_trades()

        self.assertFalse(health["falcon_paper_epoch_routing_ready"])
        self.assertEqual(
            health["falcon_paper_epoch_routing_status"],
            "FALCON_PAPER_EPOCH_STATE_INVALID",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["status"], "FALCON_PAPER_EPOCH_STATE_OWNERSHIP_INVALID"
        )
        self.assertEqual(epoch_positions_file.read_text(encoding="utf-8"), epoch_original)
        for path in (epoch_stats_file, epoch_log_file, legacy_stats_file, legacy_log_file):
            self.assertFalse(path.exists(), path)

    def test_integrated_paper_executor_enforces_aggregate_open_position_cap(self):
        self._initialize_state()
        with mock.patch.dict(
            paper_executor.os.environ,
            {"CENTRAL_PAPER_MAX_OPEN_POSITIONS": "1"},
            clear=False,
        ):
            first = paper_executor.execute_paper_from_engine(
                {"plan": self._plan("paper-cap-first")}
            )
            second = paper_executor.execute_paper_from_engine(
                {"plan": self._plan("paper-cap-second")}
            )

        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(
            second["payload"]["status"], "PAPER_MAX_OPEN_POSITIONS_REACHED"
        )
        self.assertEqual(second["payload"]["open_positions"], 1)
        self.assertEqual(second["payload"]["max_open_positions"], 1)
        self.assertEqual(len(self._positions()), 1)
        self.assertEqual(self._positions()[0]["idempotency_key"], "paper-cap-first")
        self.assertFalse(second["payload"]["exchange_executor_called"])

    def test_invalid_paper_position_cap_fails_closed_without_state_write(self):
        self._initialize_state()
        with mock.patch.dict(
            paper_executor.os.environ,
            {"CENTRAL_PAPER_MAX_OPEN_POSITIONS": "-1"},
            clear=False,
        ):
            result = paper_executor.execute_paper_from_engine(
                {"plan": self._plan("paper-invalid-cap")}
            )

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"], "PAPER_POSITION_LIMIT_CONFIG_INVALID"
        )
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})

    def test_falcon_reconciliation_latch_blocks_integrated_entry(self):
        self._initialize_state()
        latch_file = self.root / "falcon_paper_persistence_reconciliation.json"
        latch_file.write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
                    "reconciliation_required": True,
                    "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
                }
            ),
            encoding="utf-8",
        )
        plan = self._plan("paper-falcon-latched")
        plan["payload"]["bot"] = "FALCON"
        original_gate = paper_executor._falcon_paper_reconciliation_gate

        def assert_gate_runs_inside_shared_lock():
            self.assertTrue(paper_state_storage.PAPER_STATE_LOCK._is_owned())
            return original_gate()

        with mock.patch.object(
            paper_executor,
            "FALCON_PAPER_RECONCILIATION_LATCH_FILE",
            latch_file,
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            side_effect=assert_gate_runs_inside_shared_lock,
        ):
            result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"], "FALCON_PAPER_RECONCILIATION_REQUIRED"
        )
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})
        self.assertFalse(self.log_file.exists())

    def test_falcon_integrated_entry_is_allowed_when_latch_is_absent(self):
        self._initialize_state()
        latch_file = self.root / "falcon_paper_persistence_reconciliation.json"
        plan = self._plan("paper-falcon-no-latch")
        plan["payload"]["bot"] = "FALCON"

        with mock.patch.object(
            paper_executor,
            "FALCON_PAPER_RECONCILIATION_LATCH_FILE",
            latch_file,
        ):
            result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertTrue(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_OPENED")
        self.assertEqual(len(self._positions()), 1)

    def test_falcon_in_memory_reconciliation_latch_blocks_integrated_entry(self):
        self._initialize_state()
        latch_file = self.root / "falcon_paper_persistence_reconciliation.json"
        plan = self._plan("paper-falcon-in-memory-latch")
        plan["payload"]["bot"] = "FALCON"
        falcon_module = mock.Mock()
        falcon_module.HEALTH = {
            "falcon_paper_persistence_reconciliation_required": True
        }
        runtime_main = mock.Mock()
        runtime_main.LOADED_BOTS = {"FALCON": falcon_module}

        with mock.patch.object(
            paper_executor,
            "FALCON_PAPER_RECONCILIATION_LATCH_FILE",
            latch_file,
        ), mock.patch.dict(sys.modules, {"main": runtime_main}):
            result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY",
        )
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})

    def test_invalid_falcon_reconciliation_latch_fails_closed(self):
        self._initialize_state()
        latch_file = self.root / "falcon_paper_persistence_reconciliation.json"
        latch_file.write_text("{}", encoding="utf-8")
        plan = self._plan("paper-falcon-invalid-latch")
        plan["payload"]["bot"] = "FALCON"

        with mock.patch.object(
            paper_executor,
            "FALCON_PAPER_RECONCILIATION_LATCH_FILE",
            latch_file,
        ):
            result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "FALCON_PAPER_RECONCILIATION_LATCH_INVALID",
        )
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})

    def test_missing_zero_or_negative_quantity_is_rejected(self):
        for value in (None, 0, -1):
            with self.subTest(requested_qty=value):
                plan = self._plan(f"paper-invalid-qty-{value}")
                plan["requested_qty"] = value
                validation = paper_executor.validate_paper_plan(plan)

                self.assertFalse(validation["ok"])
                self.assertIn(
                    "requested_qty ausente ou não positivo", validation["errors"]
                )

    def test_missing_seen_cache_blocks_new_key_but_recovers_existing_key(self):
        position = {
            "idempotency_key": "paper-existing-key",
            "trade_id": "paper-existing-trade",
            "status": "OPEN",
            "mode": "PAPER",
            "opened_at": "2026-11-10 12:00:00",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry": 100.0,
            "sl_initial": 95.0,
            "sl_current": 95.0,
            "tp50": 110.0,
            "exchange_executor_called": False,
            "real_exchange_order_id": None,
        }
        self.positions_file.write_text(json.dumps([position]), encoding="utf-8")

        duplicate = paper_executor.execute_paper_from_engine({
            "plan": self._plan("paper-existing-key")
        })
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
        self.assertTrue(json.loads(self.seen_file.read_text(encoding="utf-8"))[
            "paper-existing-key"]["recovered_from_position_ledger"]
        )

        self.seen_file.unlink()
        new_key = paper_executor.execute_paper_from_engine({
            "plan": self._plan("paper-new-key")
        })
        self.assertFalse(new_key["ok"])
        self.assertEqual(new_key["payload"]["status"], "PAPER_STATE_UNINITIALIZED")
        self.assertEqual(new_key["payload"]["errors"], ["PAPER_IDEMPOTENCY_STATE_MISSING"])
        self.assertEqual(len(self._positions()), 1)
        self.assertFalse(self.seen_file.exists())

    def test_position_ledger_blocks_retry_when_seen_write_failed(self):
        self._initialize_state()
        original_write = paper_executor._write_json
        failed_seen_write = False

        def fail_seen_once(path, payload):
            nonlocal failed_seen_write
            if Path(path) == self.seen_file and not failed_seen_write:
                failed_seen_write = True
                return False
            return original_write(path, payload)

        with mock.patch.object(paper_executor, "_write_json", side_effect=fail_seen_once):
            first = paper_executor.execute_paper_from_engine({"plan": self._plan()})
            retry = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertTrue(first["ok"])
        self.assertIn("marcador de idempotência pendente", first["payload"]["warnings"][-1])
        self.assertFalse(retry["ok"])
        self.assertEqual(retry["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
        self.assertEqual(len(self._positions()), 1)
        seen = json.loads(self.seen_file.read_text(encoding="utf-8"))
        self.assertTrue(seen["paper-idempotency-test-v1"]["recovered_from_position_ledger"])

    def test_failed_position_write_does_not_consume_idempotency_key(self):
        self._initialize_state()
        original_write = paper_executor._write_json
        failed_position_write = False

        def fail_position_once(path, payload):
            nonlocal failed_position_write
            if Path(path) == self.positions_file and not failed_position_write:
                failed_position_write = True
                return False
            return original_write(path, payload)

        with mock.patch.object(paper_executor, "_write_json", side_effect=fail_position_once):
            first = paper_executor.execute_paper_from_engine({"plan": self._plan()})
            retry = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(first["ok"])
        self.assertEqual(first["payload"]["status"], "PAPER_STATE_PERSISTENCE_FAILED")
        self.assertTrue(retry["ok"])
        self.assertEqual(len(self._positions()), 1)

    def test_concurrent_same_idempotency_key_opens_one_paper_position(self):
        self._initialize_state()
        barrier = threading.Barrier(8)

        def execute(_index):
            barrier.wait(timeout=3)
            return paper_executor.execute_paper_from_engine({"plan": self._plan("paper-concurrent-v1")})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(execute, range(8)))

        self.assertEqual(sum(bool(result["ok"]) for result in results), 1)
        self.assertEqual(sum(result["payload"]["status"] == "PAPER_DUPLICATE_BLOCKED" for result in results), 7)
        self.assertEqual(len(self._positions()), 1)

    def test_corrupt_position_state_fails_closed(self):
        self.seen_file.write_text("{}", encoding="utf-8")
        self.positions_file.write_text("{invalid", encoding="utf-8")

        result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")
        self.assertEqual(self.positions_file.read_text(encoding="utf-8"), "{invalid")
        self.assertEqual(self.seen_file.read_text(encoding="utf-8"), "{}")

    def test_position_without_idempotency_identity_fails_closed(self):
        self.seen_file.write_text("{}", encoding="utf-8")
        self.positions_file.write_text(json.dumps([{"status": "OPEN"}]), encoding="utf-8")

        result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")
        self.assertEqual(json.loads(self.positions_file.read_text(encoding="utf-8")), [{"status": "OPEN"}])

    def test_unknown_position_status_fails_closed_in_health_and_execution(self):
        self._initialize_state()
        opened = paper_executor.execute_paper_from_engine({"plan": self._plan("paper-status-v1")})
        self.assertTrue(opened["ok"])
        positions = self._positions()
        positions[0]["status"] = "UNKNOWN"
        self.positions_file.write_text(json.dumps(positions), encoding="utf-8")

        health = paper_executor.paper_integrated_health()
        result = paper_executor.execute_paper_from_engine({"plan": self._plan("paper-next-v1")})

        self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_INVALID")
        self.assertIsNone(health["open_positions"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")
        self.assertEqual(len(self._positions()), 1)

    def test_noncanonical_persisted_idempotency_key_fails_closed(self):
        self._initialize_state()
        opened = paper_executor.execute_paper_from_engine({"plan": self._plan("paper-key-v1")})
        self.assertTrue(opened["ok"])
        positions = self._positions()
        positions[0]["idempotency_key"] = " paper-key-v1 "
        self.positions_file.write_text(json.dumps(positions), encoding="utf-8")

        result = paper_executor.execute_paper_from_engine({"plan": self._plan("paper-next-v1")})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")

    def test_non_finite_persisted_entry_or_stop_fails_closed(self):
        for field in ("entry", "sl_initial", "sl_current"):
            with self.subTest(field=field):
                self._initialize_state()
                opened = paper_executor.execute_paper_from_engine({"plan": self._plan(f"paper-ledger-{field}")})
                self.assertTrue(opened["ok"])
                positions = self._positions()
                positions[0][field] = float("nan")
                self.positions_file.write_text(json.dumps(positions), encoding="utf-8")

                health = paper_executor.paper_integrated_health()
                result = paper_executor.execute_paper_from_engine({"plan": self._plan(f"paper-next-{field}")})

                self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_INVALID")
                self.assertIsNone(health["open_positions"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["payload"]["status"], "PAPER_STATE_INVALID")
                self.assertEqual(len(self._positions()), 1)

    def test_non_finite_entry_and_stop_are_rejected(self):
        for field in ("entry", "sl"):
            for value in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(field=field, value=value):
                    plan = self._plan(f"paper-nonfinite-{field}")
                    plan["payload"][field] = value
                    validation = paper_executor.validate_paper_plan(plan)
                    self.assertFalse(validation["ok"])
                    self.assertIsNone(validation["normalized"][field])

    def test_safe_float_uses_default_for_non_finite_values(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertEqual(paper_executor._safe_float(value, 0.0), 0.0)

    def test_non_string_idempotency_key_is_rejected_before_state_access(self):
        plan = self._plan()
        plan["idempotency_key"] = {"not": "hashable"}

        result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_INVALID_PLAN")
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())

    def test_low_persistent_disk_blocks_integrated_paper_without_writing_state_or_log(self):
        with mock.patch.object(
            paper_executor,
            "_paper_persistence_guard",
            return_value={
                "allowed": False,
                "status": "PAPER_PERSISTENCE_BLOCKED",
                "free_bytes": 63 * 1024 * 1024,
                "minimum_free_bytes": paper_executor.PAPER_MIN_FREE_DISK_BYTES,
                "error_type": None,
            },
        ):
            result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_PERSISTENCE_BLOCKED")
        self.assertEqual(result["payload"]["persistence"]["free_bytes"], 63 * 1024 * 1024)
        self.assertFalse(result["payload"]["exchange_executor_called"])
        self.assertFalse(self.positions_file.exists())
        self.assertFalse(self.seen_file.exists())
        self.assertFalse(self.log_file.exists())

    def test_disk_drop_before_position_write_blocks_without_committing_position(self):
        self._initialize_state()
        ready = {
            "allowed": True,
            "status": "PAPER_PERSISTENCE_READY",
            "free_bytes": 512 * 1024 * 1024,
            "minimum_free_bytes": paper_executor.PAPER_MIN_FREE_DISK_BYTES,
            "error_type": None,
        }
        low = {
            "allowed": False,
            "status": "PAPER_PERSISTENCE_BLOCKED",
            "free_bytes": 63 * 1024 * 1024,
            "minimum_free_bytes": paper_executor.PAPER_MIN_FREE_DISK_BYTES,
            "error_type": None,
        }
        with mock.patch.object(
            paper_executor,
            "_paper_persistence_guard",
            side_effect=[ready, low],
        ):
            result = paper_executor.execute_paper_from_engine({"plan": self._plan()})

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["status"], "PAPER_PERSISTENCE_BLOCKED")
        self.assertEqual(result["payload"]["persistence"]["free_bytes"], 63 * 1024 * 1024)
        self.assertEqual(self._positions(), [])
        self.assertEqual(json.loads(self.seen_file.read_text(encoding="utf-8")), {})
        self.assertFalse(self.log_file.exists())

    def test_persistent_disk_measurement_error_blocks_integrated_paper(self):
        self.patches[-1].stop()
        with mock.patch.object(
            paper_executor.shutil,
            "disk_usage",
            side_effect=OSError("disk unavailable"),
        ):
            result = paper_executor._paper_persistence_guard()

        self.assertFalse(result["allowed"])
        self.assertEqual(result["status"], "PAPER_PERSISTENCE_BLOCKED")
        self.assertIsNone(result["free_bytes"])
        self.assertEqual(result["error_type"], "OSError")

    def test_persistent_disk_measurement_accepts_space_at_minimum(self):
        self.patches[-1].stop()
        usage = type("Usage", (), {"free": paper_executor.PAPER_MIN_FREE_DISK_BYTES})()
        with mock.patch.object(paper_executor.shutil, "disk_usage", return_value=usage):
            result = paper_executor._paper_persistence_guard()

        self.assertTrue(result["allowed"])
        self.assertEqual(result["status"], "PAPER_PERSISTENCE_READY")
        self.assertEqual(result["free_bytes"], paper_executor.PAPER_MIN_FREE_DISK_BYTES)

    def test_atomic_state_write_fsyncs_file_replaces_then_syncs_directory(self):
        target = self.root / "durable.json"
        events = []
        original_fsync = paper_executor.os.fsync
        original_replace = paper_executor.os.replace

        def record_fsync(fd):
            events.append("file_fsync")
            return original_fsync(fd)

        def record_replace(source, destination):
            events.append("replace")
            return original_replace(source, destination)

        with (
            mock.patch.object(paper_executor.os, "fsync", side_effect=record_fsync),
            mock.patch.object(paper_executor.os, "replace", side_effect=record_replace),
            mock.patch.object(
                paper_state_storage,
                "_fsync_directory",
                side_effect=lambda _directory: events.append("directory_fsync"),
            ),
        ):
            persisted = paper_executor._write_json(target, {"value": "new"})

        self.assertTrue(persisted)
        self.assertEqual(events, ["file_fsync", "replace", "directory_fsync"])
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"value": "new"})
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_file_fsync_failure_preserves_existing_state(self):
        target = self.root / "durable.json"
        target.write_text('{"value":"old"}', encoding="utf-8")

        with mock.patch.object(paper_executor.os, "fsync", side_effect=OSError("fsync failed")):
            persisted = paper_executor._write_json(target, {"value": "new"})

        self.assertFalse(persisted)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"value": "old"})
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_directory_fsync_failure_reports_ambiguous_persistence(self):
        target = self.root / "durable.json"

        with mock.patch.object(
            paper_state_storage,
            "_fsync_directory",
            side_effect=OSError("directory fsync failed"),
        ):
            persisted = paper_executor._write_json(target, {"value": "new"})

        self.assertFalse(persisted)
        # Replace already occurred: caller must fail closed, and retries must
        # discover the committed idempotency key in the canonical ledger.
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"value": "new"})

    def test_directory_fsync_closes_directory_descriptor_after_failure(self):
        with (
            mock.patch.object(paper_state_storage.os, "name", "posix"),
            mock.patch.object(paper_state_storage.os, "open", return_value=37) as open_directory,
            mock.patch.object(paper_state_storage.os, "fsync", side_effect=OSError("sync failed")),
            mock.patch.object(paper_state_storage.os, "close") as close_directory,
        ):
            with self.assertRaises(OSError):
                paper_state_storage._fsync_directory(self.root)

        open_directory.assert_called_once_with(
            str(self.root),
            paper_state_storage.os.O_RDONLY | getattr(paper_state_storage.os, "O_DIRECTORY", 0),
        )
        close_directory.assert_called_once_with(37)

    def test_all_paper_position_writers_share_the_same_process_lock(self):
        self.assertIs(paper_executor._PAPER_EXECUTION_LOCK, paper_state_storage.PAPER_STATE_LOCK)
        self.assertIs(paper_lifecycle._PAPER_LIFECYCLE_LOCK, paper_state_storage.PAPER_STATE_LOCK)
        self.assertIs(outcome_evaluator.PAPER_STATE_LOCK, paper_state_storage.PAPER_STATE_LOCK)

    def test_lifecycle_update_waits_for_concurrent_paper_entry_and_closes_new_position(self):
        self._initialize_state()
        paper_lifecycle.PAPER_POSITIONS_FILE = self.positions_file
        paper_lifecycle.PAPER_LIFECYCLE_LOG_FILE = self.root / "lifecycle.jsonl"
        paper_lifecycle.PAPER_LIFECYCLE_HISTORY_ENABLED = False
        paper_lifecycle.PAPER_LIFECYCLE_ENABLED = True
        position_read = threading.Event()
        release_entry = threading.Event()
        lifecycle_requested_lock = threading.Event()
        original_read = paper_executor._read_state_json
        shared_lock = paper_state_storage.PAPER_STATE_LOCK

        def pause_after_positions_read(path, default, *, required=False):
            value = original_read(path, default, required=required)
            if Path(path) == self.positions_file:
                position_read.set()
                if not release_entry.wait(timeout=5):
                    raise TimeoutError("test did not release paper entry")
            return value

        class ObservedSharedLock:
            def __enter__(self):
                lifecycle_requested_lock.set()
                shared_lock.acquire()
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                shared_lock.release()

        with (
            mock.patch.object(paper_executor, "_read_state_json", side_effect=pause_after_positions_read),
            mock.patch.object(paper_lifecycle, "_PAPER_LIFECYCLE_LOCK", ObservedSharedLock()),
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                entry_future = pool.submit(
                    paper_executor.execute_paper_from_engine,
                    {"plan": self._plan("paper-cross-writer-v1")},
                )
                self.assertTrue(position_read.wait(timeout=3))
                lifecycle_future = pool.submit(
                    paper_lifecycle.update_paper_position_price,
                    symbol="BTCUSDT",
                    price=90.0,
                    close=True,
                    close_reason="TEST_CLOSE",
                )
                self.assertTrue(lifecycle_requested_lock.wait(timeout=3))
                release_entry.set()
                entry_result = entry_future.result(timeout=5)
                lifecycle_result = lifecycle_future.result(timeout=5)

        self.assertTrue(entry_result["ok"])
        self.assertTrue(lifecycle_result["ok"])
        positions = self._positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["status"], "CLOSED")

    def test_falcon_epoch_executor_rejects_plan_epoch_or_idempotency_mismatch(self):
        self._initialize_state()
        context, paths = self._configure_epoch_fixture("epoch-plan-mismatch")
        paths["paper_positions"].write_text("[]\n", encoding="utf-8")
        paths["paper_seen"].write_text("{}\n", encoding="utf-8")
        legacy_positions_before = self.positions_file.read_bytes()
        legacy_seen_before = self.seen_file.read_bytes()
        cases = (
            (
                "wrong payload epoch",
                "wrong-epoch",
                "FALCON-PAPER-EPOCH:wrong-epoch:signal-1",
            ),
            (
                "cross-epoch idempotency key",
                context.epoch_id,
                "FALCON-PAPER-EPOCH:another-epoch:signal-1",
            ),
        )
        for label, payload_epoch_id, idempotency_key in cases:
            with self.subTest(label=label):
                plan = self._plan(idempotency_key)
                plan["payload"].update(
                    {
                        "bot": "FALCON",
                        "ny_date": "2026-12-08",
                        "signal_id": "signal-1",
                        "paper_epoch_id": payload_epoch_id,
                        "execution_mode": "PAPER",
                    }
                )

                result = paper_executor.execute_paper_from_engine({"plan": plan})

                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["payload"]["status"],
                    "FALCON_PAPER_EPOCH_PLAN_IDENTITY_MISMATCH",
                )
        self.assertEqual(paths["paper_positions"].read_text(encoding="utf-8"), "[]\n")
        self.assertEqual(paths["paper_seen"].read_text(encoding="utf-8"), "{}\n")
        self.assertEqual(paths["paper_log"].read_text(encoding="utf-8"), "")
        self.assertEqual(self.positions_file.read_bytes(), legacy_positions_before)
        self.assertEqual(self.seen_file.read_bytes(), legacy_seen_before)

    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated(self):
        self._epoch_stop_round_trip(legacy_files_present=True)

    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated_missing_legacy(self):
        self._epoch_stop_round_trip(legacy_files_present=False)

    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated_trailing_gap(self):
        self._epoch_stop_round_trip(legacy_files_present=False, trailing_gap=True)

    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated_disaster_without_regular_stop(self):
        with mock.patch.object(paper_lifecycle, "_hit_stop", return_value=False):
            self._epoch_stop_round_trip(legacy_files_present=False)

    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated_disaster_short_threshold(self):
        with mock.patch.object(paper_lifecycle, "_hit_stop", return_value=False):
            self._epoch_stop_round_trip(legacy_files_present=True, short=True)

    @unittest.skipUnless(importlib.util.find_spec("ccxt"), "broker preview needs ccxt")
    def test_falcon_epoch_executor_simulated_stop_outcome_round_trip_isolated_disaster_preview(self):
        import broker

        def no_send(*args, **kwargs):
            self.fail("PAPER preview must not contact the exchange or attempt any order")

        with (
            mock.patch.object(broker, "EXECUTION_MODE", "PAPER"),
            mock.patch.object(broker, "ENABLE_REAL_TRADING", False),
            mock.patch.object(broker, "BROKER_DRY_RUN", True),
            mock.patch.object(broker, "BINGX_HEDGE_MODE_ENABLED", True),
            mock.patch.object(broker, "DISASTER_STOP_PRICE_BUFFER_PCT", 0.5),
            mock.patch.object(broker, "DISASTER_STOP_WORKING_TYPE", "MARK_PRICE"),
            mock.patch.object(broker, "exchange", no_send),
            mock.patch.object(broker, "place_market_order", no_send),
            mock.patch.object(broker, "create_disaster_stop_order", no_send),
            mock.patch.object(broker, "_create_order_with_reserved_attempt", no_send),
        ):
            self._epoch_stop_round_trip(legacy_files_present=False, preview_broker=broker)

    def _assert_disaster_preview(self, broker, position):
        # No exchange receipt exists in PAPER. Exercise the actual preview
        # builder and material checks against a synthetic copy only.
        fill = position["simulated_fill"]
        preview = broker.build_disaster_stop_close_position_preview(
            position["symbol"], position["side"], position["sl_initial"],
            client_tag="TEST-PAPER-PREVIEW-1", entry_price=fill["price"],
        )
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["mode"], "PREVIEW_ONLY_NO_ORDER_SENT")
        payload = preview["payload_preview"]
        self.assertEqual(payload["type"], "STOP_MARKET")
        self.assertEqual(payload["workingType"], "MARK_PRICE")
        self.assertIs(payload["closePosition"], True)
        self.assertAlmostEqual(payload["stopPrice"], 94.525)
        self.assertLess(payload["stopPrice"], position["sl_initial"])
        self.assertGreater(payload["stopPrice"], 94.0)

        def check(**changes):
            simulated = {**payload, "amount": fill["filled_quantity"], **changes}
            return broker._broker_material_disaster_stop_confirmation(
                simulated, expected_symbol=position["symbol"], expected_close_side="sell",
                expected_position_side="LONG", expected_amount=position["requested_qty"],
                expected_stop_price=94.525, entry_price=fill["price"],
            )

        self.assertTrue(check()["materially_valid"])
        for change in (
            {"side": "BUY"}, {"positionSide": "SHORT"}, {"stopPrice": 95.0},
            {"amount": fill["filled_quantity"] / 2}, {"symbol": "OTHER-USDT"},
        ):
            with self.subTest(change=change):
                self.assertFalse(check(**change)["materially_valid"])

    def _epoch_stop_round_trip(self, *, legacy_files_present, trailing_gap=False, preview_broker=None, short=False):
        """Exercise staged/active PAPER epoch through entry, stop, and outcome."""
        legacy_original = b"[]\n"
        if legacy_files_present:
            self.positions_file.write_bytes(legacy_original)
            self.seen_file.write_bytes(b"{}\n")

        def assert_legacy_untouched():
            if legacy_files_present:
                self.assertEqual(self.positions_file.read_bytes(), legacy_original)
                self.assertEqual(self.seen_file.read_bytes(), b"{}\n")
            else:
                self.assertFalse(self.positions_file.exists())
                self.assertFalse(self.seen_file.exists())

        epoch_id = "falcon-epoch-roundtrip"
        source_commit = "a" * 40
        env_patch = mock.patch.dict(
            paper_executor.os.environ,
            {
                "CENTRAL_FALCON_PAPER_EPOCH_ID": epoch_id,
                "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": source_commit,
                "FALCON_MODE": "PAPER",
                "CENTRAL_PAPER_EXECUTION_ENABLED": "true",
                "BROKER_DRY_RUN": "true",
                "ENABLE_REAL_TRADING": "false",
                "CENTRAL_REAL_EXECUTION_ENABLED": "false",
                "CENTRAL_REAL_PILOT_ENABLED": "false",
            },
            clear=False,
        )
        root_patches = (
            mock.patch.object(paper_executor, "DATA_DIR", self.root),
            mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
            mock.patch.object(outcome_evaluator, "DATA_DIR", self.root),
            mock.patch.object(
                outcome_evaluator,
                "OUTCOME_STATS_FILE",
                self.root / "legacy_outcome_stats.json",
            ),
            mock.patch.object(
                outcome_evaluator,
                "OUTCOME_LOG_FILE",
                self.root / "legacy_outcome.jsonl",
            ),
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for patcher in root_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        legacy_latch_path = self.root / epoch_registry.LEGACY_LATCH_FILENAME
        legacy_latch_original = json.dumps(
            {
                "version": "FALCON_PAPER_PERSISTENCE_LATCH_V1",
                "reconciliation_required": True,
                "reason": "FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        legacy_latch_path.write_bytes(legacy_latch_original)
        staged = epoch_staging.prepare_falcon_paper_epoch(
            data_root=self.root,
            epoch_id=epoch_id,
            source_commit=source_commit,
            signal_candle_cutoff_ms=1_800_000_000_000,
        )
        activation = epoch_activation.activate_falcon_paper_epoch(
            data_root=self.root,
            epoch_id=epoch_id,
            source_commit=source_commit,
            confirm_epoch_id=epoch_id,
            confirm_source_commit=source_commit,
            confirm_prepared_sha256=staged["prepared_sha256"],
        )
        self.assertTrue(activation["ok"], activation)
        context = epoch_registry.load_configured_active_falcon_paper_epoch_context(
            data_root=self.root
        )
        self.assertIsNotNone(context)
        paths = {
            name: context.state_path(name)
            for name in (
                "paper_positions",
                "paper_seen",
                "paper_log",
                "lifecycle_log",
                "outcome_stats",
                "outcome_log",
            )
        }
        plan, pair = self._opening_proposal(context, short=short)
        self._entry_clock(plan["payload"]["signal_ts"])
        initial = 105.0 if short else 95.0
        test_runtime_main = SimpleNamespace(
            CENTRAL_RUNTIME_READY=True,
            LOADED_BOTS={
                "FALCON": self._bound_manager(
                    context, {
                        "falcon_paper_persistence_reconciliation_required": False,
                        "falcon_paper_epoch_manager_ready": True,
                        "falcon_paper_epoch_manager_status": "TEST_LOCAL_EPOCH_MANAGER_READY",
                        "falcon_paper_epoch_runtime_integration_ready": True,
                        "falcon_paper_epoch_runtime_integration_status": (
                            "TEST_LOCAL_EPOCH_RUNTIME_INTEGRATED"
                        ),
                        "falcon_paper_epoch_manager_cycle_completed_monotonic": (
                            paper_executor.time.monotonic()
                        ),
                        "falcon_paper_epoch_manager_cycle_max_age_seconds": 60.0,
                    }
                )
            }
        )
        reconciliation_gate_results = []

        def run_actual_reconciliation_gate():
            result = _FALCON_PAPER_RECONCILIATION_GATE_IMPL()
            reconciliation_gate_results.append(result)
            return result

        with (
            mock.patch.dict(sys.modules, {"main": test_runtime_main}),
            mock.patch.object(
                paper_executor,
                "_falcon_paper_reconciliation_gate",
                side_effect=run_actual_reconciliation_gate,
            ) as reconciliation_gate,
        ):
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
            _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)

        self.assertEqual(reconciliation_gate.call_count, 1)
        self.assertEqual(
            reconciliation_gate_results[0]["status"],
            "FALCON_PAPER_LEGACY_HISTORY_QUARANTINED",
        )
        self.assertTrue(opened["ok"], opened)
        position = opened["payload"]["position"]
        entry_log_state = paper_executor._falcon_paper_epoch_entry_log_state(
            context,
            json.loads(paths["paper_positions"].read_text(encoding="utf-8")),
        )
        self.assertTrue(entry_log_state["ready"], entry_log_state)
        self.assertEqual(entry_log_state["event_count"], 1)
        trade_id = position["trade_id"]
        self.assertEqual(position["bot"], "FALCON")
        self.assertEqual(position["mode"], "PAPER")
        self.assertEqual(position["paper_epoch_id"], context.epoch_id)
        self.assertEqual(position["entry"], 100.0)
        self.assertEqual(position["sl_initial"], initial)
        self.assertEqual(position["sl_current"], initial)
        backstop = position["simulated_disaster_stop"]
        self.assertEqual(backstop["trigger_price"], initial)
        self.assertEqual(backstop["close_side"], "BUY" if short else "SELL")
        self.assertEqual(backstop["quantity"], position["simulated_fill"]["filled_quantity"])
        self.assertIs(backstop["exchange_order_sent"], False)
        self.assertGreater(position["requested_qty"], 0)
        simulated_fill = position["simulated_fill"]
        self.assertEqual(simulated_fill["status"], "SIMULATED_FULL")
        self.assertEqual(simulated_fill["price"], position["entry"])
        self.assertEqual(
            simulated_fill["requested_quantity"], position["requested_qty"]
        )
        self.assertEqual(
            simulated_fill["filled_quantity"], position["requested_qty"]
        )
        self.assertEqual(simulated_fill["filled_at"], position["opened_at"])
        self.assertEqual(
            simulated_fill["source"], "PAPER_SIMULATED_ENTRY_PRICE"
        )
        self.assertIs(simulated_fill["exchange_order_sent"], False)
        self.assertFalse(position["exchange_executor_called"])

        # A valid fill and an unchanged entry log do not make a weakened
        # persisted stop safe. Neither update path may overwrite that evidence.
        positions_before = paths["paper_positions"].read_bytes()
        if preview_broker is not None:
            before_preview = {name: path.read_bytes() for name, path in paths.items()}
            self._assert_disaster_preview(preview_broker, json.loads(positions_before)[0])
            self.assertEqual({name: path.read_bytes() for name, path in paths.items()}, before_preview)
            assert_legacy_untouched()
        if short:
            # An internally coherent rewrite of all stops must still disagree
            # with the original durable opening. No manual or outcome writes.
            for defect in ("missing", "forged", "wrong-side", "bool-qty"):
                with self.subTest(defect=defect):
                    tampered = json.loads(positions_before)[0]
                    stop = tampered["simulated_disaster_stop"]
                    if defect == "missing":
                        del tampered["simulated_disaster_stop"]
                    elif defect == "forged":
                        stop["trigger_price"] = tampered["sl_current"] = tampered["sl_initial"] = 110.0
                    elif defect == "wrong-side":
                        stop["close_side"] = "SELL"
                    else:
                        stop["quantity"] = True
                    paths["paper_positions"].write_text(json.dumps([tampered]), encoding="utf-8")
                    before = {name: path.read_bytes() for name, path in paths.items()}
                    state = paper_executor._falcon_paper_epoch_runtime_state()
                    self.assertFalse(state["ready"], state)
                    if defect == "forged":
                        self.assertIn("ENTRY_LOG_INVALID", state["status"])
                    with (
                        mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
                        mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
                    ):
                        refused = paper_lifecycle.update_paper_position_price(
                            trade_id=trade_id, price=106.0
                        )
                    self.assertFalse(refused["ok"], refused)
                    self.assertEqual(refused["status"], state["status"])
                    self.assertEqual(before, {name: path.read_bytes() for name, path in paths.items()})
                    assert_legacy_untouched()
            paths["paper_positions"].write_bytes(positions_before)
        weakened = json.loads(positions_before)
        weakened[0]["sl_current"] = 90.0
        paths["paper_positions"].write_text(json.dumps(weakened), encoding="utf-8")
        corrupted = paths["paper_positions"].read_bytes()
        with (
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
        ):
            denied = paper_lifecycle.update_paper_position_price(
                trade_id=trade_id, price=94.0,
                _falcon_manager_cycle=not legacy_files_present,
                _be_trigger_r=1.5 if not legacy_files_present else None,
            )
        self.assertFalse(denied["ok"], denied)
        self.assertEqual(denied["status"], "PAPER_STATE_FILES_INVALID")
        self.assertEqual(paths["paper_positions"].read_bytes(), corrupted)
        assert_legacy_untouched()
        paths["paper_positions"].write_bytes(positions_before)

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": context.epoch_id,
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", True),
            mock.patch.object(outcome_evaluator, "OUTCOME_EVALUATOR_ENABLED", True),
        ):
            if not legacy_files_present:
                # The public manual updater spans all bots. It must not assume
                # the missing shared store is empty. Only the isolated Falcon
                # manager can apply the epoch stop in this configuration.
                manual = paper_lifecycle.update_paper_position_price(
                    trade_id=trade_id, price=94.0
                )
                self.assertFalse(manual["ok"])
                self.assertEqual(manual["error"], "PAPER_STATE_FILES_MISSING")
                self.assertEqual(
                    json.loads(paths["paper_positions"].read_bytes())[0]["status"], "OPEN"
                )
                assert_legacy_untouched()
            if trailing_gap:
                protected = paper_lifecycle.update_paper_position_price(
                    trade_id=trade_id, price=112.0,
                    _ticker_ms=time.time_ns() // 1_000_000,
                    _falcon_manager_cycle=True, _be_trigger_r=1.5,
                )
                self.assertTrue(protected["ok"], protected)
                self.assertTrue(paper_executor._falcon_paper_epoch_runtime_state()["ready"])
            exit_price = 105.0 if short else 108.0 if trailing_gap else 94.0
            closed = paper_lifecycle.update_paper_position_price(
                trade_id=trade_id,
                price=exit_price,
                _falcon_manager_cycle=not legacy_files_present,
                _ticker_ms=time.time_ns() // 1_000_000 if not legacy_files_present else None,
                _be_trigger_r=1.5 if not legacy_files_present else None,
                _trailing_stop=110.0 if trailing_gap else None,
            )

        self.assertTrue(closed["ok"], closed)
        self.assertEqual(closed["updated_trade_ids"], [trade_id])
        self.assertTrue(closed["outcome_evaluation"]["ok"], closed)
        self.assertEqual(
            closed["outcome_evaluation"]["status"],
            "FALCON_PAPER_EPOCH_OUTCOME_EVALUATION_DONE",
        )
        self.assertEqual(closed["outcome_evaluation"]["evaluated_count"], 1)
        epoch_after_close = json.loads(
            paths["paper_positions"].read_text(encoding="utf-8")
        )
        self.assertEqual(epoch_after_close[0]["status"], "CLOSED")
        self.assertEqual(epoch_after_close[0]["paper_epoch_id"], context.epoch_id)
        expected_reason = "STOP_HIT" if trailing_gap else "PAPER_DISASTER_STOP"
        self.assertEqual(epoch_after_close[0]["close_reason"], expected_reason)
        self.assertEqual(epoch_after_close[0]["simulated_disaster_stop"], position["simulated_disaster_stop"])
        self.assertEqual(epoch_after_close[0]["sl_initial"], initial)
        self.assertEqual(epoch_after_close[0]["sl_current"], 110.0 if trailing_gap else initial)
        self.assertEqual(epoch_after_close[0]["exit_price"], exit_price)
        if not short:
            self.assertLess(exit_price, epoch_after_close[0]["sl_current"])
        self.assertIs(epoch_after_close[0]["exchange_executor_called"], False)
        assert_legacy_untouched()
        final_position = json.loads(
            paths["paper_positions"].read_text(encoding="utf-8")
        )[0]
        self.assertTrue(final_position["outcome_evaluated"])
        self.assertEqual(final_position["paper_epoch_id"], context.epoch_id)
        assert_legacy_untouched()
        self.assertFalse((self.root / "legacy_outcome_stats.json").exists())
        self.assertFalse((self.root / "legacy_outcome.jsonl").exists())
        self.assertEqual(legacy_latch_path.read_bytes(), legacy_latch_original)
        lifecycle_events = [
            json.loads(line)
            for line in paths["lifecycle_log"].read_text(encoding="utf-8").splitlines()
        ]
        close_events = [
            event
            for event in lifecycle_events
            if event.get("paper_event") == "PAPER_TRADE_CLOSED"
        ]
        self.assertEqual(len(close_events), 1)
        self.assertEqual(close_events[0]["close_reason"], expected_reason)
        self.assertEqual(close_events[0]["quantity"], simulated_fill["filled_quantity"])
        self.assertEqual(close_events[0]["exit_price"], exit_price)
        reconciled_state = paper_executor._falcon_paper_epoch_runtime_state()
        self.assertTrue(
            reconciled_state["lifecycle_log_ready"], reconciled_state["lifecycle_log_status"]
        )
        if trailing_gap:
            self.assertEqual(
                [e["paper_event"] for e in lifecycle_events],
                ["PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET",
                 "PAPER_TRAILING_STOP_SET", "PAPER_TRADE_CLOSED"],
            )
        self.assertTrue(reconciled_state["ready"], reconciled_state)
        self.assertEqual(reconciled_state["epoch_id"], context.epoch_id)
        self.assertEqual(reconciled_state["open_position_count"], 0)
        self.assertEqual(reconciled_state["pending_outcome_count"], 0)
        self.assertEqual(reconciled_state["lifecycle_outbox_pending_count"], 0)
        with mock.patch.dict(sys.modules, {"main": test_runtime_main}):
            health = paper_executor.paper_integrated_health()
        self.assertTrue(health["falcon_paper_epoch_admission_ready"], health)
        self.assertEqual(
            health["falcon_paper_epoch_admission_status"],
            "FALCON_PAPER_EPOCH_STATE_ADMISSION_READY",
        )
        self.assertTrue(health["falcon_paper_epoch_manager_ready"], health)
        self.assertEqual(
            health["falcon_paper_epoch_runtime_integration_ready"], True
        )
        self.assertEqual(health["falcon_paper_epoch_open_positions"], 0)
        self.assertEqual(health["falcon_paper_epoch_simulated_disaster_closes"], int(not trailing_gap))
        self.assertEqual(health["falcon_paper_epoch_pending_outcome"], 0)
        self.assertEqual(health["falcon_paper_epoch_lifecycle_outbox_pending"], 0)
        self.assertTrue(health["falcon_legacy_history_quarantined"], health)
        self.assertFalse(health["real_execution_enabled"], health)
        if not legacy_files_present:
            self.assertFalse(health["admission_ready"])
            self.assertEqual(health["state_files_status"], "PAPER_STATE_FILES_MISSING")

        # Reconstruct the Registry module and epoch authority from disk. A
        # closed position must still prevent a replay, independently of caches.
        before_replay = {
            path: path.read_bytes()
            for path in context.epoch_dir.iterdir()
            if path.is_file() and path != paths["paper_log"]
        }
        with (
            mock.patch.dict(epoch_registry._MODULE_CACHE, clear=True),
            mock.patch.dict(sys.modules, {"main": test_runtime_main}),
        ):
            reloaded = epoch_registry.load_configured_active_falcon_paper_epoch_context(
                data_root=self.root
            )
            self.assertIsNot(reloaded.registry, context.registry)
            stale = paper_executor.execute_paper_from_engine(plan)
            self.assertFalse(stale["ok"])
            self.assertEqual(stale["payload"]["status"], "FALCON_PAPER_EPOCH_MANAGER_BINDING_MISMATCH")
            # A real restart loads the bot and its Registry together.
            test_runtime_main.LOADED_BOTS["FALCON"] = self._bound_manager(
                reloaded, dict(test_runtime_main.LOADED_BOTS["FALCON"].HEALTH)
            )
            duplicate = paper_executor.execute_paper_from_engine(plan)
            self.assertFalse(duplicate["ok"])
            self.assertEqual(duplicate["payload"]["status"], "PAPER_DUPLICATE_BLOCKED")
            self.assertEqual(duplicate["payload"]["trade_id"], trade_id)
            self.assertIs(duplicate["payload"]["exchange_executor_called"], False)
            other = self._epoch_plan(context, short=not short)
            denial = paper_executor.execute_paper_from_engine(other)
            self.assertFalse(denial["ok"])
            self.assertEqual(denial["payload"]["status"], "FALCON_DAILY_TRADE_ALREADY_RECORDED")
            after = paper_executor.paper_integrated_health()
        self.assertTrue(after["falcon_paper_epoch_runtime_integration_ready"], after)
        self.assertEqual(after["falcon_paper_epoch_open_positions"], 0)
        self.assertEqual(after["falcon_paper_epoch_pending_outcome"], 0)
        self.assertEqual(
            {path: path.read_bytes() for path in before_replay}, before_replay
        )
        self.assertEqual(legacy_latch_path.read_bytes(), legacy_latch_original)
        assert_legacy_untouched()
        for name in ("paper_log", "lifecycle_log", "outcome_log"):
            events = [
                json.loads(line)
                for line in paths[name].read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(events, name)
            if name == "outcome_log":
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["outcome"]["close_reason"], expected_reason)
                self.assertEqual(events[0]["outcome"]["exit_price"], exit_price)
            self.assertTrue(
                all(
                    event.get("paper_epoch_id") == context.epoch_id
                    for event in events
                ),
                name,
            )

    def test_falcon_epoch_executor_blocks_new_entry_when_lifecycle_outbox_pending(self):
        self._initialize_state()
        context, paths = self._configure_epoch_fixture("falcon-epoch-outbox-pending")
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        paths["paper_positions"].write_text("[]\n", encoding="utf-8")
        paths["paper_seen"].write_text("{}\n", encoding="utf-8")
        before = {
            name: paths[name].read_bytes()
            for name in ("paper_positions", "paper_seen", "paper_log")
        }
        signal_id = "outbox-pending-signal"
        plan = self._plan(signal_id)
        plan["idempotency_key"] = (
            f"FALCON-PAPER-EPOCH:{context.epoch_id}:{signal_id}"
        )
        plan["payload"].update(
            {
                "bot": "FALCON",
                "ny_date": "2026-12-08",
                "signal_id": signal_id,
                "paper_epoch_id": context.epoch_id,
                "execution_mode": "PAPER",
            }
        )

        with mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ), mock.patch.object(
            paper_executor,
            "_falcon_paper_epoch_lifecycle_storage_state",
            return_value={
                "ready": True,
                "status": "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING",
                "pending_count": 1,
            },
        ) as lifecycle_state:
            result = paper_executor.execute_paper_from_engine({"plan": plan})

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["payload"]["status"],
            "FALCON_PAPER_EPOCH_LIFECYCLE_OUTBOX_PENDING",
        )
        lifecycle_state.assert_called_once_with(context, [])
        self.assertIs(result["payload"]["exchange_executor_called"], False)
        self.assertEqual(
            before,
            {
                name: paths[name].read_bytes()
                for name in ("paper_positions", "paper_seen", "paper_log")
            },
        )

    def test_epoch_manager_retries_uncommitted_tick_once_across_competing_calls(self):
        context, paths = self._configure_epoch_fixture("falcon-ticker-race")
        self._install_ready_manager(context)
        paths["paper_positions"].write_bytes(b"[]")
        paths["paper_seen"].write_bytes(b"{}")
        paths["reconciliation_latch"].write_text(
            json.dumps(self._epoch_latch_payload(context)), encoding="utf-8"
        )
        with mock.patch.object(paper_executor, "_falcon_paper_reconciliation_gate",
                               return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"}):
            plan, pair = self._opening_proposal(context)
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertTrue(opened["ok"], opened)
        row = opened["payload"]["position"]
        stamp = int(row["opened_epoch"] * 1000) + 10
        snapshot = {name: path.read_bytes() for name, path in paths.items()}

        def mark():
            return paper_lifecycle.update_paper_position_price(
                trade_id=row["trade_id"], price=102., _ticker_ms=stamp,
                _falcon_manager_cycle=True, _be_trigger_r=1.5,
            )

        start = threading.Barrier(2, timeout=5)

        def compete():
            start.wait()
            return mark()

        with (
            mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context", return_value=(context, None)),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
            mock.patch.object(paper_lifecycle.time, "time_ns", return_value=(stamp + 1) * 1_000_000),
        ):
            with mock.patch.object(paper_lifecycle, "_write_json", return_value=False) as write:
                failed = mark()
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["error"], "FALCON_PAPER_EPOCH_POSITIONS_ATOMIC_WRITE_FAILED")
            write.assert_called_once()
            self.assertEqual(snapshot, {k: p.read_bytes() for k, p in paths.items()})
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(compete) for _ in range(2)]
                results = [job.result(timeout=10) for job in jobs]
        self.assertCountEqual([r["status"] for r in results], [
            "PAPER_LIFECYCLE_UPDATED", "FALCON_PAPER_EPOCH_TICKER_SEQUENCE_INVALID",
        ])
        self.assertEqual(sum(r["updated_count"] for r in results), 1)
        position, = json.loads(paths["paper_positions"].read_bytes())
        self.assertEqual(position["last_ticker_ms"], stamp)
        self.assertEqual(position["management_cycles"], 1)
        self.assertEqual(position["last_price"], 102.)
        for name, contents in snapshot.items():
            if name != "paper_positions":
                self.assertEqual(paths[name].read_bytes(), contents, name)

    def test_falcon_epoch_manager_delays_breakeven_until_configured_r_trigger(self):
        self.positions_file.write_bytes(b"[]\n")
        self.seen_file.write_text("{}\n", encoding="utf-8")
        context, paths = self._configure_epoch_fixture("falcon-epoch-be-trigger")
        self._install_ready_manager(context)
        paths["lifecycle_log"] = self.root / "epoch_lifecycle.jsonl"
        paths["lifecycle_log"].write_text("", encoding="utf-8")
        paths["paper_positions"].write_text("[]\n", encoding="utf-8")
        paths["paper_seen"].write_text("{}\n", encoding="utf-8")
        paths["reconciliation_latch"].write_text(
            json.dumps(
                {
                    "version": "FALCON_PAPER_EPOCH_PERSISTENCE_LATCH_V1",
                    "paper_epoch_id": context.epoch_id,
                    "reconciliation_required": False,
                    "legacy_history_status": context.legacy_history_status,
                    "legacy_latch_sha256": context.legacy_latch_sha256,
                    "source_commit": context.source_commit,
                }
            ),
            encoding="utf-8",
        )
        plan, pair = self._opening_proposal(context, stop=90.0)

        with mock.patch.object(
            paper_executor,
            "_falcon_paper_reconciliation_gate",
            return_value={"blocked": False, "status": "TEST_ONLY_GATE_BYPASS"},
        ):
            opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
        self.assertTrue(opened["ok"], opened)
        trade_id = opened["payload"]["position"]["trade_id"]
        self.positions_file.unlink()
        self.seen_file.unlink()

        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": context.epoch_id,
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(
                paper_lifecycle,
                "_load_falcon_paper_epoch_context",
                return_value=(context, None),
            ),
            mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False),
            mock.patch.object(paper_lifecycle, "paper_data_mount_verified", return_value=True),
        ):
            tick = time.time_ns() // 1_000_000
            tp50 = paper_lifecycle.update_paper_position_price(
                trade_id=trade_id,
                price=110.0,
                _ticker_ms=tick,
                _falcon_manager_cycle=True,
                _be_trigger_r=1.5,
            )
            after_tp50 = json.loads(
                paths["paper_positions"].read_text(encoding="utf-8")
            )[0]
            self.assertTrue(tp50["ok"], tp50)
            self.assertTrue(after_tp50["tp50_hit"])
            self.assertFalse(after_tp50["breakeven"])
            self.assertEqual(after_tp50["sl_current"], 90.0)
            self.assertEqual(after_tp50["last_ticker_ms"], tick)
            before = {key: p.read_bytes() for key, p in paths.items() if p.is_file()}
            for stamp in (None, True, str(tick), float(tick), tick, tick - 1, tick + 600_000):
                with self.subTest(stamp=stamp):
                    rejected = paper_lifecycle.update_paper_position_price(
                        trade_id=trade_id, price=85., _ticker_ms=stamp,
                        _falcon_manager_cycle=True, _be_trigger_r=1.5,
                    )
                    self.assertFalse(rejected["ok"])
                    self.assertEqual(rejected["status"], "FALCON_PAPER_EPOCH_TICKER_SEQUENCE_INVALID")
                    self.assertEqual(rejected["updated_count"], 0)
                    self.assertEqual(before, {key: p.read_bytes() for key, p in paths.items() if p.is_file()})

            be = paper_lifecycle.update_paper_position_price(
                trade_id=trade_id,
                price=115.0,
                _ticker_ms=time.time_ns() // 1_000_000,
                _falcon_manager_cycle=True,
                _be_trigger_r=1.5,
            )
            after_be = json.loads(
                paths["paper_positions"].read_text(encoding="utf-8")
            )[0]

        self.assertTrue(be["ok"], be)
        self.assertTrue(after_be["breakeven"])
        self.assertEqual(after_be["sl_current"], 100.0)
        self.assertIn(
            "PAPER_BREAKEVEN_SET",
            [event["paper_event"] for event in be["events"]],
        )

    def test_epoch_manager_closes_same_cycle_when_new_trailing_stop_is_crossed(self):
        self.positions_file.write_text("[]", encoding="utf-8")
        self.seen_file.write_text("{}", encoding="utf-8")

        for side, price, trailing_stop, first_price in (
            ("LONG", 108.0, 110.0, 112.0),
            ("SHORT", 92.0, 90.0, 88.0),
        ):
            with self.subTest(side=side):
                context, paths = self._ready_epoch(f"falcon-epoch-trailing-cross-{side.lower()}")
                plan, pair = self._opening_proposal(context, short=side == "SHORT")
                opened = paper_executor.execute_paper_from_engine(plan, _epoch_projection=pair)
                self.assertTrue(opened["ok"], opened)
                _EPOCH_FIXTURE["confirm_synthetic_projection"](context, pair)
                position, = json.loads(paths["paper_positions"].read_bytes())
                tick = int(position["opened_epoch"] * 1000) + 1
                with (
                    mock.patch.object(paper_lifecycle, "_load_falcon_paper_epoch_context",
                                      return_value=(context, None)),
                    mock.patch.object(paper_lifecycle, "PAPER_POSITIONS_FILE", self.positions_file),
                    mock.patch.object(paper_lifecycle, "DATA_DIR", self.root),
                    mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
                    mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_HISTORY_ENABLED", False),
                    mock.patch.object(paper_lifecycle, "time", wraps=time) as clock,
                    mock.patch.object(outcome_evaluator, "evaluate_closed_paper_trades",
                                      return_value={"ok": True, "evaluated_count": 1}),
                ):
                    clock.time_ns.return_value = (tick + 2) * 1_000_000
                    protected = paper_lifecycle.update_paper_position_price(
                        trade_id=position["trade_id"], price=first_price,
                        _falcon_manager_cycle=True, _ticker_ms=tick, _be_trigger_r=1.5,
                    )
                    self.assertTrue(protected["ok"], protected)
                    self.assertEqual([e["paper_event"] for e in protected["events"]],
                                     ["PAPER_TP50_HIT", "PAPER_BREAKEVEN_SET"])
                    result = paper_lifecycle.update_paper_position_price(
                        trade_id=position["trade_id"], price=price,
                        _falcon_manager_cycle=True, _ticker_ms=tick + 1,
                        _be_trigger_r=1.5, _trailing_stop=trailing_stop,
                    )

                self.assertTrue(result["ok"], result)
                self.assertTrue(paper_executor._falcon_paper_epoch_runtime_state()["lifecycle_log_ready"])
                persisted = json.loads(
                    paths["paper_positions"].read_text(encoding="utf-8")
                )[0]
                self.assertEqual(persisted["status"], "CLOSED")
                self.assertEqual(persisted["sl_current"], trailing_stop)
                self.assertEqual(persisted["exit_price"], price)
                self.assertEqual(persisted["close_reason"], "STOP_HIT")
                self.assertEqual(
                    [event["paper_event"] for event in result["events"]],
                    ["PAPER_TRAILING_STOP_SET", "PAPER_TRADE_CLOSED"],
                )

    def test_epoch_lifecycle_surfaces_outcome_pending_without_undoing_close(self):
        close_result = {
            "ok": True,
            "status": "PAPER_LIFECYCLE_UPDATED",
            "updated_trade_ids": ["FALCON-EPOCH-PENDING-1"],
            "events": [
                {
                    "paper_event": "PAPER_TRADE_CLOSED",
                    "bot": "FALCON",
                    "mode": "PAPER",
                    "paper_epoch_id": "falcon-epoch-pending",
                    "trade_id": "FALCON-EPOCH-PENDING-1",
                }
            ],
        }
        with (
            mock.patch.dict(
                paper_lifecycle.os.environ,
                {
                    "CENTRAL_FALCON_PAPER_EPOCH_ID": "falcon-epoch-pending",
                    "CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT": "a" * 40,
                },
                clear=False,
            ),
            mock.patch.object(paper_lifecycle, "PAPER_LIFECYCLE_ENABLED", True),
            mock.patch.object(
                paper_lifecycle,
                "_update_paper_position_price_locked",
                return_value=close_result,
            ),
            mock.patch.object(
                paper_executor,
                "_falcon_paper_epoch_runtime_state",
                return_value={"ready": True, "epoch_id": "falcon-epoch-pending",
                              "lifecycle_log_ready": True, "lifecycle_outbox_pending_count": 0},
            ),
            mock.patch.object(
                outcome_evaluator,
                "evaluate_closed_paper_trades",
                return_value={"ok": False, "status": "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE"},
            ),
        ):
            result = paper_lifecycle.update_paper_position_price(
                trade_id="FALCON-EPOCH-PENDING-1",
                price=101.0,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(
            result["status"], "PAPER_LIFECYCLE_UPDATED_OUTCOME_PENDING"
        )
        self.assertTrue(result["outcome_evaluation_pending"])
        self.assertEqual(
            result["outcome_evaluation"]["status"],
            "FALCON_PAPER_EPOCH_STATE_UNAVAILABLE",
        )

    def test_outcome_read_modify_write_cannot_overwrite_concurrent_lifecycle_close(self):
        self._initialize_state()
        initial = paper_executor.execute_paper_from_engine(
            {"plan": self._plan("paper-outcome-lifecycle-race-v1")}
        )
        self.assertTrue(initial["ok"])

        outcome_evaluator.PAPER_POSITIONS_FILE = self.positions_file
        outcome_evaluator.OUTCOME_STATS_FILE = self.root / "outcome_stats.json"
        outcome_evaluator.OUTCOME_LOG_FILE = self.root / "outcome.jsonl"
        outcome_evaluator.OUTCOME_EVALUATOR_ENABLED = True
        paper_lifecycle.PAPER_POSITIONS_FILE = self.positions_file
        paper_lifecycle.PAPER_LIFECYCLE_LOG_FILE = self.root / "lifecycle.jsonl"
        paper_lifecycle.PAPER_LIFECYCLE_HISTORY_ENABLED = False
        paper_lifecycle.PAPER_LIFECYCLE_ENABLED = True

        position_read = threading.Event()
        release_evaluation = threading.Event()
        lifecycle_requested_lock = threading.Event()
        original_read = outcome_evaluator._read_state_json
        shared_lock = paper_state_storage.PAPER_STATE_LOCK

        def pause_after_positions_read(path, default, *, required=False):
            value = original_read(path, default, required=required)
            if Path(path) == self.positions_file:
                position_read.set()
                if not release_evaluation.wait(timeout=5):
                    raise TimeoutError("test did not release outcome evaluation")
            return value

        class ObservedSharedLock:
            def __enter__(self):
                lifecycle_requested_lock.set()
                shared_lock.acquire()
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                shared_lock.release()

        with (
            mock.patch.object(outcome_evaluator, "_read_state_json", side_effect=pause_after_positions_read),
            mock.patch.object(paper_lifecycle, "_PAPER_LIFECYCLE_LOCK", ObservedSharedLock()),
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                evaluation_future = pool.submit(outcome_evaluator.evaluate_closed_paper_trades)
                self.assertTrue(position_read.wait(timeout=3))
                lifecycle_future = pool.submit(
                    paper_lifecycle.update_paper_position_price,
                    symbol="BTCUSDT",
                    price=90.0,
                    close=True,
                    close_reason="TEST_CLOSE",
                )
                self.assertTrue(lifecycle_requested_lock.wait(timeout=3))
                release_evaluation.set()
                evaluation_result = evaluation_future.result(timeout=5)
                lifecycle_result = lifecycle_future.result(timeout=5)

        self.assertTrue(evaluation_result["ok"])
        self.assertEqual(evaluation_result["evaluated_count"], 0)
        self.assertTrue(lifecycle_result["ok"])
        positions = self._positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["status"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
