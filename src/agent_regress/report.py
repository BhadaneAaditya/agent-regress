from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .store import Store, write_json

_CSS = """
:root{--bg:#f6f4ee;--paper:#fffdf8;--ink:#1e1b16;--muted:#6b655b;--line:#ddd6c8;
--pass:#17633a;--pass-bg:#e3f2e8;--fail:#9f1d1d;--fail-bg:#fae4e1;--warn:#7a5200;--warn-bg:#fbf0d2;
--code:#f1ede3;--accent:#1f4f8f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1040px;margin:0 auto;padding:36px 22px 60px}
.top{display:flex;justify-content:space-between;gap:16px;align-items:flex-end;flex-wrap:wrap;
border-bottom:2px solid var(--ink);padding-bottom:18px;margin-bottom:24px}
.brand{font:700 12px/1.2 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
h1{font:600 34px/1.1 Georgia,"Times New Roman",serif;margin:8px 0 0;letter-spacing:-.01em}
.meta{font:12px/1.6 ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--muted);text-align:right}
.verdict{font-size:14px;font-weight:700;padding:4px 10px;border-radius:999px;display:inline-block;margin-bottom:8px}
.verdict.pass{background:var(--pass-bg);color:var(--pass)}
.verdict.fail{background:var(--fail-bg);color:var(--fail)}
.summary{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin:0 0 26px}
.stat{background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.stat b{display:block;font:600 26px/1.1 Georgia,serif}
.stat span{font:11px/1.3 ui-monospace,SFMono-Regular,Consolas,monospace;text-transform:uppercase;letter-spacing:.08em;color:var(--muted)}
.case{background:var(--paper);border:1px solid var(--line);border-left:4px solid var(--pass);border-radius:10px;margin:0 0 18px;padding:18px 20px}
.case.failed{border-left-color:var(--fail)}
.case-head{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.case h2{font:600 22px/1.25 Georgia,serif;margin:0}
.case-desc{margin:4px 0 0;color:var(--muted);font-size:14px}
.pill{font:700 11px/1 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.08em;padding:6px 9px;border-radius:999px}
.pill.pass{background:var(--pass-bg);color:var(--pass)}
.pill.fail{background:var(--fail-bg);color:var(--fail)}
.facts{font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--muted);margin:10px 0 14px}
.error{background:var(--fail-bg);color:var(--fail);border-radius:8px;padding:10px 12px;font:13px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:pre-wrap;margin:10px 0}
.warnings{margin:10px 0;padding:9px 12px 9px 28px;background:var(--warn-bg);color:var(--warn);border-radius:8px;font-size:13px}
.warnings li{margin:2px 0}
table{width:100%;border-collapse:collapse;margin:10px 0 6px;font-size:14px}
th{text-align:left;font:600 11px/1.2 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--line);padding:8px 8px 6px 0}
td{padding:8px 8px 8px 0;border-bottom:1px solid var(--line);vertical-align:top}
td:last-child,th:last-child{padding-right:0}
.status{font:700 11px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.06em}
.status.pass{color:var(--pass)}.status.fail{color:var(--fail)}
.type{font:12px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:nowrap;color:var(--accent)}
.mono{font:12.5px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace;background:var(--code);border-radius:8px;padding:10px 12px;overflow-x:auto;white-space:pre-wrap;word-break:break-word;margin:6px 0 12px}
.label{font:600 11px/1.2 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:14px 0 4px}
.tools{margin:4px 0 0;padding-left:18px;font-size:13px}
.tools li{margin:3px 0}
footer{border-top:1px solid var(--line);margin-top:28px;padding-top:14px;color:var(--muted);font-size:12.5px}
@media(max-width:720px){.summary{grid-template-columns:repeat(2,minmax(0,1fr))}h1{font-size:28px}.meta{text-align:left}.wrap{padding:24px 14px 44px}}
@media print{body{background:#fff}.case,.stat{break-inside:avoid}}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _status_label(passed: bool) -> str:
    return "PASS" if passed else "FAIL"


def _case_html(result: dict[str, Any]) -> str:
    passed = result["status"] == "passed"
    classes = "case" if passed else "case failed"
    pill = "pass" if passed else "fail"
    parts: list[str] = [f'<section class="{classes}" id="case-{_e(result["name"])}">']
    parts.append('<div class="case-head">')
    parts.append(f'<div><h2>{_e(result["name"])}</h2>')
    if result.get("description"):
        parts.append(f'<p class="case-desc">{_e(result["description"])}</p>')
    parts.append("</div>")
    parts.append(f'<span class="pill {pill}">{_status_label(passed)}</span>')
    parts.append("</div>")

    assertions = result.get("assertions", [])
    passed_assertions = sum(1 for a in assertions if a["passed"])
    facts = (
        f'agent: {_e(result["agent"])} &nbsp;·&nbsp; {result["llm_calls"]} LLM call(s) '
        f'&nbsp;·&nbsp; {len(result["tool_calls"])} tool call(s) &nbsp;·&nbsp; '
        f'{passed_assertions}/{len(assertions)} assertions &nbsp;·&nbsp; {result["duration_ms"]} ms'
    )
    parts.append(f'<div class="facts">{facts}</div>')

    if result.get("error"):
        parts.append(f'<div class="error">{_e(result["error"])}</div>')

    if result.get("warnings"):
        parts.append('<ul class="warnings">')
        for warning in result["warnings"]:
            parts.append(f"<li>{_e(warning)}</li>")
        parts.append("</ul>")

    if assertions:
        parts.append("<table><thead><tr><th>Result</th><th>Assertion</th><th>Detail</th></tr></thead><tbody>")
        for assertion in assertions:
            ok = assertion["passed"]
            status_class = "pass" if ok else "fail"
            parts.append(
                "<tr>"
                f'<td><span class="status {status_class}">{_status_label(ok)}</span></td>'
                f'<td><span class="type">{_e(assertion["type"])}</span></td>'
                f'<td>{_e(assertion["message"])}</td>'
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append('<p class="case-desc">No assertions were defined for this case.</p>')

    tool_calls = result.get("tool_calls", [])
    if tool_calls:
        parts.append('<div class="label">Executed tool calls</div><ol class="tools">')
        for call in tool_calls:
            args = json.dumps(call["arguments"], ensure_ascii=False, sort_keys=True)
            parts.append(f'<li><span class="type">{_e(call["name"])}</span> <code>{_e(args)}</code></li>')
        parts.append("</ol>")
    else:
        parts.append('<div class="label">Executed tool calls</div><p class="case-desc">None</p>')

    if result.get("final_output") is not None:
        parts.append('<div class="label">Final output</div>')
        parts.append(f'<pre class="mono">{_e(result["final_output"])}</pre>')

    parts.append("</section>")
    return "\n".join(parts)


def render_html(report: dict[str, Any]) -> str:
    summary = report["summary"]
    all_passed = summary["failed"] == 0
    verdict = "ALL PASSED" if all_passed else "FAILURES DETECTED"
    verdict_class = "pass" if all_passed else "fail"
    cases_html = "\n".join(_case_html(result) for result in report["cases"])
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-regress report · {_e(report['run_id'])}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
<header class="top">
  <div>
    <div class="brand">agent-regress / deterministic replay report</div>
    <h1>Regression report</h1>
  </div>
  <div class="meta">
    <span class="verdict {verdict_class}">{verdict}</span><br>
    run {_e(report['run_id'])}<br>
    {_e(report['started_at'])} &nbsp;·&nbsp; {report['duration_ms']} ms<br>
    strict mode: {'on' if report.get('strict') else 'off'}
  </div>
</header>
<section class="summary" aria-label="Summary">
  <div class="stat"><b>{summary['passed']}/{summary['total']}</b><span>Cases passed</span></div>
  <div class="stat"><b>{summary['failed']}</b><span>Cases failed</span></div>
  <div class="stat"><b>{summary['assertions_failed']}</b><span>Assertions failed</span></div>
  <div class="stat"><b>{summary['drift_warnings']}</b><span>Drift warnings</span></div>
  <div class="stat"><b>{summary['cases_with_warnings']}</b><span>Cases with warnings</span></div>
</section>
{cases_html}
<footer>
  Replay is deterministic: models and tools are served from the recorded case, so real
  models, tools and API keys are never invoked. Drift warnings show where the current agent
  sends different requests than the recording. Prompt and model quality need separate live evals.
  Generated by agent-regress {_e(report['finished_at'])}.
</footer>
</div>
</body>
</html>
"""


def write_report(report: dict[str, Any], store: Store, *, html: bool = True) -> dict[str, str]:
    store.ensure_dirs()
    json_path = store.reports_dir / "latest.json"
    write_json(json_path, report)
    paths = {"json": str(json_path)}
    if html:
        html_path = store.reports_dir / "latest.html"
        html_path.write_text(render_html(report), encoding="utf-8")
        paths["html"] = str(html_path)
    return paths
