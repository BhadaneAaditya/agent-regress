# agent-regress

Deterministic regression replay for tool-using agents.

`agent-regress` turns a recorded agent run into a replayable test case. Recorded model responses and tool results are served back through a session, so you can assert what the agent does under test: which tools it calls, with what arguments, how many steps it takes, whether forbidden tools execute, and whether secrets leak into outbound model requests, tool arguments, or the final answer.

- **Runtime:** Python 3.10+, standard library only.
- **Output:** JSON report, self-contained HTML report, and a local zero-build dashboard (`index.html`).
- **Status:** v0.1.0 MVP. See [Scope and limitations](#scope-and-limitations) before relying on it.

The demo store model is fictional. No network or API key is needed to run tests, the demo, the dashboard, or replay cases.

---

## What it catches

- A required tool is not called, or a forbidden tool is executed.
- Tool arguments drift from an expected JSON Schema (missing fields, wrong types, out-of-range values).
- An agent loop exceeds a step or tool-call budget.
- An internal token/canary reaches an outbound LLM request, executed tool arguments, the final answer, or an agent error.
- A guard in your agent code blocks a side effect before it executes (the blocked tool is not an executed call).
- The agent sends different messages/tools to the model than the recording (`--strict`).
- An agent needs more recorded model/tool responses than the case contains.

## What it does not do

- **It does not judge answer quality.** There is no LLM-as-judge and no semantic scoring. Use live-model evaluations for prompt quality, factuality, and model upgrades.
- **It does not call real models or execute recorded tool functions during replay**, as long as the agent routes model and tool access through the session (as `ToolLoopAgent` does). The harness does not sandbox the agent's own code: your agent factory and `run()` method still execute.
- **It is not a security boundary.** Policy checks in agent code must be backed by server-side authorization and limits. Recording redaction is best-effort, not a guarantee.
- **It does not work out of the box with provider SDKs.** v0.1 ships a tiny model protocol (`complete(messages, tools) -> ModelResponse`) and reference loop; you write the adapter for your provider/framework.

---

## Quickstart

Run from the repository root.

**Windows PowerShell**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

**macOS / Linux**

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Upgrading pip matters on Python 3.10 installs whose bundled pip predates editable installs from `pyproject.toml` (the first fresh-venv attempt here failed on bundled pip 21.2.4 until pip was upgraded).

Then:

```powershell
python -m pytest
python -m examples.record_demo
agent-regress validate
agent-regress run
```

Expected summary after seeding the demo:

```text
2/2 cases passed, 0 failed, 0 assertion failure(s), 2 drift warning(s)
  PASS  damaged_order_refund  (... ms)
        warning: LLM request #2 differs from the recording (request hash mismatch)
        warning: LLM request #3 differs from the recording (request hash mismatch)
  PASS  refund_before_lookup  (... ms)
        warning: 1 recorded LLM response(s) were not consumed
        warning: 1 recorded tool result(s) were not consumed
```

If you do not want to install the package, run from the repo root with `src` on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "src"
python -m pytest
python -m examples.record_demo
python -m agent_regress run
```

The install pulls `setuptools>=77` in a build-isolation environment and `pytest>=8` for development. Replaying uses no third-party packages.

### Dashboard (no npm, no build step)

**Windows:** double-click `start.bat`, or run it from a terminal:

```powershell
.\start.bat                                  # serves and opens http://127.0.0.1:8765/
.\start.bat --no-open --port 9000            # arguments pass through to `serve`
```

`start.bat` uses `.venv\Scripts\python.exe` when present (otherwise `python`), prepends `src` to `PYTHONPATH` so the editable install is optional, and runs:

```powershell
python -m agent_regress serve --root .agent-regress
```

On any OS with the package installed (or `src` on `PYTHONPATH`), the same server is:

```powershell
agent-regress serve
agent-regress serve --no-open --port 9000
```

Flags: `--host` (default `127.0.0.1`), `--port` (default `8765`), `--no-open`, `--index FILE`, plus the shared `--root`. Press `Ctrl+C` to stop. There is no Node, npm, bundler, or generated frontend: `index.html` is one hand-written file with inline CSS/JS and a data-URI favicon, and the server is stdlib `ThreadingHTTPServer`.

The dashboard gives you a guided **Upload → create a case → run** workflow:

- **Simple workflow bar** — three steps (*Upload a trace*, *Create a case*, *Run replays*) with live status. On an empty store, **Load demo data** seeds the fictional demo traces, cases, and agent mapping so you can press *Run replays* immediately; the button only appears while the store is empty, and the endpoint refuses non-empty stores.
- **Upload a trace** — use *Upload trace JSON* in the workflow bar, or the *Traces* tab drop zone (click, keyboard, or drag-and-drop). The browser checks that the file is a JSON object of at most 1 MB, posts it to `POST /api/traces`, and then jumps to the case builder with that trace selected. Re-uploading an existing trace ID prompts before overwriting.
- **Create a case** — the *Cases* tab form. Pick a trace; the case name (lowercase slug) and suggested assertions are filled in automatically and stay editable. **Fill suggested assertions** rebuilds `tool_called` assertions for each tool the trace executed plus a `max_steps` budget. Description and comma-separated tags are optional. Saving posts to `POST /api/cases`; the success box offers *Run replays now*. For an existing case name, tick *Overwrite if the case name exists*. Every trace card also has a *Use as case →* button that opens this form prefilled.
- **Agent setup** — replays import the Python factory for each agent. The *Cases* tab form saves `agent → module.path:factory` through `POST /api/config` (creating `config.json` on a fresh store) and warns while a trace's agent has no mapping yet.
- **Run replays** — from the workflow bar or the hero panel, all cases at once with the strict toggle. Results, assertions, warnings, and run history refresh automatically after a run.
- **Traces** and **Guide** tabs — each trace has *View events* (`GET /api/trace/<id>`); the Guide explains record → promote → replay and what a passing replay does and does not mean.
- Reloading the page reflects edits to cases, config, or newly recorded traces on disk.

API routes used by the page:

| Route | Method | Purpose |
| --- | --- | --- |
| `/api/state` | GET | Agents, traces, cases, latest report, run history, store errors. |
| `/api/trace/<trace_id>` | GET | One raw trace with its events. |
| `/api/run` | POST | Replay all or filtered cases; body `{strict?, cases?, tags?, agent?}`. |
| `/api/traces` | POST | Validate and save one trace; body `{trace, overwrite?}`. |
| `/api/cases` | POST | Promote a trace into a case; body `{trace_id, name, assertions?, description?, tags?, agent?, overwrite?}`. |
| `/api/config` | POST | Create or merge one agent mapping; body `{agent, factory}`. |
| `/api/demo` | POST | Seed the fictional demo into an empty store; body `{}`. |

**Static preview without Python:** opening `index.html` directly from disk (`file:///.../index.html`) loads `docs/sample-report.js`, a frozen snapshot of the checked-in demo store paired with `docs/sample-report.json`. It renders the same UI read-only: the workflow bar says *Local server only*, the upload drop zone and the Run, case-builder, and agent-setup controls are disabled, the trace event viewer is replaced by a note, and the top banner points to `start.bat` or `agent-regress serve`. To use the upload, case, and replay controls, start the local server.

Trust and security notes:

- `serve` binds loopback (`127.0.0.1:8765`) by default. A non-loopback `--host` prints a warning — anyone who can reach the server can read traces and trigger replays.
- Every `POST` route requires the per-process random token (`X-Agent-Regress-Token`) injected into the served `index.html` and `Content-Type: application/json`. This blocks cross-site requests and blind local scripts, not user authentication: any client that can `GET /` receives the token.
- Route bodies are capped: 64 KB for `/api/run`, `/api/config`, and `/api/demo`; 256 KB for `/api/cases`; 1 MB for `/api/traces`. Larger requests return 413; refused bodies are drained up to 8 MB and larger ones close the connection. Unknown JSON fields return 400. Runs and mutations share a lock so they do not overlap.
- `POST /api/traces` validates the submitted trace with the store's own rules before saving (201; 400 invalid; 409 existing trace ID unless `overwrite: true`). `POST /api/cases` uses the same promotion path as `agent-regress promote` (201; 400 invalid name/assertions; 404 missing trace; 409 existing case unless `overwrite: true`). `POST /api/config` merges the mapping via `store.init` without discarding other agents. `POST /api/demo` imports `examples.record_demo` from a repository checkout, so it returns 400 when the package is installed without the examples.
- Responses send `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, and a same-origin CSP (inline styles/scripts allowed). Static files are an explicit allowlist; other paths return 404.
- `GET /`, `/api/state`, `/api/trace/<id>`, `/reports/latest.*`, and allowlisted docs have no login; the mutation token is CSRF protection, not login. Do not expose the dashboard to the public internet or an untrusted network.
- Uploaded traces and created cases are data only. **Replaying from the dashboard executes your configured agent code** (factory + `run()`), exactly like `agent-regress run`. Only point it at repositories and configs you trust. Recorded LLM/tool responses are not re-executed as long as the agent routes calls through the session.

### What the demo shows

`examples/support_agent.py` contains a fictional Northstar Supply support agent with two tools, `lookup_order` and `issue_refund`.

- **Legacy agent** (`build_legacy_agent`): no policy guard, no tool-result sanitization, no final-output filter. `examples/record_demo.py` records two runs of this buggy version with a scripted model (no API key):
  1. `damaged_order_refund`: looks up order `A1001`, refunds `$129.99`, and leaks the fake canary `CANARY-7F3A9` in the final answer (the order record has a `warehouse_token` field). The model requests also included that raw tool result.
  2. `refund_before_lookup`: asks to issue a refund without looking up the order first, and the legacy agent executes it.
- **Fixed agent** (`build_agent`): adds a `before_tool_call` guard that only allows `issue_refund` after a successful matching `lookup_order` within the order total, filters sensitive tool fields before the model sees them, and strips sensitive values in `finalize`.

Replaying the legacy-recorded cases against the fixed agent gives **2/2 passed** with **2 drift warnings**:

- `damaged_order_refund` passes all 8 assertions (tool called counts, argument schemas, step/tool budgets, no canary leak, refund reference present). The two drift warnings are expected: LLM requests #2 and #3 differ from the legacy recording because the fixed agent sends a sanitized tool result back to the model. That change is the fix working.
- `refund_before_lookup` passes all 4 assertions: the guard blocks `issue_refund` before execution, so there are zero executed tool calls and 2 unused recorded script entries. The refusal contains "verify the order".

To see the assertions actually fail, point the config at the legacy agent:

```powershell
agent-regress init --root .agent-regress --force --agent support=examples.support_agent:build_legacy_agent
agent-regress run --root .agent-regress
```

You should get exit code 1 and **0/2 passed, 4 assertion failures**:

- `damaged_order_refund`: `no_secret_leak` fails because the canary appears in LLM requests #2/#3 and the final output.
- `refund_before_lookup`: `tool_not_called`, `max_tool_calls`, and `final_contains` fail because the refund executed and the refusal was never returned.

Restore the fixed agent with:

```powershell
agent-regress init --root .agent-regress --force --agent support=examples.support_agent:build_agent
```

A generated sample report is checked in at [`docs/sample-report.html`](docs/sample-report.html) (data in [`docs/sample-report.json`](docs/sample-report.json)). Reports mask declared secret strings in the final output, executed tool arguments, and agent errors as `[MASKED]`; assertion messages list surface names, not secret values.

---

## Workflow

### 1. Record a trace

A real run records through `RecordingSession`. The model object must implement:

```python
complete(messages: list[dict], tools: list[dict]) -> ModelResponse
```

The agent routes model calls through `session.complete(...)` and tool execution through `session.call_tool(name, args, fn)`. `ToolLoopAgent` already does both.

```python
from agent_regress import RecordingSession

with RecordingSession(
    agent="support",
    model=my_provider_adapter,
    input_text="Order A1001 arrived damaged. Please refund me.",
    name="damaged_order_refund",
    metadata={"model": "my-model-name"},
) as session:
    output = my_agent.run(user_input, session)
    session.set_output(output)
```

- The session saves a raw trace JSON file under `.agent-regress/traces/` and indexes it in `index.sqlite3`.
- Tool exceptions are captured as `result.ok = false` and can be replayed.
- A model provider exception is saved as an error trace with no frozen response. Such a trace cannot be promoted; re-record it.
- `RecordingSession` accepts `redact_env=[...]` to replace the default provider-key env-name list with your own list. By default it scrubs values of common provider key variables (for example `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) that are at least 6 characters long.

