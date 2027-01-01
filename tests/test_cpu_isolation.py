from __future__ import annotations

import ast
import os
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import data.recorder as recorder_module
from infrastructure import admin_control as admin_control_module
from infrastructure import runtime_control_loop as loop_module
from infrastructure.config_scaling import load_root_config
from infrastructure.interpreter_tuning import (
    SINGLE_THREAD_BLAS_ENV,
    apply_cpu_affinity,
    configure_single_thread_blas,
    normalize_cpu_affinity,
    tune_interpreter_for_runtime,
)
from oms.background_tasks import OMSBackgroundTaskExecutor
from risk.sidecar_process import SidecarProcessBootstrap
from risk.sidecar_protocol import SidecarProtocol
from risk.sidecar_settings import SidecarSupervisorConfiguration
from ui import web_dashboard as dashboard_module

ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_default_publish_interval_and_throttled_skip():
    dashboard = dashboard_module.LocalWebDashboard(
        oms=None,
        gateway=None,
        config={"system": {"web_dashboard": {"refresh_interval_ms": 1000}}},
    )
    assert dashboard.publish_interval_sec == 1.0

    fast_dashboard = dashboard_module.LocalWebDashboard(
        oms=None,
        gateway=None,
        config={"system": {"web_dashboard": {"refresh_interval_ms": 100}}},
    )
    assert fast_dashboard.publish_interval_sec == 0.20

    dashboard._last_publish_monotonic = 100.0
    with (
        patch.object(dashboard_module.time, "perf_counter", return_value=100.5),
        patch.object(dashboard_module, "_safe_value") as safe_value,
        patch.object(dashboard, "_deep_merge") as deep_merge,
    ):
        published = dashboard.publish_snapshot(
            runtime_metrics={"event_engine": {"depth": 1}},
            force=False,
        )

    assert published is False
    safe_value.assert_not_called()
    deep_merge.assert_not_called()
    assert dashboard._runtime_metrics == {}


def test_configure_single_thread_blas_preserves_explicit_overrides(monkeypatch):
    for key, _default in SINGLE_THREAD_BLAS_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "4")

    effective = configure_single_thread_blas()

    assert effective["OPENBLAS_NUM_THREADS"] == "4"
    assert os.environ["OPENBLAS_NUM_THREADS"] == "4"
    for key, default in SINGLE_THREAD_BLAS_ENV:
        if key == "OPENBLAS_NUM_THREADS":
            continue
        assert effective[key] == default
        assert os.environ[key] == default


def test_main_and_launcher_enable_blas_guard():
    main_tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    first_stmt = main_tree.body[0]
    assert isinstance(first_stmt, ast.Import)
    assert [alias.name for alias in first_stmt.names] == ["infrastructure.blas_guard"]

    launcher_source = (ROOT / "launcher.py").read_text(encoding="utf-8")
    assert "configure_single_thread_blas()" in launcher_source
    assert launcher_source.index("configure_single_thread_blas()") < launcher_source.index(
        "subprocess.Popen("
    )


def test_oms_background_executor_runs_immediate_delayed_rerun_and_shuts_down():
    executor = OMSBackgroundTaskExecutor(max_workers=4, safety_workers=2)
    events: list[str] = []
    started_rerun = threading.Event()
    release_rerun = threading.Event()
    try:
        sub = executor.submit("immediate", lambda: events.append("immediate"))
        assert sub.accepted
        assert sub.handle.wait(timeout=2.0)

        delayed = executor.submit(
            "delayed",
            lambda: events.append("delayed"),
            lane=OMSBackgroundTaskExecutor.SAFETY_LANE,
            delay_sec=0.05,
        )
        assert delayed.accepted
        assert delayed.handle.wait(timeout=2.0)

        def hold():
            events.append("rerun-1")
            started_rerun.set()
            release_rerun.wait(timeout=2.0)

        first = executor.submit("keyed", hold)
        assert first.accepted
        assert started_rerun.wait(timeout=2.0)
        second = executor.submit(
            "keyed",
            lambda: events.append("rerun-2"),
            resubmit_after_current=True,
        )
        assert second.accepted
        third = executor.submit(
            "keyed",
            lambda: events.append("rerun-3"),
            resubmit_after_current=True,
        )
        assert third.accepted
        assert not third.created
        release_rerun.set()
        assert first.handle.wait(timeout=2.0)
        assert second.handle.wait(timeout=2.0)
    finally:
        shutdown_start = time.perf_counter()
        drained = executor.shutdown(timeout=2.0)
        shutdown_elapsed = time.perf_counter() - shutdown_start

    assert drained is True
    assert shutdown_elapsed < 1.0
    assert events == ["immediate", "delayed", "rerun-1", "rerun-2"]

    bg_source = (ROOT / "oms" / "background_tasks.py").read_text(encoding="utf-8")
    assert "work_queue.get(timeout=0.1)" not in bg_source
    assert "self._condition.wait(timeout=0.1)" not in bg_source


