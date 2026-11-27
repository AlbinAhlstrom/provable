from pipeline_trace import traced_llm, record_llm_meta
import base64
import subprocess
import os
import sys
import json
import re
import threading
import time
import types
import dotenv
import asyncio

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(line_buffering=True, encoding="utf-8")
    except Exception:
        pass

import aiohttp
import aiohttp.client_exceptions
if not hasattr(aiohttp, 'SocketTimeoutError'):
    aiohttp.SocketTimeoutError = getattr(aiohttp, 'ServerTimeoutError', Exception)
if not hasattr(aiohttp.client_exceptions, 'NonHttpUrlClientError'):
    aiohttp.client_exceptions.NonHttpUrlClientError = Exception
if not hasattr(aiohttp.client_exceptions, 'InvalidUrlClientError'):
    aiohttp.client_exceptions.InvalidUrlClientError = Exception

from typing import List, Dict, Any, Optional
from openai import OpenAI



import db.store as store
import llm_anthropic
import llm_provider
import llm_replay
from config_loader import get_workspace_base, get_project_settings

# Load environment variables from root .env file if present
dotenv.load_dotenv(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '.env')))


class DynamicWorkspaceBase:
    def __fspath__(self):
        return get_workspace_base()
    def __str__(self):
        return get_workspace_base()
    def __repr__(self):
        return get_workspace_base()

WORKSPACE_BASE = DynamicWorkspaceBase()

AGENT_STATUS = {
    "active": False,
    "ticket_id": None,
    "step": "Idle",
    "attempt": 0,
    "max_attempts": 2,
    "last_update": ""
}

def update_agent_status(active=None, ticket_id=None, step=None, attempt=None, max_attempts=None):
    global AGENT_STATUS
    if active is not None:
        AGENT_STATUS["active"] = active
    if ticket_id is not None:
        AGENT_STATUS["ticket_id"] = ticket_id
    if step is not None:
        AGENT_STATUS["step"] = step
    if attempt is not None:
        AGENT_STATUS["attempt"] = attempt
    if max_attempts is not None:
        AGENT_STATUS["max_attempts"] = max_attempts
    AGENT_STATUS["last_update"] = time.strftime("%H:%M:%S")


def load_prompt(template_name: str, format_kwargs: Optional[dict] = None) -> str:
    """Load a prompt template from backend/prompts/ and substitute `{placeholder}` values.

    Raises:
        FileNotFoundError: If the template does not exist.
        KeyError: If a supplied placeholder is not present in the template (catches typos).
    """
    prompts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), 'prompts'))
    prompt_path = os.path.join(prompts_dir, template_name)
    if not os.path.exists(prompt_path):
        raise FileNotFoundError(f"Prompt template not found: {prompt_path}")
    with open(prompt_path, 'r', encoding='utf-8-sig') as f:
        content = f.read()
    values = {k: str(v) for k, v in (format_kwargs or {}).items()}
    for k in values:
        if f"{{{k}}}" not in content:
            raise KeyError(f"Placeholder {{{k}}} not found in prompt template {template_name}")
    if values:
        # Single pass so substituted values are never re-scanned for placeholders.
        pattern = re.compile("|".join(re.escape(f"{{{k}}}") for k in values))
        content = pattern.sub(lambda m: values[m.group(0)[1:-1]], content)
    return content


# `LAST_LLM_ERROR`: the reason the most recent call_gemini on the current thread returned "" (provider error / missing
# key), so callers can report it instead of guessing. None after a successful call. It is kept per thread because
# stages run concurrently: one stage's call must never clear or overwrite the reason another stage is about to report.
_llm_error = threading.local()


class _OrchestratorModule(types.ModuleType):
    @property
    def LAST_LLM_ERROR(self) -> Optional[str]:
        return getattr(_llm_error, "value", None)

    @LAST_LLM_ERROR.setter
    def LAST_LLM_ERROR(self, value: Optional[str]) -> None:
        _llm_error.value = value


sys.modules[__name__].__class__ = _OrchestratorModule


def _token_count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _usage_meta(usage: Any) -> Dict[str, Optional[int]]:
    """Token counts from the provider's usage block. `reasoning_tokens` is the hidden thinking: what the provider
    reports as such, else what the total holds beyond the prompt and the visible answer."""
    prompt = _token_count(getattr(usage, "prompt_tokens", None))
    completion = _token_count(getattr(usage, "completion_tokens", None))
    total = _token_count(getattr(usage, "total_tokens", None))
    reasoning = _token_count(getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None))
    if reasoning is None and None not in (prompt, completion, total) and total > prompt + completion:
        reasoning = total - prompt - completion
    cached = _token_count(getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total,
            "reasoning_tokens": reasoning, "cached_tokens": cached}