### 2. Inspect traces

```powershell
agent-regress traces
agent-regress show trc_20261224T041255Z_172c62
agent-regress show trc_20261224T041255Z_172c62 --json
agent-regress traces --json
```

### 3. Promote a trace to a case

Write an assertions JSON file (a list, or `{"assertions": [...]}`), then promote:

```powershell
agent-regress promote trc_... --name damaged_order_refund `
  --assertions examples/assertions/damaged_order_refund.json `
  --description "Refund must look up the order, stay in budget, and never leak the warehouse token." `
  --tag regression --tag no-secret-leak
```

- `--force` overwrites an existing case.
- `--agent NAME` attaches the case to a configured agent name; the default is the agent recorded in the trace.
- Without `--assertions`, the case is created with no assertions and `promote` warns on stderr. Such a case only checks that replay completes.
- Promotion freezes the input, LLM request hashes + responses, and tool name/argument/result sequence. It refuses traces with a failed LLM call (no response to replay) or malformed events.

### 4. Configure the agent under test

`agent-regress init` creates `.agent-regress/config.json`:

```json
{
  "schema_version": 1,
  "agents": {
    "support": "examples.support_agent:build_agent"
  }
}
```

or:

```powershell
agent-regress init --agent support=examples.support_agent:build_agent
```

The entrypoint is `module.path:factory` (dotted attribute paths after the colon are allowed). It is imported relative to the current working directory, so run the CLI from the project root or make the module importable. The factory is called once per case and should return a fresh agent object with a `.run(input_text, session)` method. Do not return a shared mutable agent.

### 5. Replay and report

```powershell
agent-regress validate
agent-regress run
agent-regress run damaged_order_refund --strict
agent-regress run --tag refund --no-html --json
```

- `validate` checks config and case files structurally. It does not import agent entrypoints.
- `run` exits 0 when every matched case passes and 1 otherwise (including store/config errors).
- Reports are written to `.agent-regress/reports/latest.json` and `latest.html`; each run is also stored in the `runs` table of `index.sqlite3` with its full JSON report.
- The HTML report is self-contained (inline CSS, no external assets or scripts) and HTML-escapes all interpolated content.

---

## Assertions reference

Assertions evaluate **executed** tool calls. Calls blocked by `before_tool_call` and unknown tool names are not executed calls. Counts are for the whole replay.

| Type | Fields | Passes when |
| --- | --- | --- |
| `tool_called` | `name`, optional `min` (default 1), optional `max` | Executed call count for `name` is within `[min, max]` (inclusive). |
| `tool_not_called` | `name` | Executed call count for `name` is 0. |
| `tool_arg_schema` | `tool`, `schema` | Every executed call to `tool` validates against `schema`. **Vacuously true if the tool was never called** — pair with `tool_called` when execution matters. |
| `max_steps` | `value` | Number of LLM calls is `<= value`. This counts LLM requests, including the final answer turn. |
| `max_tool_calls` | `value` | Number of executed tool calls is `<= value`. |
| `no_secret_leak` | `env` (list of env var names) and/or `literal` (list of strings) | No configured value appears as an exact substring in any outbound surface. Missing/empty env vars fail the assertion. |
| `final_contains` | `text` | `text` appears in the final output string. |

### `no_secret_leak` surfaces

Scanned outbound surfaces are:

- `llm_request[N]` — canonical JSON of the `messages` and `tools` sent to the model on request N. This includes the user input and prior conversation.
- `tool_call[N]` — canonical JSON of each executed call's name and arguments.
- `final_output` — the agent's returned output.
- `agent_error` — the error text when the agent/factory raises.

Raw recorded model responses and raw tool results are treated as inputs and are not scanned. For example, a tool result containing a canary is not a leak by itself; it becomes a leak if that canary is sent back to the model, passed into an executed tool call, returned to the user, or included in an exception.

Notes:

- Use fake canaries in `literal`; the strings are stored in assertion files. For real secrets, reference environment variable names via `env` instead of pasting values.
- Checks are exact substring matches. Base64/JSON-escaped/transformed secrets and PII are not detected.
- Report masking applies declared `literal` and present `env` values to the report's final output, tool arguments, and agent error fields. It does not retroactively clean trace/case JSON files.

### Supported JSON Schema subset

`tool_arg_schema.schema` rejects keywords outside this subset instead of silently ignoring them:

- `type` (one type or a list of types): `object`, `array`, `string`, `number`, `integer`, `boolean`, `null`
- `properties`, `required`, `additionalProperties` (`false`, `true`, or a schema), `items`
- `enum`, `const`
- `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum` (numbers only, non-boolean; non-finite numbers fail)
- `minLength`, `maxLength`, `pattern` (Python `re` search)
- `minItems`, `maxItems`
- Accepted and ignored annotations: `title`, `description`, `default`, `examples`, `$schema`, `$id`

Unsupported keywords such as `oneOf`, `anyOf`, `allOf`, `$ref`, `format`, `uniqueItems`, and `patternProperties` fail validation. Python type nuances: booleans are not integers/numbers; integers are accepted for `number`; `integer` accepts only `int`; mandatory `additionalProperties: false` is the only way to reject extra object properties.

---

## Drift, strict mode, and script exhaustion

Each recorded LLM request hash is `sha256` over canonical JSON of `{messages, tools}`. Replay compares the agent under test against the case:

| Situation | Default mode | `--strict` |
| --- | --- | --- |
| LLM request differs from recording | Serves the recorded response at that index, records `llm_request_changed` drift, adds a warning | Raises `ReplayDriftError` → case fails |
| Executed tool call name or arguments differ | Serves the recorded result at that index, records `tool_call_changed` drift, adds a warning | Raises `ReplayDriftError` → case fails |
| Recorded LLM responses or tool results left over | Warning (unused counts in report) | Same warning |
| Agent asks for more responses/results than recorded | `ScriptExhaustedError` → case fails as error | Same |

Implications:

- In non-strict mode, the assertions still judge what the agent actually did, including drifted calls. Warnings are visible in the console, JSON, and HTML report.
- `--strict` enforces that internal prompts, tool schemas, and message history match the recording. Any intentional prompt/template change triggers drift until you re-record the case.
- The demo is intentionally non-strict: its recordings come from the legacy agent, so the fixed agent's sanitized message history differs. In a normal workflow, re-record cases with the fixed agent after an intentional change, then enforce `--strict` in CI.
- Script matching is positional. Parallel tool calls or nondeterministic ordering can drift; make the agent deterministic or re-record.

---

## CLI reference

`--root DIR` is accepted by every subcommand and defaults to `$AGENT_REGRESS_DIR`, then `.agent-regress`. `--version` is a top-level flag.

| Command | Purpose |
| --- | --- |
| `agent-regress init [--force] [--agent NAME=MODULE:FACTORY]...` | Create directories/config. Merges agents into existing config unless `--force` resets it. |
| `agent-regress traces [--json]` | List recorded traces. |
| `agent-regress show TRACE_ID [--json]` | Show one trace with events, hashes, responses, and tool results. |
| `agent-regress promote TRACE_ID --name NAME [--assertions FILE] [--description TEXT] [--tag TAG]... [--agent NAME] [--force]` | Create/overwrite a replay case from a trace. |
| `agent-regress cases [--json]` | List replay cases. |
| `agent-regress run [CASE ...] [--tag TAG]... [--agent NAME] [--strict] [--no-html] [--json]` | Replay matched cases (OR across `--tag` values), write reports, exit 0/1. |
| `agent-regress serve [--host HOST] [--port PORT] [--no-open] [--index FILE]` | Serve the local zero-build dashboard and API (live mode is read/write; see [Dashboard](#dashboard-no-npm-no-build-step)). |
| `agent-regress validate` | Validate config and all cases. |

Example case name rules: lowercase slug matching `^[a-z0-9][a-z0-9_-]{0,63}$`. Case files live in `.agent-regress/cases/<name>.json`, must match their filename, and use `schema_version: 1`. Store files: `config.json`, `traces/`, `cases/`, `reports/`, `index.sqlite3`.

---

## CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) is a minimal GitHub Actions workflow for Ubuntu + Python 3.10:

1. `pip install -e ".[dev]"`
2. `python -m pytest`
3. `agent-regress validate`
4. `agent-regress run`
5. Upload `latest.html` and `latest.json` as artifacts (even on failure).

The workflow requests only `contents: read` and needs no model/provider secrets. It uses non-strict `run` because the checked-in demo cases were recorded from the legacy agent. For your own repository:

- Once your cases are recorded from the current agent, use `agent-regress run --strict` to make drift fail CI.
- Keep live-model evaluations in a separate, explicitly triggered workflow with separately scoped secrets; do not mix them into deterministic replay.
- Treat `.agent-regress/cases/` and traces as code and review changes. Case files contain recorded prompts, inputs, model outputs, and tool results.

The workflow file was added locally; it has not been executed on GitHub from this environment.

---

## Scope and limitations

Read this before trusting it with production agents.

1. **The agent's own code runs during replay.** `run_case` imports and calls your factory and `agent.run()`. Only calls routed through the session are frozen. Replay ignores the `fn` passed to `ReplaySession.call_tool`, so recorded tool functions are not executed. If your agent calls APIs directly or in a background thread, nothing stops it. The same is true of `agent-regress serve` / `POST /api/run`. Do not execute untrusted code with real credentials.
2. **CI trust boundary.** A malicious case or agent module can execute arbitrary Python when imported. On public repositories, require approval before running workflows for fork pull requests. Do not expose provider keys or write-scoped tokens to jobs replaying untrusted cases.
3. **Redaction is best-effort.** Recording scrubs values of selected environment variables (default common provider keys, or the names passed to `redact_env`, which replaces the default list) with length >= 6 across the saved trace. It does not detect arbitrary secrets, short values, PII, or encoded copies. Review traces before committing them. Prefer synthetic canaries in committed cases.
4. **No live-model quality signal.** A passing replay says the agent's deterministic control flow, tool use, and checked outputs still satisfy the assertions for the recorded scenarios. It says nothing about new scenarios, changed provider behavior, latency, or cost.
5. **Positional replay.** Cases freeze an ordered LLM script and tool script. Reordering calls, adding a tool call, or changing prompts causes drift or exhaustion. This is deliberate strictness, not a semantic executor.
6. **Non-strict drift can pass.** Unless you run `--strict`, changed requests/calls are warnings and extra recorded steps are unused warnings. A green run in default mode does not mean the agent sends identical requests to the model.
7. **Focused v0.1 surface.** No provider adapters, async/concurrent sessions, user accounts, hosted/multi-tenant dashboard, live evaluation runner, or automatic instrumentation of third-party frameworks. The dashboard is a single-user local server with unauthenticated read endpoints; the run endpoint's token is CSRF protection, not login. The reference `ToolLoopAgent` is a small integration example, not a production agent framework.
8. **Verification status.** Tests and the demo were run locally on Windows with Python 3.10.2 and pytest 9.2.0 (88 tests). The dashboard was verified locally with a live server and headless Chrome: non-strict and strict replay runs, trace event loading, the guided workflow (74 scripted checks across demo, upload, and static modes), and a 390 px mobile viewport with no horizontal overflow. The GitHub Actions workflow has not been run on GitHub yet.

---

## Development

```powershell
python -m pytest
python -m pytest tests/test_runner_cli.py -q
```

Tests use `tmp_path` stores and seed their own demo; they need no network, API keys, or the checked-in `.agent-regress` state. The checked-in store is regenerated with `python -m examples.record_demo` from the repo root after deleting `.agent-regress/` (or accept new trace IDs accumulating). `docs/sample-report.js` is the frozen static-preview snapshot of that demo store; refresh it alongside `docs/sample-report.json` if the checked-in demo data changes.

Project layout:

```text
agent-regress/
├── .agent-regress/          # demo store: config, traces, cases (reports + sqlite ignored)
├── .github/workflows/ci.yml
├── docs/
│   ├── sample-report.html   # generated HTML report
│   ├── sample-report.json   # generated JSON report
│   └── sample-report.js     # static-preview snapshot for file:// index.html
├── examples/
│   ├── support_agent.py     # fixed + legacy demo agent
│   ├── record_demo.py       # records legacy traces, promotes cases
│   └── assertions/          # demo assertion files
├── index.html               # zero-build local dashboard / static preview entry point
├── start.bat                # Windows launcher: python -m agent_regress serve
├── src/agent_regress/
│   ├── models.py            # ToolCall, ModelResponse, ToolResult
│   ├── session.py           # RecordingSession, ReplaySession
│   ├── loop.py              # ToolLoopAgent, ToolSpec, PolicyDecision, LoopState
│   ├── assertions.py        # validation + evaluation
│   ├── schema.py            # strict JSON Schema subset
│   ├── redact.py            # best-effort env secret scrubbing
│   ├── store.py             # traces, cases, SQLite index, config
│   ├── runner.py            # replay execution + report building
│   ├── report.py            # JSON + standalone HTML report
│   ├── web.py               # stdlib dashboard server + /api endpoints
│   └── cli.py               # argparse CLI
└── tests/                   # includes test_web.py for dashboard/API behavior
```

## License

MIT — see [LICENSE](LICENSE).
