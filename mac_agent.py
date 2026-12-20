from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# ==========================================
# 0. LOCAL .ENV LOADER (100% Standard Library)
# ==========================================

def load_env(filename: str = ".env") -> None:
    """
    Script ke same folder mein maujood .env file se keys load karta hai.
    Terminal mein pehle se set env variables ko overwrite nahi karta.
    """
    env_path = Path(__file__).resolve().parent / filename
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]

        if key:
            os.environ.setdefault(key, value)


# ==========================================
# 1. SAFETY WHITELIST & LLM INSTRUCTIONS
# ==========================================

ALLOWED_ACTIONS = {"open_app", "open_url", "applescript", "notify", "shell", "wait"}
ALLOWED_RUN_IF = {"always", "on_success", "on_failure"}

SYSTEM_PROMPT = """
You are a macOS automation planner. Convert the user's request into a valid JSON plan.

Available actions (pick EXACTLY ONE per step, never use "|"):
1. open_app -> params: {"app": "Safari"}
2. open_url -> params: {"url": "https://example.com"}
3. applescript -> params: {"script": "set volume with output muted"}
4. notify -> params: {"title": "Agent", "message": "Done"}
5. shell -> params: {"command": "mkdir -p ~/Desktop/Focus"}
6. wait -> params: {"seconds": 2}

Allowed run_if values (pick EXACTLY ONE): "always", "on_success", "on_failure".

Example 1:
User: open Safari
Output:
{
  "goal": "Open Safari browser",
  "inferences": ["User wants to launch Safari on macOS."],
  "steps": [
    {
      "id": "step_1",
      "action": "open_app",
      "params": {"app": "Safari"},
      "depends_on": null,
      "run_if": "always"
    }
  ]
}

Example 2:
User: create Focus folder on Desktop and open Notes
Output:
{
  "goal": "Create Focus folder on Desktop and open Notes",
  "inferences": ["Create the folder using shell mkdir first.", "Open Notes after the folder is ready."],
  "steps": [
    {
      "id": "step_1",
      "action": "shell",
      "params": {"command": "mkdir -p ~/Desktop/Focus"},
      "depends_on": null,
      "run_if": "always"
    },
    {
      "id": "step_2",
      "action": "open_app",
      "params": {"app": "Notes"},
      "depends_on": "step_1",
      "run_if": "on_success"
    }
  ]
}

Rules:
- Return ONLY raw JSON matching the examples above.
- Never put "|" inside "action" or "run_if".
- Use exact macOS app names (like "Safari", "Activity Monitor", "Notes", "Google Chrome").
- You may reference an earlier step's output using {step_id.output}.
""".strip()


@dataclass
class ActionNode:
    """Algorithm ka ek single executable step."""
    id: str
    action: str
    params: dict = field(default_factory=dict)
    depends_on: str | None = None
    run_if: str = "on_success"


# ==========================================
# 2. LLM CLIENT (100% Standard Library)
# ==========================================

def ask_llm(user_goal: str, base_url: str, model: str, api_key: str = "") -> str:
    """
    Kisi bhi OpenAI-compatible API (Local Ollama, OpenAI, ya Gemini)
    ko bina kisi external library ke call karta hai.
    """
    endpoint = base_url.rstrip("/") + "/chat/completions"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_goal},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(
        url=endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.loads(response.read().decode("utf-8"))
            return body["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        error_detail = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"API HTTP Error {e.code}: {error_detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"Server se connect nahi ho paya ({endpoint}). "
            f"Agar Ollama use kar rahe hain to check karein ki Ollama chal raha hai. Detail: {e.reason}"
        ) from e
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        raise RuntimeError(f"API se unexpected response aaya: {e}") from e


# ==========================================
# 3. DECODER & ALGORITHM BUILDER
# ==========================================

def decode_llm_response(raw_text: str) -> tuple[str, list[str], list[dict]]:
    """LLM ke raw text se clean JSON nikal kar goal, inferences aur steps deta hai."""
    cleaned = raw_text.strip()

    if cleaned.startswith("```"):
        parts = cleaned.split("\n", 1)
        if len(parts) == 2:
            cleaned = parts[1].rsplit("```", 1)[0].strip()

    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]

    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("LLM response ek valid JSON object nahi hai.")

    goal = str(data.get("goal", "Unnamed task"))
    inferences = data.get("inferences", [])
    steps = data.get("steps", [])

    if not isinstance(inferences, list) or not isinstance(steps, list):
        raise ValueError("'inferences' aur 'steps' list hone chahiye.")

    return goal, [str(x) for x in inferences], steps


def build_algorithm(raw_steps: list[dict]) -> list[ActionNode]:
    """
    Har step ko validate karta hai aur depends_on ke hisab se
    Topological Sort karke sahi execution order banata hai.
    """
    nodes_by_id: dict[str, ActionNode] = {}

    for step in raw_steps:
        if not isinstance(step, dict):
            raise ValueError("Har step ek JSON object hona chahiye.")

        step_id = str(step.get("id", "")).strip()
        action = str(step.get("action", "")).strip()
        params = step.get("params", {})
        depends_on = step.get("depends_on")
        run_if = str(step.get("run_if", "on_success")).strip()

        if not step_id:
            raise ValueError("Kisi step mein 'id' missing hai.")
        if step_id in nodes_by_id:
            raise ValueError(f"Duplicate step id mili: '{step_id}'")
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"Blocked unauthorized action: '{action}'")
        if not isinstance(params, dict):
            raise ValueError(f"Step '{step_id}' ke params dictionary hone chahiye.")
        if run_if not in ALLOWED_RUN_IF:
            raise ValueError(f"Step '{step_id}' mein invalid run_if: '{run_if}'")

        if isinstance(depends_on, str):
            depends_on = depends_on.strip() or None
        elif depends_on is not None:
            raise ValueError(f"Step '{step_id}' ka depends_on string ya null hona chahiye.")

        nodes_by_id[step_id] = ActionNode(
            id=step_id,
            action=action,
            params=params,
            depends_on=depends_on,
            run_if=run_if,
        )

    ordered: list[ActionNode] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node_id: str) -> None:
        if node_id in visited:
            return
        if node_id in visiting:
            raise ValueError(f"Circular dependency detected at '{node_id}'")

        visiting.add(node_id)
        node = nodes_by_id[node_id]

        if node.depends_on:
            if node.depends_on not in nodes_by_id:
                raise ValueError(
                    f"Missing dependency '{node.depends_on}' for step '{node_id}'"
                )
            visit(node.depends_on)

        visiting.remove(node_id)
        visited.add(node_id)
        ordered.append(node)

    for nid in nodes_by_id:
        visit(nid)

    return ordered


