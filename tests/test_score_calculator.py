"""
Tests for ScoreCalculator — not-assessed handling, analyser scores, bands.
"""

import pytest

from flightmd_core.models.findings import AnalyserResult, Finding, Category, Severity
from flightmd_core.services.score_calculator import BANDS, SEVERITY_CEILING, ScoreCalculator


def result(name, score=100.0, skipped=False, findings=None):
    return AnalyserResult(
        analyser=name, display_name=name.title(), findings=findings or [],
        health_score=score, skipped=skipped, skip_reason="no data" if skipped else None,
    )


# covers: HLR-RPT-005, HLR-RPT-003, LLR-RPT-009, LLR-RPT-016, LLR-RPT-017
def test_nothing_assessed_is_not_100_a():
    """A file with no analysable telemetry used to score 100 / A."""
    results = [result(n, skipped=True) for n in ("oscillation", "vibration", "ekf", "battery", "gps")]
    score, label, grade = ScoreCalculator().calculate(results)
    assert (score, label, grade) == (0.0, "Not assessed", "-")
    assert all(not r.assessed for r in results)


def critical(category=Category.SYSTEM, severity=Severity.CRITICAL):
    return Finding(category=category, severity=severity, title="t", technical_summary="t",
                   plain_english="t", recommendation="r", confidence=1.0)


# covers: HLR-RPT-032, LLR-RPT-014, LLR-RPT-067
def test_critical_finding_of_a_module_with_a_ceiling_holds_the_score_down():
    """Everything else clean used to read 100 / Excellent with the log stopping in the air."""
    calc = ScoreCalculator(weights={"gps": 15.0, "battery": 15.0}, ceilings={"log_end": 49.0})
    clean = [result("gps"), result("battery")]
    assert calc.calculate(clean + [result("log_end")]) == (100.0, "Excellent", "A")
    assert calc.calculate(clean + [result("log_end", score=0.0, findings=[critical()])]) == (49.0, "Critical", "F")


# covers: HLR-RPT-032, LLR-RPT-067
def test_ceiling_needs_a_critical_finding_from_an_assessed_module():
    calc = ScoreCalculator(weights={"gps": 15.0}, ceilings={"log_end": 49.0})
    warning = result("log_end", findings=[critical(severity=Severity.WARNING)])
    # a warning there counts as any other warning, not as the log stopping
    assert calc.calculate([result("gps"), warning])[0] == 89.0
    skipped = result("log_end", skipped=True, findings=[critical()])
    assert calc.calculate([result("gps"), skipped])[0] == 100.0
    # another module's critical finding is not this module's ceiling
    assert calc.calculate([result("gps", score=70.0, findings=[critical(Category.GPS)])])[0] == 59.0


# covers: HLR-RPT-032, HLR-RPT-005, LLR-RPT-067
def test_ceiling_never_raises_a_score_or_makes_one():
    calc = ScoreCalculator(weights={"gps": 15.0}, ceilings={"log_end": 49.0})
    stopped = result("log_end", score=0.0, findings=[critical()])
    assert calc.calculate([result("gps", score=20.0), stopped])[0] == 20.0
    assert calc.calculate([stopped]) == (0.0, "Not assessed", "-")


# covers: HLR-RPT-032, LLR-RPT-014
def test_ceilings_come_from_the_registry_by_default():
    stopped = result("log_end", score=0.0, findings=[critical()])
    assert ScoreCalculator().calculate([result("gps"), stopped]) == (49.0, "Critical", "F")


# covers: HLR-RPT-032, LLR-RPT-018, LLR-RPT-067
@pytest.mark.parametrize("severity, expected", [
    (Severity.INFO, (97.0, "Excellent", "A")),
    (Severity.WARNING, (89.0, "Good", "B")),
    (Severity.CRITICAL, (59.0, "Warning", "E")),
])
def test_worst_finding_caps_the_score(severity, expected):
    """A critical finding in a module worth 5 points used to average out at 94+, Excellent."""
    calc = ScoreCalculator(weights={"gps": 97.0, "parameters": 3.0}, ceilings={})
    results = [result("gps"), result("parameters", score=0.0, findings=[critical(severity=severity)])]
    assert calc.calculate(results) == expected


# covers: HLR-RPT-032, LLR-RPT-067
def test_lowest_ceiling_wins_whatever_the_order():
    calc = ScoreCalculator(weights={"gps": 15.0}, ceilings={"log_end": 49.0})
    results = [
        result("log_end", findings=[critical()]),
        result("gps", findings=[critical(Category.GPS), critical(Category.GPS, Severity.WARNING)]),
    ]
    assert calc.calculate(results)[0] == 49.0
    assert calc.calculate(results[::-1])[0] == 49.0


# covers: HLR-RPT-032
def test_no_warning_ceiling_reaches_the_excellent_band():
    excellent = next(floor for floor, label, _ in BANDS if label == "Excellent")
    assert SEVERITY_CEILING[Severity.CRITICAL] < SEVERITY_CEILING[Severity.WARNING] < excellent


