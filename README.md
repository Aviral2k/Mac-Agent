---
title: Mac Agent — Architecture & Internals
aliases:
  - mac_agent.py Docs
  - macOS Automation Engine
type: architecture-doc
status: active
language: python-stdlib
platform: macOS
created: 2026-12-21
tags:
  - engineering/architecture
  - python/stdlib
  - macos/automation
  - llm/agents
  - security/trust-boundary
---

# Mac Agent — Architecture & Developer Internals

> [!abstract] Architectural Thesis
> A zero-dependency, single-file macOS automation engine enforcing strict isolation between a **probabilistic control plane** (LLM JSON planner) and a **deterministic data plane** (static compiler, DAG scheduler, and native OS executor). LLM output is treated as untrusted declarative code, compiled into a validated Intermediate Representation (`ActionNode`), topologically ordered, and dispatched behind post-interpolation human-in-the-loop (HITL) gates.

---

## 1. Execution Pipeline & Trust Boundary

```mermaid
flowchart LR
    subgraph ControlPlane["Probabilistic Control Plane (Untrusted)"]
        A[User Intent] --> B["ask_llm()<br/>OpenAI-Compat HTTP<br/>temp=0 | 60s timeout"]
        B --> C["Raw LLM Payload<br/>(JSON / Markdown)"]
    end

    subgraph Compiler["Static Compiler & Trust Boundary"]
        C --> D["decode_llm_response()<br/>Fence Strip + Brace Slice"]
        D --> E["build_algorithm()<br/>Allowlist + 3-Color DFS Sort"]
    end

    subgraph DataPlane["Deterministic Data Plane (Trusted)"]
        E --> F["execute_algorithm()<br/>State Store + Edge Guards"]
        F --> G["_resolve_params()<br/>{step_id.output} Injection"]
        G --> H{Privileged?<br/>shell / applescript}
        H -- Yes --> I["HITL Gate [y/N]<br/>Post-Interpolation"]
        H -- No --> J["execute_node()<br/>subprocess argv | 30s timeout"]
        I -- Approved --> J
        J --> K[(macOS Native:<br/>open / osascript / zsh)]
    end
```

> [!info] Graph Topology Invariant
> Because `ActionNode.depends_on` is typed as `str | None`, every node has an in-degree of at most `1`. Valid plans are structurally a **forest of rooted trees** (chains and fan-out branches), not arbitrary multi-parent DAGs (no fan-in/join barriers).

---

## 2. Standard Library Dependency Matrix

Zero third-party packages (`requests`, `openai`, `python-dotenv`, `pydantic`). Every runtime concern maps directly to Python stdlib to eliminate supply-chain overhead:

| Module | Subsystem Role | Engineering Rationale |
| :--- | :--- | :--- |
| `__future__.annotations` | PEP 563 deferred typing | Enables `str \| None` unions and built-in generics with zero runtime annotation overhead. |
| `urllib.request` / `error` | Raw HTTP/JSON transport | Implements `/chat/completions` directly across Ollama, OpenAI, and Gemini's OpenAI shim. |
| `pathlib.Path` | Canonical `.env` lookup | `Path(__file__).resolve().parent` anchors resolution to the script directory, immune to `cwd` drift and symlinks. |
| `dataclasses` | Typed IR (`ActionNode`) | Lightweight schema with `field(default_factory=dict)` isolating per-node `params` state. |
| `subprocess` | Native macOS dispatch | Uses list-form `argv` (`shell=False`) for `open` and `osascript` to block metacharacter injection; isolates shell parsing strictly to `shell`. |
| `os` / `json` / `time` | Config, codec, pacing | Drives `os.environ.setdefault` precedence, JSON decoding, and clamped `time.sleep`. |

---

## 3. Subsystem & Function Internals

### Configuration & Provider Waterfall
- **`load_env(filename=".env")`**: Parses `KEY=VALUE`, strips optional `export ` prefixes and matched outer quotes (`'...'` / `"..."`). Uses `os.environ.setdefault()` to guarantee **12-Factor precedence**—shell/CI environment variables always win over `.env`.
- **`_resolve_cloud_config()`**: Evaluates providers in strict priority order:
  1. `LLM_API_KEY` *(generic override; defaults to OpenAI `/v1` + `gpt-4o-mini`)*
  2. `GEMINI_API_KEY` *(targets `/v1beta/openai` shim; defaults to `gemini-3.5-flash-lite`)*
  3. `OPENAI_API_KEY` *(defaults to OpenAI `/v1` + `gpt-4o-mini`)*

### LLM Transport (`ask_llm`)
- Locks `temperature: 0` and requests `response_format: {"type": "json_object"}`.
- Sets a `60s` socket timeout to absorb cold local Ollama model loads.
- **Exception Ordering**: Catches `urllib.error.HTTPError` *before* `urllib.error.URLError` (required because `HTTPError` subclasses `URLError`), normalizing transport, status, and schema failures into chained `RuntimeError` exceptions (`from e`).