# ==========================================
# 4. MACOS EXECUTOR
# ==========================================

def _escape_applescript(text: str) -> str:
    """AppleScript string ko safe banata hai taki quotes ya newline se crash na ho."""
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _resolve_params(params: dict, state: dict[str, dict]) -> dict:
    """Params ke andar {step_id.output} ko pichle step ke actual output se replace karta hai."""
    resolved = {}
    for key, value in params.items():
        if isinstance(value, str):
            updated = value
            for step_id, result in state.items():
                updated = updated.replace(f"{{{step_id}.output}}", str(result["output"]))
            resolved[key] = updated
        else:
            resolved[key] = value
    return resolved


def _should_run(node: ActionNode, state: dict[str, dict]) -> bool:
    """Decide karta hai ki depends_on aur run_if ke hisab se yeh step chalna chahiye ya nahi."""
    if not node.depends_on or node.run_if == "always":
        return True

    prev_ok = state[node.depends_on]["ok"]
    if node.run_if == "on_success":
        return prev_ok
    if node.run_if == "on_failure":
        return not prev_ok
    return False


def execute_node(node: ActionNode, state: dict[str, dict], require_approval: bool = True) -> dict:
    """Ek single ActionNode ko macOS native tool ke zariye execute karta hai."""
    params = _resolve_params(node.params, state)

    if require_approval and node.action in {"shell", "applescript"}:
        preview = params.get("command") or params.get("script") or ""
        answer = input(f"  [Approval Required] Run {node.action}: `{preview}` ? [y/N]: ")
        if answer.strip().lower() != "y":
            return {"ok": False, "output": "Skipped by user"}

    if node.action == "wait":
        try:
            seconds = float(params.get("seconds", 1))
        except (TypeError, ValueError):
            return {"ok": False, "output": "Invalid seconds value"}
        seconds = max(0.0, min(seconds, 60.0))
        time.sleep(seconds)
        return {"ok": True, "output": f"waited {seconds}s"}

    if node.action == "open_app":
        app_name = str(params.get("app", "")).strip()
        if not app_name:
            return {"ok": False, "output": "Missing 'app' parameter"}
        cmd = ["open", "-a", app_name]

    elif node.action == "open_url":
        url = str(params.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "output": f"Blocked unsafe URL: {url}"}
        cmd = ["open", url]

    elif node.action == "applescript":
        script = str(params.get("script", "")).strip()
        if not script:
            return {"ok": False, "output": "Missing 'script' parameter"}
        cmd = ["osascript", "-e", script]

    elif node.action == "notify":
        title = _escape_applescript(str(params.get("title", "Mac Agent")))
        message = _escape_applescript(str(params.get("message", "")))
        cmd = ["osascript", "-e", f'display notification "{message}" with title "{title}"']

    elif node.action == "shell":
        command = str(params.get("command", "")).strip()
        if not command:
            return {"ok": False, "output": "Missing 'command' parameter"}
        cmd = ["/bin/zsh", "-c", command]

    else:
        return {"ok": False, "output": f"Unsupported action: {node.action}"}

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        output = proc.stdout.strip() or proc.stderr.strip() or "Done"
        return {"ok": proc.returncode == 0, "output": output}
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "Command timed out after 30 seconds"}
    except OSError as e:
        return {"ok": False, "output": f"OS execution error: {e}"}