def test_admin_session_heartbeat_interval_scales_with_cap(tmp_path):
    legacy = admin_control_module.AdminControlServer(
        object(),
        {"system": {"admin_control": {"path": str(tmp_path / "a"), "session_max_age_sec": 2.0}}},
    )
    assert legacy.session_heartbeat_interval_sec == 0.5
    assert legacy.close()

    tuned = admin_control_module.AdminControlServer(
        object(),
        {"system": {"admin_control": {"path": str(tmp_path / "b"), "session_max_age_sec": 5.0}}},
    )
    assert tuned.session_heartbeat_interval_sec == 1.25
    assert tuned.close()

    with pytest.raises(ValueError, match="no more than 5 seconds"):
        admin_control_module.AdminControlServer(
            object(),
            {"system": {"admin_control": {"path": str(tmp_path / "c"), "session_max_age_sec": 10.0}}},
        )


def test_cpu_affinity_validation_application_and_degradation():
    assert normalize_cpu_affinity(None) == ()
    assert normalize_cpu_affinity([1, 0, 1]) == (0, 1)
    for invalid in (True, 1, "0", [True], [-1], ["1"], [1.5]):
        with pytest.raises(ValueError):
            normalize_cpu_affinity(invalid)

    assert apply_cpu_affinity(()) == (None, "disabled")

    calls = []

    def fake_set(pid, mask):
        calls.append((pid, mask))

    with (
        patch.object(os, "sched_setaffinity", side_effect=fake_set, create=True),
        patch.object(os, "sched_getaffinity", return_value={1}, create=True),
    ):
        assert apply_cpu_affinity([1]) == ((1,), "applied")
    assert calls == [(0, {1})]

    with patch.object(os, "sched_setaffinity", side_effect=OSError("denied"), create=True):
        effective, reason = apply_cpu_affinity([1])
    assert effective is None
    assert reason.startswith("sched_setaffinity_failed:OSError:")

    with patch.object(os, "sched_setaffinity", None, create=True):
        assert apply_cpu_affinity([1]) == (None, "unsupported_platform")


def test_data_recorder_affinity_and_writer_startup_status():
    with pytest.raises(ValueError):
        recorder_module.DataRecorder(
            SimpleNamespace(register_cold=lambda *_: None),
            ["KORUUSDT"],
            cpu_affinity=[-1],
        )

    command_queue: queue.Queue = queue.Queue()
    status_queue: queue.Queue = queue.Queue()
    command_queue.put((recorder_module._STOP,))
    with (
        patch.object(recorder_module.signal, "signal"),
        patch.object(recorder_module, "configure_single_thread_blas") as blas_guard,
        patch.object(
            recorder_module,
            "apply_cpu_affinity",
            return_value=((1,), "applied"),
        ) as apply_aff,
    ):
        recorder_module._recorder_writer_main(
            command_queue,
            status_queue,
            save_path=".",
            symbols=(),
            flush_threshold=1,
            process_niceness=0,
            cpu_affinity=(1,),
        )

    blas_guard.assert_called_once()
    apply_aff.assert_called_once_with((1,))
    startup = status_queue.get_nowait()
    assert startup["type"] == "startup"
    assert startup["ok"] is True
    assert startup["requested_cpu_affinity"] == [1]
    assert startup["applied_cpu_affinity"] == [1]
    assert startup["cpu_affinity_reason"] == "applied"
    assert status_queue.get_nowait()["type"] == "stopped"