### Decoder & Graph Compiler (`decode_llm_response`, `build_algorithm`)
- **`decode_llm_response(raw_text)`**: Hardens against local models (e.g., `llama3.2`) violating raw-JSON constraints via two-stage sanitization: Markdown fence removal followed by first-`{` to last-`}` substring extraction prior to `json.loads`.
- **`build_algorithm(raw_steps)`**: Two-pass static compiler:
  - **Pass 1 (Symbol Table & Allowlist)**: Enforces unique non-empty `id`s, `dict` typing on `params`, and strict membership in `ALLOWED_ACTIONS` / `ALLOWED_RUN_IF` (rejects hallucinated pipe-joined verbs like `"shell|open_app"`).
  - **Pass 2 (3-Color DFS Topological Sort)**: Tracks `visiting` (active stack) and `visited` (finalized) sets in $O(V)$ time and space ($E \le V$). Fails fast on missing upstream IDs or cycles before any OS side effect occurs. Dict insertion order keeps independent subtrees deterministic.

### Execution Engine (`execute_algorithm`, `execute_node`)

> [!note]- Helper Internals (Click to Expand)
> - **`_resolve_params(params, state)`**: Single-pass substring replacement of `{step_id.output}` across top-level string values in `params`.
> - **`_should_run(node, state)`**: Evaluates `run_if` predicates against `state[node.depends_on]["ok"]`. Root nodes (`depends_on is None`) and `run_if == "always"` execute unconditionally.
> - **`_escape_applescript(text)`**: Escapes `\` and `"` and flattens `\r`/`\n` into spaces before building `osascript -e 'display notification ...'`.
> - **Output Coalescing**: `execute_node` normalizes subprocess results via `proc.stdout.strip() or proc.stderr.strip() or "Done"`, prioritizing `stdout` while ensuring non-empty downstream payloads.
> - **Built-in Regression Fixture**: `DEMO_LLM_RESPONSE` deliberately defines `notify_done` before `make_folder` and `open_notes` to validate topological sorting and `{make_folder.output}` interpolation offline.

---

## 4. Security Model & Controls

> [!tip] Defense-in-Depth Boundaries
> - **Closed Capability Surface**: `ALLOWED_ACTIONS` (`open_app`, `open_url`, `applescript`, `notify`, `shell`, `wait`) rejects unauthorized verbs at compile time.
> - **Post-Interpolation HITL Gate**: Approval prompts (`[y/N]`) for `shell` and `applescript` fire *after* `_resolve_params()`, so the operator audits the exact materialized command—never an abstract template.
> - **URI Scheme Restriction**: `open_url` allows only `http://` and `https://`, blocking macOS `open` abuse via `file://`, `javascript:`, or custom app URL handlers.
> - **Resource Bounds**: `wait` clamps duration to `[0.0, 60.0]` seconds; `subprocess.run` enforces a hard `timeout=30` on all child processes.
> - **No Implicit Shell**: Non-shell actions execute via `argv` lists (`open -a`, `open`, `osascript -e`), bypassing `/bin/zsh`.

---

## 5. Production Caveats & Extension Traps

> [!danger] Indirect Injection via Output Interpolation
> `_resolve_params()` performs raw string substitution without shell or AppleScript quoting. Upstream `stdout` containing quotes, semicolons, or `$(...)` injected into a downstream `shell` or `applescript` step alters command syntax. **Never** run chained dynamic plans with `require_approval=False`.  > [!warning] Runtime Edge Cases to Watch > - **Skipped vs. Failed Ambiguity**: Skipped steps write `{"ok": False, "output": "skipped"}` to `state`. A downstream step with `run_if: "on_failure"` targeting a *skipped* node will trigger—the state machine does not separate `skipped` from `failed`. > - **Async LaunchServices Exit Codes**: `open -a <App>` returns `0` immediately on launch dispatch, before UI or AppleScript dictionaries initialize. Insert an explicit `wait` node before targeting a newly opened app with `applescript`. > - **Shallow Interpolation**: `_resolve_params()` only mutates top-level string values inside `params`; nested dicts/lists remain untouched. > - **`.env` Inline Comments**: `load_env()` does not strip trailing `# comments` on value lines or expand `$VAR` references.
> - **Gemini Default Model Pin**: `_resolve_cloud_config()` defaults to `"gemini-3.5-flash-lite"` if `GEMINI_MODEL` is unset. Pin `GEMINI_MODEL` explicitly in `.env` if your endpoint returns HTTP `404`.
> - **Single-Parent Limit**: Supporting fan-in convergence (waiting on multiple steps) requires migrating `depends_on: str | None` to `list[str]` and updating both `build_algorithm()` DFS traversal and `_should_run()` predicate aggregation.