def execute_algorithm(algorithm: list[ActionNode], require_approval: bool = True) -> dict[str, dict]:
    """Poore sorted algorithm ko step-by-step chalata hai."""
    state: dict[str, dict] = {}

    for node in algorithm:
        if not _should_run(node, state):
            print(f"[SKIP] {node.id} ({node.action}) - condition '{node.run_if}' not met")
            state[node.id] = {"ok": False, "output": "skipped"}
            continue

        print(f"[RUN]  {node.id} -> {node.action} {node.params}")
        result = execute_node(node, state, require_approval=require_approval)
        state[node.id] = result

        status = "OK" if result["ok"] else "FAIL"
        print(f"       [{status}] {result['output']}")

    return state


def run_pipeline(raw_response: str, require_approval: bool = True) -> None:
    """Decode -> Validate & Sort -> Execute ka poora flow."""
    goal, inferences, raw_steps = decode_llm_response(raw_response)

    print(f"\nGoal: {goal}")
    print("Decoded Logical Inferences:")
    for i, inf in enumerate(inferences, 1):
        print(f"  {i}. {inf}")

    algorithm = build_algorithm(raw_steps)
    print("\nConstructed Execution Order:", [n.id for n in algorithm], "\n")

    execute_algorithm(algorithm, require_approval=require_approval)


# ==========================================
# 5. BUILT-IN OFFLINE DEMO & INTERACTIVE RUNNER
# ==========================================

DEMO_LLM_RESPONSE = r"""
{
  "goal": "Prepare a workspace folder, open Notes, and notify the user",
  "inferences": [
    "Creating a timestamped folder avoids overwriting previous work.",
    "Notes should open only after the folder is ready.",
    "A macOS notification confirms the workflow finished smoothly."
  ],
  "steps": [
    {
      "id": "notify_done",
      "action": "notify",
      "params": {
        "title": "Focus Agent",
        "message": "Workspace ready at {make_folder.output}"
      },
      "depends_on": "open_notes",
      "run_if": "on_success"
    },
    {
      "id": "make_folder",
      "action": "shell",
      "params": {
        "command": "DIR=~/Desktop/Focus_$(date +%H%M); mkdir -p \"$DIR\" && echo \"$DIR\""
      },
      "depends_on": null,
      "run_if": "always"
    },
    {
      "id": "open_notes",
      "action": "open_app",
      "params": {
        "app": "Notes"
      },
      "depends_on": "make_folder",
      "run_if": "on_success"
    }
  ]
}
"""


def _resolve_cloud_config() -> tuple[str, str, str] | None:
    """Reads cloud API config from .env or OS environment variables."""
    llm_key = (os.getenv("LLM_API_KEY") or "").strip()
    if llm_key:
        return (
            (os.getenv("LLM_BASE_URL") or "").strip() or "https://api.openai.com/v1",
            (os.getenv("LLM_MODEL") or "").strip() or "gpt-4o-mini",
            llm_key,
        )

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        return (
            (os.getenv("GEMINI_BASE_URL") or "").strip()
            or "https://generativelanguage.googleapis.com/v1beta/openai",
            (os.getenv("GEMINI_MODEL") or "").strip() or "gemini-3.5-flash-lite",
            gemini_key,
        )

    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if openai_key:
        return (
            (os.getenv("OPENAI_BASE_URL") or "").strip() or "https://api.openai.com/v1",
            (os.getenv("OPENAI_MODEL") or "").strip() or "gpt-4o-mini",
            openai_key,
        )

    return None

def main() -> None:
    load_env()

    print("=== Plain Python macOS Automation Agent ===")
    print("Mode chunein:")
    print("  1. Offline Demo Mode (bina internet/API ke turant test karein)")
    print("  2. Local Ollama (Free, Mac par locally chalne wala LLM)")
    print("  3. Cloud API (OpenAI ya Gemini API key ke saath)")

    choice = input("\nOption [1/2/3] (default 1): ").strip() or "1"

    if choice == "1":
        print("\n--- Offline Demo Chal Raha Hai ---")
        run_pipeline(DEMO_LLM_RESPONSE, require_approval=True)
        return

    if choice == "2":
        base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        model = os.getenv("OLLAMA_MODEL", "llama3.2")
        api_key = "ollama"
        print(f"\nConnected to Local Ollama -> {base_url} (model: {model})")

    elif choice == "3":
        config = _resolve_cloud_config()
        if not config:
            print("\nError: Koi API key nahi mili. Apni .env file mein inmein se koi ek add karein:")
            print("  GEMINI_API_KEY=your_gemini_key")
            print("  OPENAI_API_KEY=your_openai_key")
            return
        base_url, model, api_key = config
        print(f"\nConnected to Cloud API -> {base_url} (model: {model})")

    else:
        print("Invalid option.")
        return

    print("Apna kaam type karein (band karne ke liye 'exit' likhein):")
    while True:
        try:
            user_goal = input("\nTask > ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nBye!")
            break

        if not user_goal:
            continue
        if user_goal.lower() in {"exit", "quit"}:
            print("Bye!")
            break

        try:
            raw_response = ask_llm(
                user_goal=user_goal,
                base_url=base_url,
                model=model,
                api_key=api_key,
            )
            run_pipeline(raw_response, require_approval=True)
        except Exception as e:
            print(f"\n[ERROR] {e}")


if __name__ == "__main__":
    main()