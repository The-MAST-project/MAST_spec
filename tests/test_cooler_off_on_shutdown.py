"""A stopped spec leaves its coolers off (MAST_spec#114).

The drivers load their vendors' DLLs at import, so stand-ins take the SDKs' place, and the
cameras are built without their constructors (which power outlets and open sessions).
"""

from __future__ import annotations

import ast
import importlib
import logging
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from common import activities
from common.activities import Activities, GreatEyesActivities, NewtonActivities

SRC = Path(__file__).resolve().parents[1]
DRV_SUCCESS, DRV_TEMP_STABILIZED, DRV_TEMP_NOT_STABILIZED = 20002, 20036, 20035
COLD, MAX_TEMP = -80, 20


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def notifications(monkeypatch):
    monkeypatch.setattr(activities, "Notifier", lambda: SimpleNamespace(ui_notification=lambda *_: None))


@pytest.fixture
def clock():
    return Clock()


def _import_driver(monkeypatch, name: str, stand_ins: dict[str, Any]) -> ModuleType:
    for module, stand_in in stand_ins.items():
        monkeypatch.setitem(sys.modules, module, stand_in)
        parent, _, leaf = module.rpartition(".")
        if parent in sys.modules:
            monkeypatch.setattr(sys.modules[parent], leaf, stand_in, raising=False)
    monkeypatch.delitem(sys.modules, name, raising=False)
    with monkeypatch.context() as during_import:
        # greateyes.py starts a thread per camera at import (MAST_spec#77)
        during_import.setattr(threading.Thread, "start", lambda self: None)
        module = importlib.import_module(name)
    monkeypatch.delitem(sys.modules, name)
    return module


def _record_order(camera, calls: list[str], shutting_down) -> None:
    """Outlet changes and the end of ShuttingDown, in `calls` with the SDK's own."""
    camera.power_off = lambda: calls.append("power_off")
    end_activity = camera.end_activity

    def recording(activity, label=None):
        if activity == shutting_down and camera.is_active(activity):
            calls.append("shutdown ended")
        end_activity(activity, label=label)

    camera.end_activity = recording


# --- greateyes ---------------------------------------------------------------------------


@pytest.fixture
def greateyes(monkeypatch, clock):
    ge = MagicMock(Status=0, StatusMSG="camera detected and ok")
    ge.DllIsBusy.return_value = False
    # the vendor's SDK module, and wedge_report, which wraps its calls
    module = _import_driver(
        monkeypatch,
        "cameras.greateyes.greateyes",
        {
            "cameras.greateyes.sdk": SimpleNamespace(greateyesSDK=ge),
            "cameras.greateyes.sdk.greateyesSDK": ge,
            "cameras.greateyes.wedge_report": MagicMock(),
        },
    )
    monkeypatch.setattr(module, "time", clock)
    settings = SimpleNamespace(
        temp=SimpleNamespace(target_cool=COLD, check_interval=30),
        probing=SimpleNamespace(interval=60, boot_delay=60),
    )
    monkeypatch.setattr(module.GreatEyes, "conf", SimpleNamespace(enabled=True, settings=settings))

    camera = object.__new__(module.GreatEyes)
    Activities.__init__(camera)
    camera.activities = GreatEyesActivities(0)
    camera.band, camera._name, camera.ge_device, camera.errors = "U", "Deepspec-U", 0, []
    camera._detected = camera._connected = camera.cooling_wanted = camera.backside_temp_safe = True
    camera.min_temp, camera.max_temp = -100, MAX_TEMP
    camera.last_probe_time = camera.last_backside_temp_check = None
    camera.dll_busy_since = camera.sensor_temperature_target = camera.stopping_measurement_since = None
    camera.consecutive_no_camera_reads = 0
    camera._was_shut_down = False
    camera.timer, camera.shutdown_event = MagicMock(), threading.Event()

    calls: list[str] = []
    _record_order(camera, calls, GreatEyesActivities.ShuttingDown)
    ge.TemperatureControl_SwitchOff.side_effect = lambda addr: calls.append("cooler off") or True
    ge.TemperatureControl_SetTemperature.__name__ = "SetTemperature"

    def sensor(degrees):
        ge.TemperatureControl_GetTemperature.side_effect = lambda thermistor, addr: 30 if thermistor else degrees

    sensor(COLD)
    yield SimpleNamespace(camera=camera, ge=ge, calls=calls, sensor=sensor, clock=clock)
    camera.ge_device = None  # so __del__ asks the SDK nothing


def test_greateyes_switches_off_before_the_shutdown_ends(greateyes):
    greateyes.camera.shutdown()
    assert greateyes.calls == ["cooler off", "shutdown ended"]
    assert greateyes.camera.errors == []


def test_greateyes_waits_for_an_aborted_exposure_to_free_the_dll(greateyes):
    greateyes.camera.start_activity(GreatEyesActivities.Exposing)
    greateyes.ge.DllIsBusy.side_effect = lambda addr: greateyes.clock.now < 1002
    greateyes.ge.TemperatureControl_SwitchOff.side_effect = lambda addr: greateyes.clock.now >= 1002
    greateyes.camera.shutdown()
    greateyes.ge.StopMeasurement.assert_called_once()
    assert greateyes.camera.errors == []


