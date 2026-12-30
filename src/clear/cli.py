"""Command-line interface: clear bench, clear demo, clear serve."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from clear.bench import format_report, run_benchmark
from clear.demo import run_demo
from clear.report import write_reports
from clear.server import serve


def _screenshot(html_path: Path, png_path: Path) -> bool:
    png_path.parent.mkdir(parents=True, exist_ok=True)
    uri = html_path.resolve().as_uri()
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if chrome:
        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--virtual-time-budget=2000",
            f"--screenshot={png_path}",
            "--window-size=1400,1800",
            uri,
        ]
        try:
            subprocess.run(cmd, check=False, capture_output=True, timeout=12)
        except subprocess.TimeoutExpired:
            return png_path.is_file()
        except (subprocess.SubprocessError, OSError):
            return png_path.is_file()
        return png_path.is_file()
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clear",
        description="Deterministic verifier for payments, FX, and treasury.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    bench = sub.add_parser("bench", help="Run the adversarial benchmark")
    bench.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Timed repetitions per step (default 1)",
    )

    demo = sub.add_parser("demo", help="Run the treasury session and write a report")
    demo.add_argument(
        "--html",
        required=True,
        help="Path of the HTML report to write",
    )
    demo.add_argument(
        "--screenshot",
        default="/opt/cursor/artifacts/clear-demo-report.png",
        help="PNG path for a headless screenshot of the HTML report",
    )

    serve_parser = sub.add_parser(
        "serve", help="Run the HTTP and MCP verification server"
    )
    serve_parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    serve_parser.add_argument(
        "--port", type=int, default=8080, help="Bind port (default 8080)"
    )

    args = parser.parse_args(argv)
    if args.command == "bench":
        report = run_benchmark(repeats=max(1, args.repeats))
        sys.stdout.write(format_report(report))
        if report.exact_matches != report.steps:
            return 1
        return 0
    if args.command == "demo":
        session = run_demo()
        html_path = Path(args.html)
        html_out, md_out = write_reports(session, html_path)
        sys.stdout.write(f"wrote {html_out}\n")
        sys.stdout.write(f"wrote {md_out}\n")
        shot = Path(args.screenshot)
        if _screenshot(html_out, shot):
            sys.stdout.write(f"wrote {shot}\n")
        else:
            sys.stdout.write("screenshot skipped\n")
        allows = sum(1 for e in session.events if e.verdict.value == "ALLOW")
        holds = sum(1 for e in session.events if e.verdict.value == "HOLD_FOR_APPROVAL")
        denies = sum(1 for e in session.events if e.verdict.value == "DENY")
        sys.stdout.write(
            f"events {len(session.events)} ALLOW {allows} "
            f"HOLD {holds} DENY {denies}\n"
        )
        sys.stdout.write(
            f"median {session.median_latency_us:.1f} us  "
            f"p99 {session.p99_latency_us:.1f} us\n"
        )
        return 0
    if args.command == "serve":
        sys.stdout.write(f"clear serve http://{args.host}:{args.port}\n")
        sys.stdout.flush()
        serve(args.host, args.port)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
