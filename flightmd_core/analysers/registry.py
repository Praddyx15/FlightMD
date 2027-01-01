"""
The analysers a report runs: the built-ins plus any installed plugins.

A plugin is a BaseAnalyser subclass exposed under the `flightmd.analysers`
entry point group, e.g. in the plugin's pyproject.toml:

    [project.entry-points."flightmd.analysers"]
    prop_strike = "my_pkg.prop_strike:PropStrikeAnalyser"

It declares what it needs (required_topics / required_any / required_columns /
formats) and its score weight on the class; see docs/plugins.md. A plugin
that fails to import, isn't a BaseAnalyser, or reuses a built-in name is
left out with a warning, never allowed to stop an analysis.

@relation(LLR-ANL-007, scope=file)
"""

import logging
from importlib.metadata import entry_points

from flightmd_core.analysers.base import BaseAnalyser
from flightmd_core.analysers.oscillation import OscillationAnalyser
from flightmd_core.analysers.vibration import VibrationAnalyser
from flightmd_core.analysers.ekf import EKFAnalyser
from flightmd_core.analysers.battery import BatteryAnalyser
from flightmd_core.analysers.gps import GPSAnalyser
from flightmd_core.analysers.parameters import ParameterAnalyser
from flightmd_core.analysers.motors import MotorAnalyser
from flightmd_core.analysers.ascent_profile import AscentProfileAnalyser
from flightmd_core.analysers.power import PowerAnalyser
from flightmd_core.analysers.log_end import LogEndAnalyser
from flightmd_core.analysers.vtol import VtolAnalyser

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "flightmd.analysers"

BUILTINS: list[type[BaseAnalyser]] = [
    OscillationAnalyser,
    VibrationAnalyser,
    EKFAnalyser,
    BatteryAnalyser,
    GPSAnalyser,
    ParameterAnalyser,
    MotorAnalyser,
    AscentProfileAnalyser,
    PowerAnalyser,
    LogEndAnalyser,
    VtolAnalyser,
]


def plugin_classes() -> list[type[BaseAnalyser]]:
    """@relation(LLR-ANL-008, LLR-ANL-009, scope=function)"""
    taken = {c.name for c in BUILTINS}
    out = []
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            cls = ep.load()
        except Exception as e:
            # thrid-party code; a broken plugin must not take the report down
            logger.warning(f"analyser plugin {ep.name!r} failed to load: {e}")
            continue
        if not (isinstance(cls, type) and issubclass(cls, BaseAnalyser)):
            logger.warning(f"analyser plugin {ep.name!r} is not a BaseAnalyser subclass, ignored")
            continue
        if getattr(cls, "name", None) in taken:
            logger.warning(f"analyser plugin {ep.name!r} reuses the name {cls.name!r}, ignored")
            continue
        taken.add(cls.name)
        out.append(cls)
    return out


def analyser_classes() -> list[type[BaseAnalyser]]:
    """@relation(LLR-ANL-007, scope=function)"""
    return BUILTINS + plugin_classes()


def load_analysers(metadata=None, vehicle=None) -> list[BaseAnalyser]:
    """Fresh instances of every analyser. Pass the log's FlightMetadata so
    modules that care about firmware version or log format can see it, and
    the vehicle identify_vehicle() found, so they all go by the same one;
    a module made for other frames is then left out.

    @relation(LLR-ANL-010, LLR-ANL-121, scope=function)"""
    out = []
    for cls in analyser_classes():
        try:
            a = cls()
        except Exception as e:
            logger.warning(f"analyser {getattr(cls, 'name', cls.__name__)!r} failed to start: {e}")
            continue
        if vehicle is not None and a.frames is not None and vehicle.frame not in a.frames:
            continue
        a.metadata = metadata
        a.vehicle = vehicle
        out.append(a)
    return out


def module_weights() -> dict[str, float]:
    """name -> score weight; modules with weight 0 are left out.

    @relation(LLR-ANL-011, scope=function)"""
    return {c.name: float(c.weight) for c in analyser_classes() if c.weight and c.weight > 0}


def module_ceilings() -> dict[str, float]:
    """name -> score ceiling, for the modules that declare one.

    @relation(LLR-ANL-113, scope=function)"""
    return {c.name: float(c.critical_ceiling) for c in analyser_classes()
            if getattr(c, "critical_ceiling", None) is not None}