def test_greateyes_wedged_does_not_hold_the_exit(greateyes):
    greateyes.ge.DllIsBusy.return_value = True
    greateyes.camera.shutdown()
    assert greateyes.clock.now < 1010
    assert greateyes.calls == ["cooler off", "shutdown ended"]


def test_greateyes_reports_a_refused_switch_off(greateyes):
    greateyes.ge.TemperatureControl_SwitchOff.side_effect = lambda addr: False
    greateyes.camera.shutdown()
    assert "could not switch the cooler off" in greateyes.camera.errors[0]


def test_greateyes_cooling_down_is_not_cooled_again_after_shutdown(greateyes):
    """Status 11, 'cooling turned off', makes a tick that finds CoolingDown set a new set point."""
    greateyes.camera.start_activity(GreatEyesActivities.CoolingDown)
    greateyes.ge.Status = 11
    greateyes.camera.shutdown()
    greateyes.camera.shutdown_event.clear()  # a tick already past that check
    greateyes.camera.on_timer()
    greateyes.ge.TemperatureControl_SetTemperature.assert_not_called()


def test_greateyes_cooled_but_not_connected_is_reported_and_not_cooled_again(greateyes):
    errors: list[str] = []
    greateyes.camera.error = errors.append
    greateyes.camera._detected = False
    greateyes.camera.shutdown()
    assert greateyes.camera.cooling_wanted is False
    assert "may be running" in errors[0]


# --- Newton ------------------------------------------------------------------------------


@pytest.fixture
def newton(monkeypatch, clock):
    codes = {
        "DRV_SUCCESS": DRV_SUCCESS,
        "DRV_TEMP_STABILIZED": DRV_TEMP_STABILIZED,
        "DRV_TEMP_NOT_STABILIZED": DRV_TEMP_NOT_STABILIZED,
        "DRV_TEMP_NOT_REACHED": 20037,
        "DRV_TEMP_DRIFT": 20040,
        "DRV_TEMP_OFF": 20034,
        "DRV_ACQUIRING": 20072,
        "DRV_IDLE": 20073,
    }
    andor = MagicMock()
    andor.atmcd_errors.Error_Codes = MagicMock(**codes)
    module = _import_driver(
        monkeypatch,
        "cameras.andor.newton",
        {"win32event": MagicMock(), "pyAndorSDK2": andor, "pyAndorSDK2.atmcd": MagicMock()},
    )
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module.NewtonEMCCD, "conf", SimpleNamespace(camera_enabled=True))

    camera = object.__new__(module.NewtonEMCCD)
    Activities.__init__(camera)
    camera.activities = NewtonActivities(0)
    camera.logger, camera.log_label = logging.getLogger("newton"), "EMCCD"
    camera._name, camera.errors = "highspec", []
    camera._detected = camera._initialized = True
    camera._terminated = camera._was_shut_down = False
    camera._set_point, camera.max_temp = COLD, MAX_TEMP
    camera.latest_temperature = None

    calls: list[str] = []
    _record_order(camera, calls, NewtonActivities.ShuttingDown)
    sdk = camera.sdk = MagicMock()
    for name in ("CoolerON", "SetTemperature", "SetDriverEvent", "AbortAcquisition"):
        getattr(sdk, name).return_value = DRV_SUCCESS
    sdk.CoolerOFF.side_effect = lambda: calls.append("cooler off") or DRV_SUCCESS
    sdk.ShutDown.side_effect = lambda: calls.append("sdk closed") or DRV_SUCCESS
    sdk.GetTemperatureF.return_value = (DRV_TEMP_STABILIZED, float(COLD))

    yield SimpleNamespace(camera=camera, sdk=sdk, calls=calls)
    camera._detected = False  # so __del__ asks the SDK nothing


def test_newton_switches_off_and_stays_open_for_a_startup(newton):
    newton.camera.start_activity(NewtonActivities.CoolingDown)
    newton.camera.shutdown()
    assert newton.calls == ["cooler off", "shutdown ended"]
    assert newton.camera.activities == 0
    assert newton.camera.detected
    newton.sdk.SetTemperature.assert_not_called()


def test_newton_aborts_an_exposure_before_switching_off(newton):
    newton.camera.start_activity(NewtonActivities.Acquiring)
    newton.camera.start_activity(NewtonActivities.Exposing)
    newton.sdk.AbortAcquisition.side_effect = lambda: newton.calls.append("abort") or DRV_SUCCESS
    newton.camera.shutdown()
    assert newton.calls == ["abort", "cooler off", "shutdown ended"]


def test_newton_close_shuts_the_sdk_down_once(newton):
    newton.camera.close()
    newton.camera.close()
    assert newton.calls == ["sdk closed"]


def test_newton_close_waits_for_the_frame_being_saved(newton):
    newton.camera.await_activity_clear = lambda activity, timeout: newton.calls.append(activity.name)
    newton.camera.close()
    assert newton.calls == ["ReadingOut", "sdk closed"]


# --- the exit ----------------------------------------------------------------------------


def test_the_service_closes_the_sdk_after_shutting_down():
    """At the source: `app` and `spec` cannot be imported off the spectrograph machine."""
    tree = ast.parse((SRC / "app.py").read_text(encoding="utf-8"))
    lifespan = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    lines = {
        n.func.attr: n.lineno for n in ast.walk(lifespan) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    assert lines["shutdown"] < lines["flush"] < lines["close"]
