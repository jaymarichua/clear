from pathlib import Path

from pytest import CaptureFixture

from clear.cli import main


def test_bench_cli(capsys: CaptureFixture[str]) -> None:
    code = main(["bench"])
    captured = capsys.readouterr()
    assert code == 0
    assert "catch rate" in captured.out
    assert "exact matches" in captured.out


def test_demo_cli(tmp_path: Path) -> None:
    html = tmp_path / "clear-demo.html"
    code = main(["demo", "--html", str(html), "--screenshot", str(tmp_path / "x.png")])
    assert code == 0
    assert html.is_file()
    assert html.with_suffix(".md").is_file()
    text = html.read_text(encoding="utf-8")
    assert "Receipt SHA-256" in text
    assert "HOLD_FOR_APPROVAL" in text
