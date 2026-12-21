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
            self.power_off()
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

    def startup(self):
        if self.is_on():
            self.power_off()
        self._was_shut_down = False

    def shutdown(self):
        if self.is_on():
            self.power_off()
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
            self.power_off()

    def abort(self):
        pass

    @property
    def name(self) -> str:
        return self._name