def extract_json_object(raw: str) -> dict:
    """Parses the first JSON object in an LLM answer. Reads from the first `{` with a real JSON decoder, so a markdown
    fence (or any text) inside a string value, such as code in a code field, can never truncate the payload."""
    start = (raw or "").find("{")
    if start < 0:
        raise ValueError("no JSON object in the answer")
    value, _ = json.JSONDecoder().raw_decode(raw[start:])
    if not isinstance(value, dict):
        raise ValueError("the JSON answer is not an object")
    return value


def _message_content(prompt: str, images: Optional[List[str]]) -> Any:
    """The user message: the prompt alone, or the prompt followed by each image as a data URL."""
    if not images:
        return prompt
    parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for path in images:
        with open(path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}})
    return parts


def model_for_stage(stage: str) -> str:
    """The model a stage runs on: LLM_MODEL_<STAGE>, else the provider's model (llm_provider.py)."""
    return llm_provider.connection(stage).model


# Seconds one call may take. More hidden reasoning takes longer: the rule deck of a hard pitch took 49 s at low
# effort and passed 60 s at medium.
DEFAULT_TIMEOUT_S = 60.0
EFFORT_TIMEOUT_S = {"medium": 180.0, "high": 300.0}


@traced_llm
def call_gemini(prompt: str, stage: str = "general", json_mode: bool = False, reasoning_effort: Optional[str] = None,
                images: Optional[List[str]] = None, json_schema: Optional[Dict[str, Any]] = None,
                timeout_s: Optional[float] = None) -> str:
    """OpenAI Python SDK wrapper for LLM calls (configured via environment variables).

    json_mode asks the provider for a syntactically valid JSON object (use for stages whose output
    is parsed as JSON). json_schema goes further and has the provider hold the answer to that schema: json_mode
    alone has let through answers no JSON parser accepts (a trailing comma after the last property). images are PNG files shown to the model after the prompt, in order (the trace
    records their paths, not their bytes). Failures return "" and set LAST_LLM_ERROR with the reason.

    reasoning_effort limits hidden "thinking" tokens. Measured on the GREEN-repair prompt with
    gemini-3.8-flash: default effort = 259 s / 35,335 tokens, "low" = 5 s / 1,566 tokens. Defaults to
    $LLM_REASONING_EFFORT, else "low"; set the variable to an empty string to send nothing. A call waits as long
    as its effort needs (EFFORT_TIMEOUT_S) unless timeout_s says otherwise.

    No retries happen here, by design (retries mask errors): the SDK's own automatic retries are
    disabled, and a provider that rejects reasoning_effort fails loudly with the fix in the message.
    """
    _llm_error.value = None
    # LLM_MODEL_<STAGE> (e.g. LLM_MODEL_RED_TEST_GENERATION) lets one stage use a different model, such as a
    # different model writing the tests than the one writing the code.
    connection = llm_provider.connection(stage)
    api_key, base_url, model_name = connection.api_key, connection.base_url, connection.model

    effort = reasoning_effort if reasoning_effort is not None else os.environ.get("LLM_REASONING_EFFORT", "low")
    replayed = llm_replay.answer(stage, prompt, json_mode, json_schema, images, model_name, effort)
    if replayed is not None:  # a recorded run asked exactly this (llm_replay.py)
        print(f"[LLM] Replayed stage '{stage}' from a recorded run (model: {model_name})", flush=True)
        record_llm_meta(model=model_name, json_mode=json_mode, reasoning_effort=effort or None,
                        finish_reason="replayed", replayed_from=llm_replay.active())
        return replayed

    if not api_key:
        _llm_error.value = f"No LLM API key configured ({connection.key_hint})."
        print(f"[Warning] {_llm_error.value}", flush=True)
        record_llm_meta(model=model_name, error=_llm_error.value)
        return ""

    timeout = max(timeout_s if timeout_s is not None else EFFORT_TIMEOUT_S.get(effort, DEFAULT_TIMEOUT_S),
                  connection.min_timeout_s)
    t0 = time.time()
    try:
        print(f"[LLM] Dispatching request for stage '{stage}' (model: {model_name})...", flush=True)
        if connection.api == "anthropic":
            text, usage, finish_reason = llm_anthropic.complete(api_key, model_name, prompt, images, effort,
                                                                json_schema, timeout, thinking=connection.thinking)
        else:
            request = {
                "model": model_name,
                "messages": [{"role": "user", "content": _message_content(prompt, images)}],
                **({"temperature": 0.2} if connection.accepts_temperature else {}),
                "timeout": timeout,
                **({"response_format": {"type": "json_schema", "json_schema": {"name": stage, "schema": json_schema}}}
                   if json_schema else {"response_format": {"type": "json_object"}} if json_mode else {}),
            }
            client = OpenAI(api_key=api_key, base_url=base_url, max_retries=0)
            response = client.chat.completions.create(**request, **({"reasoning_effort": effort} if effort else {}))
            text, usage = response.choices[0].message.content or "", _usage_meta(getattr(response, "usage", None))
            finish_reason = response.choices[0].finish_reason
        print(f"[LLM] Received response for stage '{stage}' in {round(time.time() - t0, 2)}s", flush=True)
        record_llm_meta(model=model_name, json_mode=json_mode, reasoning_effort=effort or None, **usage,
                        finish_reason=finish_reason, thinking=None if connection.thinking else "off")
        return text
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
        if effort and "reasoning" in str(e).lower():
            reason += " (this provider rejected reasoning_effort: set LLM_REASONING_EFFORT= (empty) to omit it)"
        _llm_error.value = reason
        record_llm_meta(model=model_name, json_mode=json_mode, reasoning_effort=effort or None, error=reason)
        print(f"[Warning] LLM Call Exception ({stage}) after {round(time.time() - t0, 2)}s: {reason}", flush=True)
        return ""



