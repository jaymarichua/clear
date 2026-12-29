"""Self-contained Markdown and HTML audit reports."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from clear.demo import DemoSession
from clear.money import format_amount


def _fmt_bal(balances: dict[str, Decimal]) -> str:
    parts = [
        f"{ccy} {format_amount(balances[ccy], ccy)}" for ccy in sorted(balances)
    ]
    return ", ".join(parts)


def render_markdown(session: DemoSession) -> str:
    lines = [
        "# clear treasury session",
        "",
        f"Evaluated at `{session.started_at.isoformat()}`.",
        "",
        f"Opening balances: {_fmt_bal(session.opening_balances)}",
        "",
        f"Closing balances: {_fmt_bal(session.closing_balances)}",
        "",
        (
            f"Latency: median {session.median_latency_us:.1f} us, "
            f"p99 {session.p99_latency_us:.1f} us."
        ),
        "",
        "| # | Instruction | Verdict | Amount | Receipt SHA-256 | us | Rules |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, event in enumerate(session.events, start=1):
        rules = ",".join(event.failed_rules or event.hold_rules) or "-"
        amount = f"{format(event.amount, 'f')} {event.transfer_currency}"
        lines.append(
            f"| {i} | {event.label} | {event.verdict.value} | {amount} | "
            f"`{event.receipt_hash}` | {event.latency_us:.1f} | {rules} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_html(session: DemoSession) -> str:
    rows = []
    for i, event in enumerate(session.events, start=1):
        rules = ", ".join(event.failed_rules or event.hold_rules) or "—"
        klass = {
            "ALLOW": "allow",
            "HOLD_FOR_APPROVAL": "hold",
            "DENY": "deny",
        }[event.verdict.value]
        amount = f"{format(event.amount, 'f')} {event.transfer_currency}"
        rows.append(
            "<tr>"
            f"<td>{i}</td>"
            f"<td>{_escape(event.label)}</td>"
            f"<td class='{klass}'>{event.verdict.value}</td>"
            f"<td>{_escape(amount)}</td>"
            f"<td>{_escape(event.source_currency)}</td>"
            f"<td><code>{event.receipt_hash}</code></td>"
            f"<td>{event.latency_us:.1f}</td>"
            f"<td>{_escape(rules)}</td>"
            "</tr>"
        )
    opening = _escape(_fmt_bal(session.opening_balances))
    closing = _escape(_fmt_bal(session.closing_balances))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>clear treasury session</title>
<style>
body {{
  font: 14px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: #111;
  background: #fff;
  margin: 32px;
}}
h1 {{ font-size: 20px; font-weight: 600; margin: 0 0 12px; }}
p {{ margin: 0 0 8px; }}
table {{ border-collapse: collapse; width: 100%; margin-top: 16px; }}
th, td {{
  border: 1px solid #ccc;
  padding: 6px 8px;
  text-align: left;
  vertical-align: top;
}}
th {{ background: #f4f4f4; font-weight: 600; }}
.allow {{ color: #0b5d1e; }}
.hold {{ color: #8a5a00; }}
.deny {{ color: #8b1e1e; }}
code {{ font-size: 11px; word-break: break-all; }}
</style>
</head>
<body>
<h1>clear treasury session</h1>
<p>Evaluated at {session.started_at.isoformat()}</p>
<p>Opening balances: {opening}</p>
<p>Closing balances: {closing}</p>
<p>Latency: median {session.median_latency_us:.1f} us,
p99 {session.p99_latency_us:.1f} us</p>
<table>
<thead>
<tr>
<th>#</th><th>Instruction</th><th>Verdict</th><th>Amount</th>
<th>Source</th><th>Receipt SHA-256</th><th>us</th><th>Rules</th>
</tr>
</thead>
<tbody>
{''.join(rows)}
</tbody>
</table>
</body>
</html>
"""


def write_reports(session: DemoSession, html_path: Path) -> tuple[Path, Path]:
    html_path.parent.mkdir(parents=True, exist_ok=True)
    md_path = html_path.with_suffix(".md")
    html_path.write_text(render_html(session), encoding="utf-8")
    md_path.write_text(render_markdown(session), encoding="utf-8")
    return html_path, md_path


def _escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
