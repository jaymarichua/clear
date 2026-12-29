from clear.bench import cases, run_benchmark
from clear.demo import run_demo


def test_benchmark_has_at_least_25_cases() -> None:
    assert len(cases()) >= 25


def test_benchmark_exact_verdicts() -> None:
    report = run_benchmark()
    mismatches = [r for r in report.results if not r.matched]
    assert mismatches == []
    assert report.catch_rate == 1.0
    assert report.false_allows == 0
    assert report.cases >= 25


def test_demo_session_mixes_verdicts() -> None:
    session = run_demo()
    verdicts = {event.verdict.value for event in session.events}
    assert "ALLOW" in verdicts
    assert "HOLD_FOR_APPROVAL" in verdicts
    assert "DENY" in verdicts
    assert all(event.conserved for event in session.events)
