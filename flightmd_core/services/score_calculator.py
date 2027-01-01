"""
Overall health score: weighted mean of the assessed modules' own scores,
held at or below a ceiling set by the worst finding.

A mean hides a single bad finding: one critical in a module worth 5 points
still averages 94. So any warning holds the score at 89, any critical at 59,
and a module can declare its own, lower ceiling for its critical findings
(the log that stops in flight: 49). The lowest ceiling that applies wins,
and the label and grade are read for the held score.

Each analyser's health_score is used as it computed it (with its own caps
and extra penalties). Modules that were skipped or couldn't check anything
are left out of the mean, and when none could be assessed the report is
"Not assessed", never 100 / A.
"""

import math
from typing import Optional

from flightmd_core.analysers.registry import module_ceilings, module_weights
from flightmd_core.models.findings import AnalyserResult, Finding, ScoreHold, Severity

# Weights live on the analyser classes (BaseAnalyser.weight) so a plugin can
# bring its own; the built-ins sum to 100. Modules with weight 0 (ascent
# profile, board power) are reported but never scored.

# the usual per-finding penalties; analysers apply their own variants
SEVERITY_PENALTY: dict[str, float] = {
    Severity.CRITICAL: 30.0,
    Severity.WARNING:  15.0,
    Severity.INFO:      5.0,
    Severity.GOOD:      0.0,
}

# The overall score goes no higher than this with a finding of that severity.
# 89 is just under Excellent, 59 just under Caution.
SEVERITY_CEILING: dict[str, float] = {
    Severity.WARNING:  89.0,
    Severity.CRITICAL: 59.0,
}

NOT_ASSESSED_LABEL = "Not assessed"
NOT_ASSESSED_GRADE = "-"

# one table for both, so a label and a grade can't disagree
# (score floor, label, grade)
BANDS = [
    (90, "Excellent", "A"),
    (80, "Good",      "B"),
    (70, "Caution",   "C"),
    (60, "Caution",   "D"),
    (50, "Warning",   "E"),
    (0,  "Critical",  "F"),
]
SCORE_LABELS = [(floor, label) for floor, label, _ in BANDS]


class ScoreCalculator:
    def __init__(self, weights: Optional[dict[str, float]] = None,
                 ceilings: Optional[dict[str, float]] = None):
        """@relation(LLR-RPT-014, scope=function)"""
        self.weights = module_weights() if weights is None else weights
        self.ceilings = module_ceilings() if ceilings is None else ceilings
        # why the last calculate() held the score, None when it didn't
        self.hold: Optional[ScoreHold] = None

    def calculate(self, results: list[AnalyserResult]) -> tuple[float, str, str]:
        """(score 0-100, label, letter grade). Marks unassessed results
        (assessed=False) as a side effect. Nothing assessed gives
        (0.0, "Not assessed", "-").

        @relation(LLR-RPT-015, LLR-RPT-016, LLR-RPT-017, LLR-RPT-020, LLR-RPT-067, scope=function)"""
        self.hold = None
        total_weight = 0.0
        weighted_sum = 0.0

        for r in results:
            if r.skipped:
                r.assessed = False
            weight = self.weights.get(r.analyser, 0.0)
            if weight <= 0 or not r.assessed:
                continue
            # min(100.0, nan) is 100.0, so a broken score would count as perfect
            r.health_score = 0.0 if math.isnan(r.health_score) else max(0.0, min(100.0, r.health_score))
            weighted_sum += r.health_score * weight
            total_weight += weight

        if total_weight == 0:
            return 0.0, NOT_ASSESSED_LABEL, NOT_ASSESSED_GRADE

        overall = round(max(0.0, min(100.0, weighted_sum / total_weight)), 1)
        ceiling, holding = self._ceiling(results)
        if ceiling < overall:
            self.hold = _hold(ceiling, overall, holding)
            overall = ceiling
        return overall, self._label(overall), self.get_letter_grade(overall)

    def _ceiling(self, results: list[AnalyserResult]) -> tuple[float, list[Finding]]:
        """The lowest ceiling any finding of an assessed module sets, and the
        findings that set it, surest first.

        @relation(LLR-RPT-067, scope=function)"""
        lowest, holding = 100.0, []
        for r in results:
            if not r.assessed:
                continue
            for f in r.findings:
                c = SEVERITY_CEILING.get(f.severity, 100.0)
                if f.severity == Severity.CRITICAL:
                    c = min(c, self.ceilings.get(r.analyser, 100.0))
                if c < lowest:
                    lowest, holding = c, []
                if c == lowest < 100.0:
                    holding.append(f)
        return lowest, sorted(holding, key=lambda f: -f.confidence)

    def assessed_fraction(self, results: list[AnalyserResult]) -> float:
        """Share of the total weight that was actually assessed, 0-1.

        @relation(LLR-RPT-019, scope=function)"""
        total = sum(self.weights.values())
        if total <= 0:
            return 0.0
        done = sum(self.weights.get(r.analyser, 0.0) for r in results
                   if r.assessed and not r.skipped)
        return round(done / total, 3)

    def get_letter_grade(self, score: float) -> str:
        """@relation(LLR-RPT-018, scope=function)"""
        for floor, _, grade in BANDS:
            if score >= floor:
                return grade
        return "F"

    def _label(self, score: float) -> str:
        """@relation(LLR-RPT-018, scope=function)"""
        for floor, label, _ in BANDS:
            if score >= floor:
                return label
        return "Critical"


def _hold(ceiling: float, mean: float, findings: list[Finding]) -> ScoreHold:
    """@relation(LLR-RPT-068, scope=function)"""
    f = findings[0]
    severity = Severity(f.severity).value
    more = len(findings) - 1
    also = f" and {more} more like it" if more else ""
    return ScoreHold(
        ceiling=ceiling,
        score_before=mean,
        finding_id=f.id,
        finding_kind=f.kind,
        severity=f.severity,
        reason=f'The score is held at {ceiling:g} because of the {severity} finding "{f.title}"{also}. '
               f"The checks on their own average {mean:g}.",
    )
