from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from threading import Thread
from typing import Annotated

from fastapi import APIRouter, Query

import cooling.chiller
from calibration.lamp import CalibrationLamp
from common.activities import StageActivities
from common.canonical import CanonicalResponse, CanonicalResponse_Ok

# from common.config import Config
from common.const import Const
from common.dlipowerswitch import (
    DliPowerSwitch,
    OutletDomain,
    PowerSwitchFactory,
    SwitchedOutlet,
)
from common.endpoints import Tier, add_api_route, endpoint, register_component_endpoints
from common.interfaces.components import Component
from common.mast_logging import get_logger
from common.models.assignments import (
    AssignmentNotification,
    SpectrographAssignment,
)
from common.models.latest import LatestSpecExposure, LatestSpecRecords
from common.models.plans import PlanStage
from common.models.spectrographs import SpectrographModel
from common.models.statuses import SpecStatus
from common.notifications import Notifier
from common.spec import (
    Disperser,
    GratingNames,
    SpecAcquisitionSettings,
    SpecActivities,
    SpecExposureSettings,
    SpecId,
    SpecInstruments,
    SpecName,
)
from common.utils import function_name
from deepspec import Deepspec
from filter_wheel.wheel import FilterWheels, Wheel
from highspec import Highspec
from shutter.uniblitz import UniblitzController
from stage.stage import StageController

# The Newton HighSpec camera must be switched on before the Newton.startup() is called
highspec_outlet = SwitchedOutlet(domain=OutletDomain.SpecOutlets, outlet_name="Highspec")
assert highspec_outlet.power_switch is not None
if highspec_outlet.power_switch.detected and highspec_outlet.is_off():
    highspec_outlet.power_on()


logger = get_logger(__name__)