def test_sidecar_forwards_and_applies_cpu_affinity():
    cfg = SidecarSupervisorConfiguration.from_root(
        {
            "risk": {
                "independent_supervisor": {
                    "enabled": False,
                    "cpu_affinity": [1],
                }
            }
        },
        risk_manager=None,
        finite_float=lambda value, _name: float(value),
        required_heartbeat_source="independent_supervisor",
    )
    assert cfg.child_settings["cpu_affinity"] == [1]

    settings = SidecarProtocol.with_launch_contract(
        {
            "session_id": "s1",
            "state_store_root": "state-v2",
            "account_scope_id": "acct-1",
            "deployment_id": "dep-1",
            "state_genesis_id": "gen-1",
            "cash_flow_deployment_start_ms": 1_700_000_000_000,
            "api_key": "k",
            "api_secret": "s",
            "testnet": True,
            "cpu_affinity": [1],
        }
    )
    with (
        patch("risk.sidecar_process.configure_single_thread_blas") as blas_guard,
        patch("risk.sidecar_process.apply_cpu_affinity", return_value=((1,), "applied")) as apply_aff,
    ):
        SidecarProcessBootstrap.run(
            object(),
            object(),
            settings,
            object(),
            isolate_console_interrupts=lambda: None,
            exchange_factory=lambda *args, **kwargs: SimpleNamespace(close=lambda: None),
            run_loop=lambda *args, **kwargs: None,
            put_latest=lambda *args: None,
            getpid=lambda: 1,
            wall_time=lambda: 1.0,
        )
    blas_guard.assert_called_once()
    apply_aff.assert_called_once_with([1])


def test_control_loop_passes_main_cpu_affinity_to_tune_interpreter():
    control_loop = loop_module.RuntimeControlLoop(
        config={"system": {"resource_monitor": {"main_cpu_affinity": [0]}}},
        paper_trade=True,
        systemd_watchdog=SimpleNamespace(pulse=lambda: None, snapshot=lambda: {}),
        external_alerts=object(),
        live_evidence_recorder=object(),
        oms=object(),
        risk_controller=object(),
        risk_supervisor=object(),
        engine=object(),
        event_engine_config={},
        gateway=object(),
        strategy=object(),
        strategy_runtime=object(),
        data_recorder=None,
        resource_monitor=object(),
        event_bindings=object(),
        watchdog_state=SimpleNamespace(),
        web_dashboard=None,
        admin_control=object(),
        logger=object(),
        services=SimpleNamespace(),
        sleep=lambda _sec: (_ for _ in ()).throw(SystemExit(0)),
    )
    with patch.object(loop_module, "tune_interpreter_for_runtime") as tune:
        with pytest.raises(SystemExit):
            control_loop.run_forever()
    tune.assert_called_once_with(cpu_affinity=[0])

    with (
        patch("infrastructure.interpreter_tuning.gc.collect"),
        patch("infrastructure.interpreter_tuning.gc.freeze"),
        patch("infrastructure.interpreter_tuning.sys.setswitchinterval"),
        patch(
            "infrastructure.interpreter_tuning.apply_cpu_affinity",
            return_value=((0,), "applied"),
        ) as apply_aff,
    ):
        assert tune_interpreter_for_runtime(cpu_affinity=[0]) == ((0,), "applied")
    apply_aff.assert_called_once_with([0])


def test_tracked_config_reflects_c7i_large_defaults():
    cfg = load_root_config(ROOT / "config.json")
    assert cfg["system"]["resource_monitor"]["main_cpu_affinity"] == [0]
    assert cfg["data_recorder"]["cpu_affinity"] == [1]
    assert cfg["data_recorder"]["flush_threshold"] == 2000
    assert cfg["system"]["web_dashboard"]["open_browser"] is False
    assert cfg["system"]["web_dashboard"]["publish_interval_sec"] == 1.0
    assert cfg["oms"]["background_tasks"]["max_workers"] == 4
    assert cfg["system"]["admin_control"]["session_max_age_sec"] == 5.0
    assert cfg["risk"]["independent_supervisor"]["cpu_affinity"] == [1]
