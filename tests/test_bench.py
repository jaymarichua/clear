from clear.bench import cases, run_benchmark
from clear.demo import run_demo


def test_benchmark_has_at_least_50_cases() -> None:
    assert len(cases()) >= 50


def test_benchmark_exact_verdicts() -> None:
    report = run_benchmark()
    mismatches = [r for r in report.results if not r.matched]
    assert mismatches == []
    assert report.catch_rate == 1.0
    assert report.false_allows == 0
    assert report.cases >= 50
    kinds = {case.kind for case in cases()}
    assert "transfer" in kinds
    assert "sweep" in kinds


def test_demo_session_mixes_verdicts() -> None:
    session = run_demo()
    verdicts = {event.verdict.value for event in session.events}
    assert "ALLOW" in verdicts
    assert "HOLD_FOR_APPROVAL" in verdicts
    assert "DENY" in verdicts
    assert all(event.conserved for event in session.events)