# covers: HLR-RPT-033, LLR-RPT-068
def test_held_score_says_why():
    calc = ScoreCalculator(weights={"gps": 95.0, "parameters": 5.0}, ceilings={})
    weak = critical(Category.GPS)
    weak.confidence = 0.4
    sure = critical(Category.PARAMETERS)
    sure.title, sure.kind = "Arming checks off", "params.arming_checks_off"
    calc.calculate([result("gps", findings=[weak]), result("parameters", 0.0, findings=[sure])])
    hold = calc.hold
    assert (hold.ceiling, hold.score_before, hold.severity) == (59.0, 95.0, "critical")
    assert (hold.finding_id, hold.finding_kind) == (sure.id, "params.arming_checks_off")
    assert hold.reason == ('The score is held at 59 because of the critical finding "Arming checks off" '
                           "and 1 more like it. The checks on their own average 95.")


# covers: HLR-RPT-033, LLR-RPT-068
def test_no_hold_when_the_mean_is_lower_anyway():
    calc = ScoreCalculator(weights={"gps": 15.0}, ceilings={})
    calc.calculate([result("gps", findings=[critical(severity=Severity.WARNING)])])
    assert calc.hold is not None
    # and the next report doesn't inherit it
    assert calc.calculate([result("gps", 40.0, findings=[critical()])])[0] == 40.0
    assert calc.hold is None


# covers: HLR-RPT-005, LLR-RPT-017
def test_empty_results_not_assessed():
    assert ScoreCalculator().calculate([])[1] == "Not assessed"


# covers: HLR-RPT-005, LLR-RPT-016, LLR-RPT-017
def test_unweighted_module_alone_is_not_assessed():
    assert ScoreCalculator().calculate([result("ascent_profile")])[1] == "Not assessed"


# covers: HLR-RPT-004, LLR-RPT-015
def test_analyser_health_score_is_used_as_computed():
    """The analyser's own caps and extra penalties used to be overwritten by
    a flat per-finding sum."""
    f = Finding(category=Category.EKF, severity=Severity.WARNING, title="x",
                technical_summary="x", plain_english="x", recommendation="x", confidence=1.0)
    results = [result("ekf", score=62.0, findings=[f])]
    score, _, _ = ScoreCalculator().calculate(results)
    assert score == 62.0
    assert results[0].health_score == 62.0


# covers: HLR-RPT-004, LLR-RPT-016
def test_skipped_modules_dont_count():
    results = [result("oscillation", 80.0), result("vibration", skipped=True)]
    assert ScoreCalculator().calculate(results)[0] == 80.0


# covers: HLR-RPT-004, LLR-RPT-015
def test_weighted_mean():
    results = [result("oscillation", 50.0), result("parameters", 100.0)]   # weights 20, 5
    assert ScoreCalculator().calculate(results)[0] == 60.0


# covers: HLR-RPT-006, LLR-RPT-018
@pytest.mark.parametrize("score, label, grade", [
    (95, "Excellent", "A"),
    (90, "Excellent", "A"),
    (85, "Good", "B"),
    (78, "Caution", "C"),
    (72, "Caution", "C"),
    (65, "Caution", "D"),
    (55, "Warning", "E"),
    (30, "Critical", "F"),
])
def test_label_and_grade_agree(score, label, grade):
    calc = ScoreCalculator()
    assert calc._label(score) == label
    assert calc.get_letter_grade(score) == grade


# covers: HLR-RPT-007, LLR-RPT-019
def test_assessed_fraction():
    results = [result("oscillation"), result("vibration"), result("ekf", skipped=True)]
    ScoreCalculator().calculate(results)
    assert ScoreCalculator().assessed_fraction(results) == 0.4


# covers: LLR-RPT-014
def test_weights_come_from_the_analyser_classes():
    w = ScoreCalculator().weights
    assert w["oscillation"] == 20.0
    assert w["parameters"] == 5.0
    assert "ascent_profile" not in w
    assert "power" not in w


# covers: LLR-RPT-014, LLR-RPT-015, LLR-RPT-019
def test_custom_weights():
    calc = ScoreCalculator({"x": 1.0, "y": 3.0})
    assert calc.calculate([result("x", 0.0), result("y", 100.0)])[0] == 75.0
    assert calc.assessed_fraction([result("y")]) == 0.75


# covers: HLR-RPT-004, LLR-RPT-020
def test_nan_module_score_counts_as_zero_not_100():
    """PR-002: min(100.0, nan) is 100.0, so a NaN module score used to count as perfect."""
    results = [result("oscillation", float("nan")), result("parameters", 100.0)]   # weights 20, 5
    score, _, _ = ScoreCalculator().calculate(results)
    assert score == 20.0
    assert results[0].health_score == 0.0


# covers: LLR-RPT-020
def test_infinite_module_scores_are_held_to_the_range():
    results = [result("oscillation", float("inf")), result("vibration", float("-inf"))]
    ScoreCalculator().calculate(results)
    assert [r.health_score for r in results] == [100.0, 0.0]


# covers: HLR-RPT-004, LLR-RPT-016
def test_zero_weight_module_never_moves_the_score():
    results = [result("oscillation", 80.0), result("power", 0.0)]
    assert ScoreCalculator().calculate(results)[0] == 80.0
