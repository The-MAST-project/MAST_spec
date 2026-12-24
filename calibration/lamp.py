from __future__ import annotations

import time
from typing import TYPE_CHECKING

from fastapi import APIRouter

from common.activities import CalibrationLampActivities
from common.canonical import CanonicalResponse, CanonicalResponse_Ok
from common.config import Config
from common.const import Const
from common.dlipowerswitch import OutletDomain, SwitchedOutlet
from common.endpoints import Completion, Tier, add_api_route, endpoint
from common.interfaces.components import Component
from common.models.statuses import CalibrationLampStatus
from common.spec import WheelNames as LampName  # each lamp has a filter wheel of the same name

if TYPE_CHECKING:
    from spec import Spec


class CalibrationLamp(Component, SwitchedOutlet):
    def __init__(self, name: str, spec: Spec | None = None):
        self._name = name
        self.spec = spec
        Component.__init__(self, CalibrationLampActivities)

        SwitchedOutlet.__init__(self, domain=OutletDomain.SpecOutlets, outlet_name=f"{self.name}Lamp")
        # A lamp is lit only for a calibration or an autofocus that asks for it, so it starts dark.
        if self.is_on():
            self.on_or_off(False)
        self._was_shut_down = False

    def __repr__(self):
        return f"<Lamp>(name={self.name})"

    @property
    def conf(self):
        """The lamps' configuration.

        Live: read from the configuration on every access, so an edit in the database
        reaches the running service through the change stream, not at the next restart.
        """
        return Config().get_specs().lamps

    @property
    def detected(self) -> bool:
        """The power switch was detected and it has this lamp's outlet (`<name>Lamp`, e.g. `ThArLamp`).

        Whether the lamp is lit is `powered`, not `detected`: a lamp that is off is still there.
        """
        return (
            self.power_switch is not None
            and self.power_switch.detected
            and self.outlet_names[0] in self.power_switch.outlet_names
        )

    @property
    def connected(self) -> bool:
        return self.is_on()

    @property
    def was_shut_down(self) -> bool:
        return self._was_shut_down

    @property
    def status(self) -> CalibrationLampStatus:
        return CalibrationLampStatus(
            powered=self.is_on(),
            detected=self.detected,
            operational=self.operational,
            why_not_operational=self.why_not_operational,
            activities=self.activities,
            activities_verbal=self.activities_verbal,
        )

    @property
    def operational(self) -> bool:
        return self.detected

    @property
    def why_not_operational(self) -> list[str]:
        if self.power_switch is None:
            return ["power switch not detected"]
        if not self.power_switch.detected:
            return [f"{self.name}: {self.power_switch} not detected"]
        if self.outlet_names[0] not in self.power_switch.outlet_names:
            return [f"{self.name}: {self.power_switch} has no outlet named '{self.outlet_names[0]}'"]
        return []

    def on_or_off(self, onoff: bool):
        """Light the lamp, or put it out; `CalibrationLampActivities.On` is set for as long as it is lit.

        The one way to switch a lamp: going to the outlet directly would leave the activity -- and so
        the status the GUI shows -- out of step with the lamp. The activity follows what the outlet
        reports once asked, not what was asked: a switch that cannot be reached leaves the lamp as it was.
        """
        self.power_on_or_off(onoff)
        if self.is_on():
            self.start_activity(CalibrationLampActivities.On, existing_ok=True)
        else:
            self.end_activity(CalibrationLampActivities.On)

    def startup(self):
        if self.is_on():
            self.on_or_off(False)
        self._was_shut_down = False

    def shutdown(self):
        if self.is_on():
            self.on_or_off(False)
        self._was_shut_down = True

    @property
    def is_shutting_down(self) -> bool:
        return False  # lamp does not have a shutdown procedure, so never report as shutting down

    def powerdown(self):
        if not self._was_shut_down:
            self.shutdown()
        while self.is_shutting_down:
            time.sleep(0.1)

        if self.is_on():
            self.on_or_off(False)

    def abort(self):
        pass

    @property
    def name(self) -> str:
        return self._name


class CalibrationLamps:
    """The operator's routes to the spectrograph's lamps, each named by `lamp_name`."""

    def __init__(self, spec: Spec):
        self.spec = spec

    def find_lamp(self, lamp_name: LampName) -> CalibrationLamp:
        return next(lamp for lamp in self.spec.lamps if lamp.name == lamp_name)

    @endpoint(tier=Tier.OPERATION, methods=("GET",), completion=Completion.IMMEDIATE)
    def get_lamp_status(self, lamp_name: LampName) -> CanonicalResponse:
        """`powered` is true when the lamp's power outlet reads on; false also covers an outlet that could not be read."""
        return CanonicalResponse(value=self.find_lamp(lamp_name).status)

    @endpoint(tier=Tier.OPERATION, methods=("PUT",), completion=Completion.BLOCKING)
    def switch_lamp(self, lamp_name: LampName, onoff: bool) -> CanonicalResponse:
        """
        Light a calibration lamp (`onoff=true`) or put it out (`onoff=false`).

        Ok means that the power outlet was read back in the state asked for. It does not mean that
        the lamp has warmed up.

        Nothing puts a forgotten lamp out on a timer. The spectrograph's startup, shutdown and
        powerdown put out both lamps. A HighSpec assignment, autofocus and `/acquire` set the ThAr
        lamp; a DeepSpec assignment sets the qTh lamp. The manual expose endpoints leave both alone.

        Not refused during an autofocus, or a series that is not a plan's: switching the lamp then
        changes the frames being taken, and the run may switch it back.
        """
        lamp = self.find_lamp(lamp_name)
        if not lamp.operational:
            return CanonicalResponse(errors=lamp.why_not_operational)

        lamp.on_or_off(onoff)

        # Not is_on() / is_off(): each takes an outlet that could not be read for a dark one.
        assert lamp.power_switch is not None
        state = lamp.power_switch.get_outlet_state(lamp.outlet_names[0])
        asked = "on" if onoff else "off"
        if state is None:
            return CanonicalResponse(errors=[f"{lamp_name}: asked to go {asked}, but its power outlet could not be read"])
        if state is not onoff:
            return CanonicalResponse(errors=[f"{lamp_name}: asked to go {asked}, but its power outlet did not change"])
        return CanonicalResponse_Ok

    @property
    def api_router(self) -> APIRouter:
        base_path = Const().BASE_SPEC_PATH + "/lamps"
        router = APIRouter()
        add_api_route(router, base_path + "/status", endpoint=self.get_lamp_status, methods=["GET"])
        add_api_route(router, base_path + "/on_or_off", endpoint=self.switch_lamp, methods=["PUT"])
        return router
