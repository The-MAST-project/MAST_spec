"""`PUT /lamps/on_or_off` and `GET /lamps/status`: one calibration lamp, by name.

The router is served by a bare FastAPI app over lamps built without their constructor (which
reads the configuration and drives the outlet), so this needs neither a database nor a
spectrograph.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from calibration.lamp import CalibrationLamp, CalibrationLamps
from common import activities
from common.activities import Activities, CalibrationLampActivities
from common.const import Const
from common.endpoints import operation_area_tag

LAMPS = Const().BASE_SPEC_PATH + "/lamps"


@pytest.fixture(autouse=True)
def _silent_notifier(monkeypatch):
    """The real `Notifier` reads the machine's configuration."""
    monkeypatch.setattr(activities, "Notifier", lambda: SimpleNamespace(ui_notification=lambda _: None))


class _Switch:
    """A power switch with both lamps' outlets. `state` None: it answers, but not with a state."""

    def __init__(self):
        self.detected = True
        self.outlet_names = ["ThArLamp", "qThLamp"]
        self.states: dict[str, bool | None] = {"ThArLamp": False, "qThLamp": False}
        self.obeys = True
        self.dies_when_asked = False
        self.asked: list[tuple[str, bool]] = []

    def get_outlet_state(self, name: str) -> bool | None:
        return self.states[name] if self.detected else None

    def set_outlet_state(self, name: str, state: bool):
        self.asked.append((name, state))
        if self.dies_when_asked:
            self.detected = False
        elif self.obeys:
            self.states[name] = state


def _lamp(name: str, switch: _Switch) -> CalibrationLamp:
    lamp = object.__new__(CalibrationLamp)
    Activities.__init__(lamp)
    lamp.activities = CalibrationLampActivities(0)
    lamp._name = name
    lamp.outlet_names = [f"{name}Lamp"]
    lamp.group_name = None
    lamp.power_switch = switch  # type: ignore[assignment]
    lamp.delay_after_on = 0
    return lamp


@pytest.fixture
def switch() -> _Switch:
    return _Switch()


@pytest.fixture
def client(switch) -> TestClient:
    lamps = [_lamp("ThAr", switch), _lamp("qTh", switch)]
    app = FastAPI()
    app.include_router(CalibrationLamps(SimpleNamespace(lamps=lamps)).api_router)  # type: ignore[arg-type]
    return TestClient(app)


def _switch_lamp(client: TestClient, name: str, onoff: bool) -> dict:
    response = client.put(f"{LAMPS}/on_or_off", params={"lamp_name": name, "onoff": onoff})
    assert response.status_code == 200
    return response.json()


def _status(client: TestClient, name: str) -> dict:
    return client.get(f"{LAMPS}/status", params={"lamp_name": name}).json()["value"]


@pytest.mark.parametrize("name, other", [("ThAr", "qTh"), ("qTh", "ThAr")])
def test_each_lamp_is_switched_alone(client, switch, name, other):
    assert not _switch_lamp(client, name, True)["errors"]
    assert switch.asked == [(f"{name}Lamp", True)]
    assert _status(client, name)["powered"] is True
    assert _status(client, name)["activities_verbal"] == ["On"]
    assert _status(client, other)["powered"] is False

    assert not _switch_lamp(client, name, False)["errors"]
    assert _status(client, name)["powered"] is False


def test_asking_for_the_state_it_is_in_is_ok(client, switch):
    assert not _switch_lamp(client, "ThAr", False)["errors"]
    assert switch.asked == []


def test_an_unknown_lamp_is_refused(client, switch):
    response = client.put(f"{LAMPS}/on_or_off", params={"lamp_name": "HgAr", "onoff": True})
    assert response.status_code == 422
    assert switch.asked == []


@pytest.mark.parametrize("onoff", [True, False])
def test_an_undetected_switch_is_an_error(client, switch, onoff):
    switch.detected = False
    assert "not detected" in _switch_lamp(client, "ThAr", onoff)["errors"][0]
    assert switch.asked == []


@pytest.mark.parametrize("onoff", [True, False])
def test_an_outlet_that_does_not_change_is_an_error(client, switch, onoff):
    switch.states["ThArLamp"] = not onoff
    switch.obeys = False
    assert _switch_lamp(client, "ThAr", onoff)["errors"]


@pytest.mark.parametrize("onoff", [True, False])
def test_a_switch_lost_while_asked_is_an_error(client, switch, onoff):
    """An unread outlet is neither lit nor dark: switching off must not take it for dark."""
    switch.states["ThArLamp"] = not onoff
    switch.dies_when_asked = True
    assert "could not be read" in _switch_lamp(client, "ThAr", onoff)["errors"][0]


@pytest.mark.parametrize("onoff", [True, False])
def test_a_detected_switch_that_gives_no_state_is_an_error(client, switch, onoff):
    switch.states["ThArLamp"] = None
    switch.obeys = False
    assert "could not be read" in _switch_lamp(client, "ThAr", onoff)["errors"][0]


def test_the_routes_file_under_their_own_operator_area(client):
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    assert paths[f"{LAMPS}/on_or_off"]["put"]["tags"] == [operation_area_tag("lamps")]
    assert paths[f"{LAMPS}/status"]["get"]["tags"] == [operation_area_tag("lamps")]