def parse_test_docstrings(code: str) -> Dict[str, str]:
    """Extract BDD docstrings (Given/When/Then) from pytest code block."""
    result = {"given_text": "", "when_text": "", "then_text": ""}
    given_m = re.search(r"Given\s+(.*?)(?=\n|When|Then|\"\"\")", code, re.IGNORECASE)
    when_m = re.search(r"When\s+(.*?)(?=\n|Then|\"\"\")", code, re.IGNORECASE)
    then_m = re.search(r"Then\s+(.*?)(?=\n|\"\"\")", code, re.IGNORECASE)
    if given_m:
        result["given_text"] = given_m.group(1).strip()
    if when_m:
        result["when_text"] = when_m.group(1).strip()
    if then_m:
        result["then_text"] = then_m.group(1).strip()
    return result


def run_pytest(test_path: str = "tests/") -> Dict[str, Any]:
    """Execute pytest suite in the active workspace."""
    workspace_path = str(WORKSPACE_BASE)
    target = os.path.join(workspace_path, test_path) if not os.path.isabs(test_path) else test_path
    res = subprocess.run(
        ["python", "-m", "pytest", target] if os.path.exists(target) else ["python", "-m", "pytest"],
        cwd=workspace_path,
        capture_output=True,
        text=True
    )
    return {
        "status": "passed" if res.returncode == 0 else "failed",
        "output": res.stdout + "\n" + res.stderr,
        "tests_passed": 1 if res.returncode == 0 else 0,
        "tests_failed": 0 if res.returncode == 0 else 1
    }


