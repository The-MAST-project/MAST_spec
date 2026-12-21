"""A calibration lamp is detected when its power switch is and has the lamp's outlet.

The lamp is built without its constructor (which reads the configuration and drives the outlet),
around a stand-in power switch: only what `detected` reads -- `detected` and `outlet_names`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from calibration.lamp import CalibrationLamp
from common.activities import Activities, CalibrationLampActivities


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


def _recording(lamp, *, on: bool) -> list[str]:
    """Replace the outlet's switching with a record of what was asked."""
    calls: list[str] = []
    lamp.is_on = lambda: on  # type: ignore[method-assign]
    lamp.power_on = lambda: calls.append("on")  # type: ignore[method-assign]
    lamp.power_off = lambda: calls.append("off")  # type: ignore[method-assign]
    return calls


@pytest.mark.parametrize(("on", "expected"), [(True, ["off"]), (False, [])])
def test_startup_leaves_the_lamp_dark(on, expected):
    lamp = _lamp()
    calls = _recording(lamp, on=on)
    lamp.startup()
    assert calls == expected


@pytest.mark.parametrize(("on", "expected"), [(True, ["off"]), (False, [])])
def test_a_new_lamp_starts_dark(monkeypatch, on, expected):
    import calibration.lamp as module

    calls: list[str] = []

    def fake_outlet(self, domain, outlet_name, **_):
        self.outlet_names = [outlet_name]

    monkeypatch.setattr(module.Component, "__init__", lambda self, activities: Activities.__init__(self))
    monkeypatch.setattr(module.SwitchedOutlet, "__init__", fake_outlet)
    monkeypatch.setattr(module.CalibrationLamp, "is_on", lambda self: on)
    monkeypatch.setattr(module.CalibrationLamp, "power_on", lambda self: calls.append("on"))
    monkeypatch.setattr(module.CalibrationLamp, "power_off", lambda self: calls.append("off"))

    module.CalibrationLamp(name="ThAr")
    assert calls == expected
