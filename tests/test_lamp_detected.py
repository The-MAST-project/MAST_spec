"""A calibration lamp is detected when its power switch is and has the lamp's outlet.

The lamp is built without its constructor (which reads the configuration and drives the outlet),
around a stand-in power switch: only what `detected` reads -- `detected` and `outlet_names`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from calibration.lamp import CalibrationLamp
from common import activities
from common.activities import Activities, CalibrationLampActivities


@pytest.fixture(autouse=True)
def notifications(monkeypatch):
    """What `start_activity` / `end_activity` announce, instead of the real `Notifier` (which reads the machine's config)."""
    sent: list[Any] = []
    monkeypatch.setattr(activities, "Notifier", lambda: SimpleNamespace(ui_notification=sent.append))
    return sent


def _lamp(
    name: str = "ThAr", *, switch_detected: bool = True, outlets: tuple[str, ...] = ("ThArLamp", "qThLamp"), on: bool = False
):
    lamp = object.__new__(CalibrationLamp)
    Activities.__init__(lamp)
    lamp.activities = CalibrationLampActivities(0)
    lamp._name = name
    lamp.outlet_names = [f"{name}Lamp"]
    lamp.power_switch = SimpleNamespace(detected=switch_detected, outlet_names=list(outlets))
    lamp.is_on = lambda: on  # type: ignore[method-assign]
    return lamp


def test_detected_when_the_switch_is_and_has_the_lamps_outlet():
    assert _lamp().detected is True


@pytest.mark.parametrize("name", ["ThAr", "qTh"])
def test_each_lamp_looks_for_its_own_outlet(name):
    assert _lamp(name).detected is True
    assert _lamp(name, outlets=("ThArWheel",)).detected is False


def test_not_detected_when_the_switch_is_not():
    assert _lamp(switch_detected=False).detected is False


def test_not_detected_when_the_switch_has_no_such_outlet():
    assert _lamp(outlets=("qThLamp",)).detected is False


def test_not_detected_without_a_power_switch():
    lamp = _lamp()
    lamp.power_switch = None
    assert lamp.detected is False


@pytest.mark.parametrize("on", [True, False])
def test_a_lamp_that_is_off_is_still_detected_and_operational(on):
    lamp = _lamp(on=on)
    assert lamp.detected is True
    assert lamp.operational is True
    assert lamp.why_not_operational == []
    assert lamp.status.powered is on


def test_operational_follows_detected():
    for lamp in (_lamp(switch_detected=False), _lamp(outlets=()), _lamp()):
        assert lamp.operational is lamp.detected


def test_the_reason_names_what_is_missing():
    assert "has no outlet named 'ThArLamp'" in _lamp(outlets=("qThLamp",)).why_not_operational[0]
    assert "not detected" in _lamp(switch_detected=False).why_not_operational[0]


def test_the_status_carries_the_lamps_activities():
    lamp = _lamp()
    status = lamp.status
    assert status.detected is True
    assert status.operational is True
    assert status.activities == 0


class _Outlet:
    """The lamp's outlet, as far as `on_or_off` sees it: it can be asked, and it can be read."""

    def __init__(self, lamp, *, lit: bool, reachable: bool = True):
        self.lit = lit
        self.reachable = reachable
        self.asked: list[bool] = []
        lamp.power_on_or_off = self.ask  # type: ignore[method-assign]
        lamp.is_on = lambda: self.lit  # type: ignore[method-assign]

    def ask(self, new_state: bool):
        self.asked.append(new_state)
        if self.reachable:
            self.lit = new_state


def test_lighting_the_lamp_starts_the_on_activity():
    lamp = _lamp()
    outlet = _Outlet(lamp, lit=False)
    lamp.on_or_off(True)
    assert outlet.asked == [True]
    assert lamp.is_active(CalibrationLampActivities.On)
    assert lamp.status.activities == int(CalibrationLampActivities.On)
    assert lamp.status.activities_verbal == ["On"]


def test_putting_the_lamp_out_ends_the_on_activity():
    lamp = _lamp()
    outlet = _Outlet(lamp, lit=False)
    lamp.on_or_off(True)
    lamp.on_or_off(False)
    assert outlet.asked == [True, False]
    assert not lamp.is_active(CalibrationLampActivities.On)
    assert lamp.status.activities == 0


def test_lighting_a_lit_lamp_does_not_restart_the_activity():
    lamp = _lamp()
    _Outlet(lamp, lit=False)
    lamp.on_or_off(True)
    started = lamp.timings[CalibrationLampActivities.On]
    lamp.on_or_off(True)
    assert lamp.timings[CalibrationLampActivities.On] is started


def test_the_ui_is_told_the_lamp_is_on_at_its_place_in_the_status(notifications):
    lamp = _lamp("qTh")
    _Outlet(lamp, lit=False)
    lamp.on_or_off(True)
    assert [n.path for n in notifications] == [["lamps", "qTh", "activities_verbal"]]
    assert notifications[0].value == ["On"]


def test_putting_out_a_lamp_that_is_out_is_harmless():
    lamp = _lamp()
    _Outlet(lamp, lit=False)
    lamp.on_or_off(False)
    assert not lamp.is_active(CalibrationLampActivities.On)


def test_a_switch_that_cannot_be_reached_leaves_the_lamp_and_its_activity_as_they_were():
    lamp = _lamp()
    outlet = _Outlet(lamp, lit=False, reachable=False)
    lamp.on_or_off(True)
    assert outlet.asked == [True]
    assert not lamp.is_active(CalibrationLampActivities.On)

    outlet.lit = True
    lamp.on_or_off(True)  # lit, and now seen to be
    outlet.reachable = False
    lamp.on_or_off(False)  # cannot be put out
    assert lamp.is_active(CalibrationLampActivities.On)


@pytest.mark.parametrize(("lit", "expected"), [(True, [False]), (False, [])])
def test_startup_leaves_the_lamp_dark(lit, expected):
    lamp = _lamp()
    outlet = _Outlet(lamp, lit=lit)
    lamp.startup()
    assert outlet.asked == expected
    assert outlet.lit is False


@pytest.mark.parametrize(("lit", "expected"), [(True, [False]), (False, [])])
def test_shutdown_puts_the_lamp_out(lit, expected):
    lamp = _lamp()
    outlet = _Outlet(lamp, lit=lit)
    lamp.shutdown()
    assert outlet.asked == expected


@pytest.mark.parametrize(("lit", "expected"), [(True, [False]), (False, [])])
def test_a_new_lamp_starts_dark(monkeypatch, lit, expected):
    import calibration.lamp as module

    def fake_outlet(self, domain, outlet_name, **_):
        self.outlet_names = [outlet_name]

    monkeypatch.setattr(module.Component, "__init__", lambda self, activities: Activities.__init__(self))
    monkeypatch.setattr(module.SwitchedOutlet, "__init__", fake_outlet)
    state = {"lit": lit, "asked": []}

    def ask(self, new_state):
        state["asked"].append(new_state)
        state["lit"] = new_state

    monkeypatch.setattr(module.CalibrationLamp, "is_on", lambda self: state["lit"])
    monkeypatch.setattr(module.CalibrationLamp, "power_on_or_off", ask)

    module.CalibrationLamp(name="ThAr")
    assert state["asked"] == expected


def test_nothing_outside_the_lamp_switches_it_directly():
    """Clients use `on_or_off`; the outlet's own `power_on` / `power_off` would leave the activity behind."""
    here = Path(__file__).resolve().parents[1]
    for name in ("spec.py", "highspec.py", "deepspec.py"):
        for number, line in enumerate((here / name).read_text().splitlines(), start=1):
            if "lamp" in line.lower() and any(call in line for call in (".power_on", ".power_off", ".power_on_or_off")):
                pytest.fail(f"{name}:{number} switches a lamp directly: {line.strip()}")