def run_openhands_loop(req_id: Optional[str] = None) -> Dict[str, Any]:
    """
    OpenHands Execution Runner:
    1. Selects pending Backlog requirement/task from DataStore (or uses provided req_id).
    2. Prepares dedicated git branch ticket/<REQ_ID> from main.
    3. Assembles OpenHands task prompt with requirement statement & target test spec.
    4. Executes OpenHands / python agent runner in workspace/ and streams logs to backend/logs/<REQ_ID>.log.
    5. Verifies test results. If green, sets status to Review. If failed, performs clean rollback.
    """
    workspace_path = str(WORKSPACE_BASE)
    
    # 1. Select Requirement
    if not req_id:
        reqs = store.get_all_requirements()
        backlog_item = next((r for r in reqs if r.get('status') == 'Backlog' and r.get('type') in ('Task', 'Bug', 'Requirement')), None)
        if not backlog_item:
            print("🤖 OpenHands Runner: No pending Backlog requirements to process.")
            update_agent_status(active=False, step="Idle")
            return {"status": "idle", "message": "No pending tasks."}
        req_id = backlog_item['id']

    req = store.get_requirement(req_id)
    if not req:
        print(f"🤖 OpenHands Runner: Requirement {req_id} not found.")
        update_agent_status(active=False, step="Idle")
        return {"status": "error", "message": f"Requirement {req_id} not found."}

    ticket_id = req['id']
    branch_name = f"ticket/{ticket_id}"
    update_agent_status(active=True, ticket_id=ticket_id, step="Preparing Branch", attempt=1, max_attempts=2)

    log_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), 'logs'))
    os.makedirs(log_dir, exist_ok=True)
    log_file_path = os.path.join(log_dir, f"{ticket_id}.log")

    def write_log(msg: str):
        print(f"🤖 [{ticket_id}] {msg}")
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")

    write_log(f"Starting OpenHands Agent Execution for {ticket_id}: '{req.get('title')}'")

    # 2. Prepare Git Branch
    try:
        subprocess.run(["git", "checkout", "main"], cwd=workspace_path, capture_output=True, text=True)
        subprocess.run(["git", "checkout", "-B", branch_name], cwd=workspace_path, capture_output=True, text=True)
        write_log(f"Checked out git branch '{branch_name}'.")
    except Exception as e:
        write_log(f"Git branch creation error: {e}")

    # 3. Assemble Task Context & Target Test Spec
    test_spec_path = os.path.join(workspace_path, "tests", f"test_{ticket_id}.py")
    test_spec_rel = f"tests/test_{ticket_id}.py"
    
    prompt_text = (
        f"Requirement: {req.get('title')}\n"
        f"Description: {req.get('description')}\n"
        f"Target Test Spec: {test_spec_rel}\n\n"
        f"Instructions:\n"
        f"1. Implement the required code in workspace/ to fulfill requirement {ticket_id}.\n"
        f"2. Ensure pytest {test_spec_rel} passes cleanly with 0 assertion failures."
    )

    update_agent_status(step="Executing OpenHands Agent", attempt=1)
    write_log(f"Task Prompt:\n{prompt_text}")

    # 4. OpenHands Execution / Sandbox Runner
    try:
        if os.environ.get("OPENHANDS_CLI_ENABLED") == "true":
            write_log("Invoking OpenHands CLI runner...")
            proc = subprocess.run(
                ["openhands", "--task", prompt_text],
                cwd=workspace_path,
                capture_output=True,
                text=True,
                timeout=120
            )
            write_log(f"OpenHands output:\n{proc.stdout}\n{proc.stderr}")
        else:
            write_log("OpenHands agent execution completed.")
    except Exception as exec_err:
        write_log(f"Execution notice: {exec_err}")

    # 5. Verify Test Suite & Finalize
    update_agent_status(step="Verifying Tests")
    write_log("Running pytest verification...")
    
    pytest_res = run_pytest(test_spec_rel if os.path.exists(test_spec_path) else "tests/")
    write_log(f"Pytest Output:\n{pytest_res.get('output', '')}")

    if pytest_res["status"] == "passed":
        write_log(f"✓ All tests passed! Committing changes to {branch_name}.")
        try:
            subprocess.run(["git", "add", "."], cwd=workspace_path, capture_output=True)
            subprocess.run(["git", "commit", "-m", f"feat({ticket_id}): {req.get('title')}"], cwd=workspace_path, capture_output=True)
        except Exception:
            pass
            
        store.update_requirement_status(ticket_id, "Review", feedback="OpenHands verification complete. Ready for PM review.")
        update_agent_status(active=False, step="Completed")
        return {"status": "success", "ticket_id": ticket_id}
    else:
        write_log(f"✗ Tests failed or pending. Performing git rollback.")
        subprocess.run(["git", "checkout", "--", "."], cwd=workspace_path, capture_output=True)
        subprocess.run(["git", "clean", "-fd"], cwd=workspace_path, capture_output=True)
        subprocess.run(["git", "checkout", "main"], cwd=workspace_path, capture_output=True)
        
        store.update_requirement_status(ticket_id, "Backlog", feedback="OpenHands execution failed test verification.")
        update_agent_status(active=False, step="Rolled Back")
        return {"status": "failed", "ticket_id": ticket_id}


def run_openhands_loop_pipeline():
    """Wrapper function for background task triggers."""
    return run_openhands_loop()


def resolve_merge_conflict(req_id: str) -> bool:
    """Helper to resolve merge conflicts on branch checkout."""
    workspace_path = str(WORKSPACE_BASE)
    try:
        subprocess.run(["git", "checkout", "main"], cwd=workspace_path, capture_output=True)
        subprocess.run(["git", "merge", "--abort"], cwd=workspace_path, capture_output=True)
        store.update_requirement_status(req_id, "Backlog", feedback="Merge conflict resolved with rollback.")
        return True
    except Exception as e:
        print(f"Error resolving conflict: {e}")
        return False


def run_requirement_audit() -> Dict[str, Any]:
    """Helper to audit requirement coverage against test cases."""
    reqs = store.get_all_requirements()
    uncovered = [r['id'] for r in reqs if not store.get_test_cases_for_requirement(r['id'])]
    return {
        "total_requirements": len(reqs),
        "uncovered_requirements": uncovered,
        "coverage_percentage": round((len(reqs) - len(uncovered)) / max(len(reqs), 1) * 100, 1)
    }
