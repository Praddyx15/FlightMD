from abc import ABC, abstractmethod
import time
from typing import Any, Optional

import pandas as pd

from flightmd_core.analysers.vehicle import Vehicle, identify_vehicle
from flightmd_core.models.findings import AnalyserResult


class BaseAnalyser(ABC):
    """@relation(LLR-ANL-001, scope=class)"""
    name: str               # snake_case identifier
    display_name: str       # human-readable
    required_topics: list[str] = []   # must all exist in log to run
    optional_topics: list[str] = []   # used if present, ignored if absent
    required_any: list[str] = []      # at least one of these must exist
    # topic -> columns it must carry; only checked for topics that are present
    required_columns: dict[str, list[str]] = {}
    # format_detector ids this module understands; empty = any format
    formats: list[str] = []
    # share of the overall score (the built-ins sum to 100); 0 = findings
    # are shown but the module never moves the score
    weight: float = 0.0
    # the overall score is held at or below this when the module reports a
    # critical finding, whatever its weight; None = no ceiling
    critical_ceiling: Optional[float] = None
    # FlightMetadata of the log being analysed, set by registry.load_analysers()
    metadata: Any = None
    # frames (Vehicle.frame) the module is for; None = every vehicle. One that
    # is not for this vehicle is left out of the report, not listed as skipped
    frames: Optional[tuple[str, ...]] = None
    # the vehicle it is from, decided once per log and set the same way
    vehicle: Optional[Vehicle] = None

    @abstractmethod
    def analyse(
        self,
        topics: dict[str, pd.DataFrame],
        params: dict[str, float],
    ) -> AnalyserResult:
        """Return a fully populated AnalyserResult. When there's nothing the
        module can actually check, return self._skip(reason) rather than a
        clean result, so the report says "not assessed" instead of 100."""

    def is_applicable(self, available_topics: set[str]) -> bool:
        """@relation(LLR-ANL-002, scope=function)"""
        if not all(t in available_topics for t in self.required_topics):
            return False
        return not self.required_any or any(t in available_topics for t in self.required_any)

    def missing_inputs(self, topics) -> Optional[str]:
        """Why this module can't run on these topics (a dict of DataFrames or
        just the names), or None when it can.

        @relation(LLR-ANL-003, scope=function)"""
        missing = [t for t in self.required_topics if t not in topics]
        if missing:
            return f"Required topics not available: {', '.join(missing)}"
        if self.required_any and not any(t in topics for t in self.required_any):
            return f"Needs one of these topics: {', '.join(self.required_any)}"
        fmt = getattr(self.metadata, "source_format", None)
        if self.formats and fmt and fmt not in self.formats:
            return f"Not available for {fmt} logs."
        if isinstance(topics, dict):
            for t, cols in self.required_columns.items():
                df = topics.get(t)
                if df is None:
                    continue
                lacking = [c for c in cols if c not in df.columns]
                if lacking:
                    return f"{t} has no {', '.join(lacking)} column"
        return None

    def identity(self, params: dict[str, float]) -> Vehicle:
        """The vehicle the pipeline identified; a check that is run on its
        own, outside the pipeline, works it out here.

        @relation(LLR-ANL-118, scope=function)"""
        return self.vehicle or identify_vehicle(self.metadata, params)[0]

    def skip_result(self, topics) -> AnalyserResult:
        """@relation(LLR-ANL-004, scope=function)"""
        return self._skip(self.missing_inputs(topics) or "Not applicable to this log.")

    def _skip(self, reason: str) -> AnalyserResult:
        """@relation(LLR-ANL-004, scope=function)"""
        return AnalyserResult(
            analyser=self.name,
            display_name=self.display_name,
            findings=[],
            skipped=True,
            skip_reason=reason,
        )

    def safe_analyse(
        self,
        topics: dict[str, pd.DataFrame],
        params: dict[str, float],
    ) -> AnalyserResult:
        """analyse() with timing; any exception becomes a skipped result so
        one broken module never takes the report down.

        @relation(LLR-ANL-005, LLR-ANL-006, scope=function)"""
        start = time.time()
        reason = self.missing_inputs(topics)
        if reason:
            result = self._skip(reason)
        else:
            try:
                result = self.analyse(topics, params)
            except Exception as e:
                result = self._skip(f"Analysis error: {type(e).__name__}: {e}")
        result.processing_ms = int((time.time() - start) * 1000)
        return result
