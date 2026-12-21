from __future__ import annotations

import time
from typing import TYPE_CHECKING

from common.activities import CalibrationLampActivities
from common.config import Config
from common.dlipowerswitch import OutletDomain, SwitchedOutlet
from common.interfaces.components import Component
from common.models.statuses import CalibrationLampStatus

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