class Spec(Component):
    """
    The main spectrograph object, managing the actual specs (deep and high), filter wheels, filters,
      stages, power switches, etc.
    """

    _instance: Spec | None = None
    _initialized: bool = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        Component.__init__(self, SpecActivities)
        self.logger = get_logger("spec")
        #: The plan this spectrograph works for, under `SpecActivities.ExecutingPlan` (claim_plan).
        self.plan_id: str | None = None
        #: The latest exposure series, `SpecStatus.latest.exposure`: a plan's or batch's
        #: (`execute_assignment`) or an operator's (`acquire`). None before the first.
        self.latest_exposure: LatestSpecExposure | None = None
        self.power_switches: list[DliPowerSwitch] = [
            PowerSwitchFactory.get_instance("mast-spec-ps1"),
            PowerSwitchFactory.get_instance("mast-spec-ps2"),
        ]
        self.deepspec = Deepspec(self)
        self.highspec = Highspec(self)

        # convenience fields for the stages
        stage_controller = StageController(self)
        self.fiber_stage = stage_controller.fiber_stage
        self.disperser_stage = stage_controller.disperser_stage
        self.focusing_stage = stage_controller.focusing_stage

        self.wheels: list[Wheel] = FilterWheels(spec=self).wheels
        self.thar_wheel = next(w for w in self.wheels if w.name == "ThAr")

        self.chiller = cooling.chiller.Chiller()
        self.lamps: list[CalibrationLamp] = [
            CalibrationLamp(name="ThAr", spec=self),
            CalibrationLamp(name="qTh", spec=self),
        ]
        self.thar_lamp = next(lamp for lamp in self.lamps if lamp.name == "ThAr")

        self.highspec_shutter = UniblitzController(spec=self, outlet_name="HighShutter")
        self.deepspec_shutter = UniblitzController(spec=self, outlet_name="DeepShutter")

        self.components_dict: dict[str, Component | list[Component]] = {  # type: ignore
            "chiller": self.chiller,
            "power_switches": self.power_switches,
            "lamps": self.lamps,
            "deepspec": self.deepspec if hasattr(self, "deepspec") else None,
            "highspec": self.highspec if hasattr(self, "highspec") else None,
            "stages": stage_controller.stages,
            "wheels": self.wheels,
            "shutters": [self.highspec_shutter, self.deepspec_shutter],
        }

        self.components = []
        for v in self.components_dict.values():
            if isinstance(v, list):
                for item in v:
                    self.components.append(item)
            else:
                self.components.append(v)

        self.highspec_exposure_seconds = 15
        self.deepspec_exposure_seconds = 10

        self._name = "spec"

        # startup() dispatches onto this thread rather than running inline; the lock
        # guards against a second /spec/startup landing while the first is in flight.
        self._startup_thread: Thread | None = None
        self._startup_lock = threading.Lock()
        self.startup_join_timeout_seconds = 30

        self._was_shut_down = False
        self._initialized = True

    @property
    def detected(self) -> bool:
        return all(comp.detected for comp in self.components)

    @property
    def connected(self):
        return all(comp.connected for comp in self.components)

    @property
    def was_shut_down(self):
        return all(comp.was_shut_down for comp in self.components)

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value):
        self._name = value

    def status(self) -> SpecStatus:
        ret = self.traverse_components_and_return("status")
        ret |= {
            "powered": True,
            "detected": True,
            "activities": self.activities,
            "activities_verbal": self.activities_verbal,
            "operational": self.operational,
            "why_not_operational": self.why_not_operational,
            "plan_id": self.plan_owner,
            "latest": LatestSpecRecords(exposure=self.latest_exposure),
        }
        return SpecStatus(**ret)

    def startup(self):
        """
        Dispatch the component startup sequence onto a worker thread and return.

        Startup is hardware-bound and serial: across every component it connects to
        camera servers, powers outlets, unparks stages and starts cool-downs. Run
        inline it blocks whoever called it -- which is either the ASGI lifespan, so
        uvicorn accepts no request at all until the last camera answers, or an HTTP
        worker serving PUT /spec/startup. A camera server with another client
        attached does not answer at all, and that has already cost a whole service
        start (MAST_spec#87).

        Neither caller needs the result. The long operations dispatch already: they
        set an activity flag and their RepeatTimer clears it on arrival. So /status
        is where startup progress is read, and it is reachable immediately --
        SpecActivities.StartingUp is set for the duration, and `operational` stays
        False until the components themselves say otherwise.

        Calling this while a startup is already in flight is a no-op.
        """
        with self._startup_lock:
            if self._startup_thread is not None and self._startup_thread.is_alive():
                self.logger.info("startup already in progress, ignoring")
                return

            # Set before dispatching, not after: the moment startup begins the spec is
            # no longer in the shut-down state, whatever the components report meanwhile.
            self._was_shut_down = False
            self.start_activity(SpecActivities.StartingUp)

            # Daemon, so a component blocked in an SDK call that never returns cannot
            # keep the interpreter alive at exit (see RepeatTimer, MAST_common#106).
            self._startup_thread = Thread(name="spec-startup", target=self._startup_worker, daemon=True)
            self._startup_thread.start()

    def _startup_worker(self):
        try:
            # isolate_failures: one component that cannot start must not cost the others
            # theirs. Each failure is logged there and the traverse continues; the outer
            # guard here is for anything the traverse itself raises, which on a worker
            # thread nothing else would ever see.
            self.traverse_components_and_call("startup", isolate_failures=True)
        except Exception:
            self.logger.exception("startup failed")
        finally:
            self.end_activity(SpecActivities.StartingUp)

    def shutdown(self):
        # A startup still in flight would otherwise traverse the same components
        # concurrently with this shutdown. Give it a bounded chance to finish; if it
        # does not, shut down anyway -- the thread is a daemon and the components are
        # individually responsible for their own state.
        thread = self._startup_thread
        if thread is not None and thread.is_alive():
            self.logger.info("waiting for in-flight startup before shutting down...")
            thread.join(timeout=self.startup_join_timeout_seconds)
            if thread.is_alive():
                self.logger.warning(
                    f"startup still running after {self.startup_join_timeout_seconds}s, shutting down anyway"
                )

        # Or an exposure loop would take its aborted exposure for a failed one and start the next.
        self.cancel_series()
        # isolate_failures: one component that cannot shut down must not leave a cooler running.
        self.traverse_components_and_call("shutdown", isolate_failures=True)
        self._was_shut_down = True

    @property
    def is_shutting_down(self) -> bool:
        return any(comp.is_shutting_down for comp in self.components)

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    def powerdown(self):
        if not self._was_shut_down:
            logger.info("powerdown called without shutdown - calling shutdown first...")
            self.shutdown()
            time.sleep(3)

        if any(comp for comp in self.components if comp is not None and comp.is_active(SpecActivities.ShuttingDown)):
            logger.info("waiting for components to finish shutting down before powering down...")
            while any(comp for comp in self.components if comp is not None and comp.is_shutting_down):
                time.sleep(0.5)
            logger.info("components finished shutting down, proceeding with powerdown")

        for comp in self.components:
            if comp is not self.chiller:
                comp.powerdown()

        # Last, and only once the cameras are off: a cooler running without its chiller overheats.
        cameras = [*self.deepspec.enabled_cameras, self.highspec.camera]
        if all(cam.is_off() and cam.power_switch is not None and cam.power_switch.detected for cam in cameras):
            self.chiller.powerdown()
        else:
            logger.error("leaving the chiller on: a camera is not confirmed powered off")

    def abort(self):
        # First: an exposure loop that sees its exposure aborted must find the series
        # cancelled, or it would take that for a failed exposure and go on to the next.
        self.cancel_series()
        try:
            self.traverse_components_and_call("abort")
        finally:
            # Last, after every component was asked to stop: the spectrograph no longer works
            # for the plan (plans/control_acquisition_design.md 6.6).
            self.release_plan()

    def cancel_series(self, instrument: str | None = None) -> None:
        """Stop the running exposure series -- on ``instrument`` only, when given -- before
        its next exposure. A failed exposure does not stop a series; an abort does."""
        latest = self.latest_exposure
        if latest is not None and latest.running and instrument in (None, latest.instrument):
            latest.cancel()

    # --- the plan token (plans/control_acquisition_design.md 6.6) -------------------------

    @property
    def plan_owner(self) -> str | None:
        """The plan the spectrograph works for, or None. What the refusal middleware asks."""
        return self.plan_id if self.is_active(SpecActivities.ExecutingPlan) else None

    def claim_plan(self, plan_id: str | None) -> None:
        """Work for ``plan_id``: raise `ExecutingPlan` and keep the token, until the plan's
        products are made (`do_execute_assignment` ends it) or an abort releases it."""
        if plan_id is None:
            return
        self.plan_id = plan_id
        if not self.is_active(SpecActivities.ExecutingPlan):
            self.start_activity(SpecActivities.ExecutingPlan, details=[plan_id])

    def release_plan(self) -> None:
        if self.is_active(SpecActivities.ExecutingPlan):
            self.end_activity(SpecActivities.ExecutingPlan)
        self.plan_id = None

    def traverse_components_and_call(self, method_name: str, isolate_failures: bool = False):
        """
        Call `method_name` on every component.

        With isolate_failures, a component that raises is logged and the traverse
        carries on to the next one. Startup uses it: the point of coming up degraded
        is that a chiller which cannot be reached does not also cost you the cameras
        and the wheels. Shutdown uses it so that every cooler gets switched off. Abort
        keeps the default, where an exception propagates to the caller.
        """
        op = function_name()

        def call(comp, key: str):
            if not isolate_failures:
                getattr(comp, method_name)()
                return
            try:
                getattr(comp, method_name)()
            except Exception:
                # Logged rather than raised, so the remaining components still get their
                # turn. The component reports its own condition through why_not_operational.
                self.logger.exception(f"{op}: {key=}, {method_name=} - component raised, continuing")

        for key, component in self.components_dict.items():
            if isinstance(component, list):
                for comp in component:
                    if comp:
                        call(comp, key)
                    else:
                        self.logger.error(f"{op}: {key=}, {method_name=} - component is None")
            elif component is None:
                self.logger.error(f"{op}: {key=}, {method_name=} - component is None")
            else:
                call(component, key)

    def traverse_components_and_return(self, method_name: str) -> dict:
        op = function_name()

        ret = {}
        for key, component in self.components_dict.items():
            if component is None:
                ret[key] = None
                continue

            if isinstance(component, list):
                if len(component) == 0:
                    ret[key] = []
                    continue

                ret[key] = {}
                name = ""
                for comp in component:
                    if comp is None:
                        ret[key] = None
                        continue

                    if isinstance(comp.name, str) or callable(comp.name):
                        name = comp.name
                    try:
                        result = getattr(comp, method_name)
                        ret[key][name] = result() if callable(result) else result
                    except Exception as e:  # noqa: BLE001 -- cannot be avoided because we want to continue traversing the components even if one fails
                        self.logger.error(f"exception: {e} ({comp=}, {method_name=})")
            elif component is not None:
                ret[key] = getattr(component, method_name)()
            else:
                self.logger.error(f"{op}: {key=}, {method_name=} - component is None")
        return ret

    @property
    def _counted_components(self) -> list[Component]:
        """The components whose condition decides whether the spectrograph is operational.

        The filter wheels are not installed, so they are left out of both `operational` and
        `why_not_operational` -- leaving them in one but not the other would report "not
        operational" with no reason. Put them back here when they are installed.
        """
        return [comp for comp in self.components if comp not in self.wheels]

    @property
    def operational(self) -> bool:
        return all(component.operational for component in self._counted_components)

    @property
    def why_not_operational(self) -> list[str]:
        ret = []
        for comp in self._counted_components:
            if comp is None:
                continue
            ret.extend(comp.why_not_operational)
        return ret

    def do_acquire(self, acquisition_settings: SpecAcquisitionSettings, latest: LatestSpecExposure | None = None):
        """
        Performs the actual acquisition (running in a separate thread)
        Should be called after the required resources where checked and found operational.
        :return:
        """
        # This runs on its own thread, where an escaping exception reaches only a stderr
        # nobody reads, and used to leave `Acquiring` and `Exposing` raised for good.
        try:
            self._acquire(acquisition_settings, latest)
        except Exception as e:
            self.logger.exception(f"{function_name()}: the acquisition failed")
            if latest is not None:
                latest.fail(f"acquire: {e}")
        finally:
            self.end_activity(SpecActivities.Positioning)
            self.end_activity(SpecActivities.Exposing)
            self.end_activity(SpecActivities.Acquiring)
            if latest is not None:
                latest.finish_series()
                latest.write()

    def _acquire(self, acquisition_settings: SpecAcquisitionSettings, latest: LatestSpecExposure | None):
        self.start_activity(SpecActivities.Acquiring)

        self.thar_lamp.on_or_off(acquisition_settings.lamp_on)
        #
        # NOTE:
        #  The positioning activity is started only once, to preserve timings
        #
        if acquisition_settings.spec == SpecId.Highspec:
            #
            # A Highspec acquisition
            #
            assert self.fiber_stage is not None
            assert self.disperser_stage is not None
            assert self.focusing_stage is not None
            assert acquisition_settings.grating is not None

            if self.fiber_stage.at_preset != "highspec":
                self.start_activity(SpecActivities.Positioning)
                self.fiber_stage.move_to_preset("Highspec")

            if self.disperser_stage.at_preset != acquisition_settings.grating:
                self.start_activity(SpecActivities.Positioning, existing_ok=True)
                self.disperser_stage.move_to_preset(acquisition_settings.grating)

            if self.focusing_stage.at_preset != acquisition_settings.grating:
                self.start_activity(SpecActivities.Positioning, existing_ok=True)
                self.focusing_stage.move_to_preset(acquisition_settings.grating)

            assert acquisition_settings.filter_name is not None
            if acquisition_settings.lamp_on and not self.thar_wheel.at_filter(acquisition_settings.filter_name):
                self.start_activity(SpecActivities.Positioning, existing_ok=True)
                self.thar_wheel.move_to_filter(acquisition_settings.filter_name)

            if self.is_active(SpecActivities.Positioning):
                while any(
                    comp.is_moving
                    for comp in [
                        self.fiber_stage,
                        self.focusing_stage,
                        self.disperser_stage,
                        self.thar_wheel,
                    ]
                ):
                    time.sleep(0.5)
                self.end_activity(SpecActivities.Positioning)
        else:
            #
            # A Deepspec acquisition
            #
            if self.fiber_stage is not None and self.fiber_stage.at_preset != "deepspec":
                self.start_activity(SpecActivities.Positioning)
                self.fiber_stage.move_to_preset("deepspec")
                while self.fiber_stage.is_moving:
                    time.sleep(0.5)
                self.end_activity(SpecActivities.Positioning)

        assert acquisition_settings.output_folder is not None
        image_full_path = Path(acquisition_settings.output_folder) / f"{acquisition_settings.spec}"

        exposure_settings = SpecExposureSettings(
            exposure_duration=acquisition_settings.exposure_duration,
            number_of_exposures=acquisition_settings.number_of_exposures,
            x_binning=acquisition_settings.x_binning,
            y_binning=acquisition_settings.y_binning,
            image_full_name=str(image_full_path),
        )

        selected_spec = self.highspec if acquisition_settings.spec == SpecId.Highspec else self.deepspec
        self.start_activity(SpecActivities.Exposing)
        assert acquisition_settings.number_of_exposures is not None
        if acquisition_settings.number_of_exposures > 1:
            for i in range(acquisition_settings.number_of_exposures):
                if latest is not None and latest.cancelled:
                    self.logger.info(f"acquire: aborted before exposure #{i}")
                    break
                # One failed exposure does not end the series: it is recorded, and the next
                # one is tried. An abort does end it.
                try:
                    exposure_settings.number_in_sequence = i
                    selected_spec.start_acquisition(exposure_settings)
                    while selected_spec.is_working:
                        time.sleep(2)
                    if latest is not None:
                        latest.frame_saved()
                except Exception as e:
                    if latest is not None and latest.cancelled:
                        break
                    self.logger.exception(f"acquire: exposure #{i} failed")
                    if latest is not None:
                        latest.fail(f"acquire: exposure #{i}: {e}")
        else:
            exposure_settings.number_in_sequence = None
            selected_spec.start_acquisition(exposure_settings)
            while selected_spec.is_working:
                time.sleep(2)
            if latest is not None:
                latest.frame_saved()

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    def acquire(
        self,
        spec_name: SpecName,
        exposure_duration: float,
        lamp_on: bool,
        number_of_exposures: int = 1,
        disperser: Disperser | None = None,
        filter_name: str | None = None,
        x_binning: int = 1,
        y_binning: int = 1,
        output_folder: str | None = None,
    ):
        """
        # Performs a spec acquisition
        * spec_name - One of the two spectrographs
        * exposure_duration - in seconds
        * lamp_on - whether to turm the ThAr lamp ON
        * number_of_exposures - how many exposures to take
        * grating - relevant only for a Highspec acquisition
        * filter_name - choose the ThAr filter (only if the lamp is turned on)
        * x_binning - horizontal binning
        * y_binning - vertical binning
        * output_folder - generated by the controller software
        """
        acquisition_settings: SpecAcquisitionSettings = SpecAcquisitionSettings(
            spec_name=spec_name,
            lamp_on=lamp_on,
            exposure_duration=exposure_duration,
            filter_name=filter_name,
            number_of_exposures=number_of_exposures,
            grating=disperser,
            x_binning=x_binning,
            y_binning=y_binning,
            output_folder=output_folder,
        )
        self.start_activity(SpecActivities.Checking)
        errors = []
        if lamp_on and filter_name is None:
            errors.append("lamp is required to be ON but filter_name is None")
        if not self.operational:
            errors.append(self.why_not_operational)

        if errors:
            self.end_activity(SpecActivities.Checking)
            return CanonicalResponse(errors=errors)
        self.end_activity(SpecActivities.Checking)

        # The record before the run, so the first status read after this Ok describes it.
        self.latest_exposure = LatestSpecExposure(
            instrument=spec_name.lower(),  # as a plan names it
            exposure_duration=exposure_duration,
            number_of_exposures=number_of_exposures,
            lamp_on=lamp_on,
            filter=filter_name,
        ).begin(output_folder, self.plan_owner)
        threading.Thread(
            name="spec-acquisition", target=self.do_acquire, args=[acquisition_settings, self.latest_exposure]
        ).start()
        return CanonicalResponse_Ok

    def set_params(self, highspec_seconds: float, deepspec_seconds: float):
        self.highspec_exposure_seconds = highspec_seconds
        self.deepspec_exposure_seconds = deepspec_seconds

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    async def simulate_fiber(self, instrument: SpecInstruments) -> CanonicalResponse:
        if self.fiber_stage is None:
            return CanonicalResponse(errors=["Fiber stage not available"])

        self.fiber_stage.start_activity(
            StageActivities.Moving,
            details=[f"to {instrument}"],
            data={"target": {"value": instrument}},
        )
        await asyncio.sleep(2.5)  # Simulate the time taken to move the fiber stage
        self.fiber_stage.end_activity(StageActivities.Moving)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    async def simulate_disperser(self, grating: GratingNames) -> CanonicalResponse:
        if self.disperser_stage is None:
            return CanonicalResponse(errors=["Disperser stage not available"])

        self.disperser_stage.start_activity(
            StageActivities.Moving,
            details=[f"to {grating}"],
            data={"target": {"value": grating}},
        )
        await asyncio.sleep(5)  # Simulate the time taken to move the disperser stage
        self.disperser_stage.end_activity(StageActivities.Moving)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    async def simulate_focus(self, grating: GratingNames) -> CanonicalResponse:
        if self.focusing_stage is None:
            return CanonicalResponse(errors=["Focusing stage not available"])

        self.focusing_stage.start_activity(
            StageActivities.Moving,
            details=[f"to {grating}"],
            data={"target": {"value": grating}},
        )
        await asyncio.sleep(5)  # Simulate the time taken to move the focusing stage
        self.focusing_stage.end_activity(StageActivities.Moving)
        return CanonicalResponse_Ok

    @endpoint(tier=Tier.OPERATION, methods=("PUT",))
    async def simulate_lightpath(self, instrument: SpecInstruments, onoff: bool) -> CanonicalResponse:
        match instrument:
            case "highspec":
                if onoff:
                    self.start_activity(SpecActivities.ExposingHighspec, data={"instrument": "highspec"})
                else:
                    self.end_activity(SpecActivities.ExposingHighspec)
            case "deepspec":
                if onoff:
                    self.start_activity(SpecActivities.ExposingDeepspec, data={"instrument": "deepspec"})
                else:
                    self.end_activity(SpecActivities.ExposingDeepspec)
            case _:
                return CanonicalResponse(errors=[f"Unknown instrument: {instrument}"])

        return CanonicalResponse_Ok

    def do_execute_assignment(
        self,
        remote_assignment: SpectrographAssignment,
        plan_id: str | None = None,
        latest: LatestSpecExposure | None = None,
    ):
        """Run the assignment; then, if it was a plan's, end the spectrograph's part in it.

        The spectrograph is the last actor in a plan: once its products are made, it ends its
        own `ExecutingPlan` and tells control, whose handler aborts the plan's units and
        completes the plan -- or fails it, if the series saved no frame at all: a failed
        exposure among saved ones is reported, not fatal. Unless the plan was aborted
        meanwhile: the abort has released the token, control is already ending the plan, and
        there is nothing to tell it (plans/control_acquisition_design.md 6.6).
        """
        errors: list[str] = []
        try:
            self._run_assignment(remote_assignment, latest)
        except Exception as e:
            self.logger.exception(f"{function_name()}: the assignment failed")
            errors.append(f"spectrograph: {e}")
        if latest is not None:
            # The executor has already finished the record and written it into its folder,
            # before releasing the folder -- written now, it would recreate the folder on the
            # RAM disk with nobody left to release it. Unless the run failed before reaching
            # the executor: then this ends it, and there is no folder to write it into.
            latest.finish(not errors and latest.completed > 0 and not latest.cancelled, errors)
        # A failed exposure does not fail the plan: it fails only if the series saved nothing.
        # The exposures that failed still go to control, with the `completed`.
        failed = bool(errors) or (latest is not None and latest.completed == 0)
        if latest is not None:
            errors = [*errors, *(e for e in latest.errors if e not in errors)]
        if plan_id is None or self.plan_owner != plan_id:
            return
        self.release_plan()
        Notifier().assignment_notification(
            AssignmentNotification(
                assignment_id=plan_id,
                state="failed" if failed else "completed",
                errors=errors or None,
                stage=PlanStage.Spec,
            )
        )

    def _run_assignment(self, remote_assignment: SpectrographAssignment, latest: LatestSpecExposure | None = None):
        # `SpectrographAssignment.spec` is a SpectrographModel, not another
        # SpectrographAssignment, so this used to assert a type it could never be and then
        # reach through a `.spec.spec` that does not exist. Both survived because the route
        # was unregistered (MAST_spec#47) -- nothing ever ran this.
        assert isinstance(remote_assignment.spec, SpectrographModel)

        spec_assignment = remote_assignment.spec
        assert spec_assignment.instrument is not None
        assert self.fiber_stage is not None
        executor = self.highspec if spec_assignment.instrument == "highspec" else self.deepspec

        # Move the fibre to the instrument once. The per-series grating, lamp and filter moves
        # are the executor's now (plans/highspec_exposure_series_design.md): a plan carries an
        # ordered list of exposure series, each with its own calibration, so the lamp can no
        # longer be set once here from a single companion `calibration`.
        if self.fiber_stage.at_preset != spec_assignment.instrument:
            self.fiber_stage.move_to_preset(spec_assignment.instrument)
        while self.fiber_stage.is_moving:
            time.sleep(0.5)

        # Returns when the exposure series has ended. Each executor finishes `latest` and
        # writes it into its folder, before releasing the folder to the mover.
        executor.execute_assignment(remote_assignment, self, latest)

    @property
    def is_moving(self) -> bool:
        if not self.thar_wheel or not self.fiber_stage:
            return False
        return self.thar_wheel.is_moving or self.fiber_stage.is_moving

    # CONTRACT, not OPERATION: this is the fleet's orchestration path, the route the plan
    # client drives, not an operator verb. It is this repo's first CONTRACT endpoint.
    @endpoint(tier=Tier.CONTRACT, methods=("PUT",))
    async def execute_assignment(
        self,
        assignment: SpectrographAssignment,
        # Internal: MAST_control's plan token. Accepted, kept out of the OpenAPI schema.
        plan_id: Annotated[str | None, Query(include_in_schema=False)] = None,
    ):
        initiator = assignment.initiator
        work = assignment.batch if assignment.batch else assignment.plan if assignment.plan else None

        if work is None:
            logger.error(f"execute_assignment called with no batch or plan in the assignment: {assignment}")
            return CanonicalResponse(errors=["Invalid assignment: no batch or plan specified"])

        what = f"remote assignment: from='{initiator.hostname}' ({initiator.ipaddr}), {type(work).__name__}='{work.ulid}'"

        assert isinstance(assignment.spec, SpectrographModel)

        if assignment.plan is not None and assignment.plan.production and not self.operational:
            logger.info(f"REJECTED {what} (not operational: {self.why_not_operational})")
            return CanonicalResponse(errors=self.why_not_operational)

        executor = self.highspec if assignment.spec.instrument == "highspec" else self.deepspec
        # can_execute takes the whole assignment, matching its signature. Neither
        # implementation reads it -- both answer from their own cameras -- but passing
        # `assignment.spec` here meant the declared type and the argument disagreed.
        can_execute, reasons = executor.can_execute(assignment)
        if not can_execute:
            logger.info(f"REJECTED {what} (reasons: {reasons})")
            return CanonicalResponse(errors=reasons)

        logger.info(f"ACCEPTED: {what}")
        self.claim_plan(plan_id)  # accepted: the spectrograph works for the plan from here
        # The record before the run, so the first status read after this Ok describes it.
        # Its folder is the executor's to make, and it says where once it has.
        calibration = assignment.spec.calibration
        self.latest_exposure = LatestSpecExposure(
            instrument=assignment.spec.instrument,
            exposure_duration=assignment.spec.requested_exposure_duration,
            number_of_exposures=assignment.spec.requested_number_of_exposures,
            lamp_on=calibration.lamp_on if calibration is not None else None,
            filter=calibration.filter if calibration is not None else None,
            batch_id=assignment.batch.ulid if assignment.batch is not None else None,
        ).begin(plan_id=plan_id or (assignment.plan.ulid if assignment.plan is not None else None))
        Thread(target=self.do_execute_assignment, args=[assignment, plan_id, self.latest_exposure]).start()
        return CanonicalResponse_Ok

    @property
    def api_router(self) -> APIRouter:
        base_path = Const().BASE_SPEC_PATH
        router = APIRouter()

        # startup / shutdown / abort / status, generated from the Component ABC. The verbs and
        # their methods -- PUT, PUT, PUT, GET -- are read from the ABC, and match what
        # MAST_spec#70 set by hand.
        #
        # This replaces the hand-registered /status, which routed endpoint_status, a method
        # whose entire body was CanonicalResponse(value=self.status()). enveloped() does that
        # now, so the body on the wire is unchanged and the method is gone.
        #
        # /abort is the fleet's abort path. It answered 404 until MAST_spec#69: Spec.abort()
        # existed and was routed nowhere, while every /abort this repo served sat on a
        # sub-path the plan client never asks for. It is generated like the rest now.
        register_component_endpoints(router, self, base_path)

        # The operator surface. powerdown is on the ABC but is not one of the four generated
        # verbs, so it declares itself. methods= is passed at the call as well as declared,
        # because add_api_route does not read declaration.methods (MAST_common#101).
        add_api_route(router, base_path + "/powerdown", endpoint=self.powerdown, methods=["PUT"])
        add_api_route(router, base_path + "/acquire", endpoint=self.acquire, methods=["PUT"])

        # The fleet's assignment path. `Workload.expose` and common/tasks/models.py both call
        # PUT execute_assignment, and this route was commented out, so every assignment the
        # controller dispatched to this spectrograph answered 404 -- the same failure as the
        # abort route in MAST_spec#69, found the same way. MAST_spec#47.
        add_api_route(router, base_path + "/execute_assignment", endpoint=self.execute_assignment, methods=["PUT"])

        add_api_route(
            router,
            base_path + "/simulate/fiber_stage/{instrument}",
            endpoint=self.simulate_fiber,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/simulate/disperser_stage/{grating}",
            endpoint=self.simulate_disperser,
            methods=["PUT"],
        )
        add_api_route(
            router,
            base_path + "/simulate/focus_stage/{grating}",
            endpoint=self.simulate_focus,
            methods=["PUT"],
        )
        add_api_route(router, base_path + "/simulate/lightpath", endpoint=self.simulate_lightpath, methods=["PUT"])

        return router
