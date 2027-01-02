"""ToS-compliant headless `agy` CLI subagent transport (`_agy_cli_chat`).

Invokes the unmodified `agy` CLI binary via `asyncio.create_subprocess_exec`
(`shell=False`) inside an ephemeral `tempfile.TemporaryDirectory` cwd per call,
supporting strict `--json-schema` envelopes, staged ephemeral PNG inspection,
timeout kill/reap, and `AgyCliUnavailableError` classification for transparent
local Ollama fallback. Delegates authentication exclusively to `agy login`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import uuid
import weakref
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec

if TYPE_CHECKING:
    from src.adapters.agent_runtime.transport import ChatMessage, ChatResponse, ToolDeclaration

_logger = logging.getLogger(__name__)
# Fallback standard Colab installation path when `agy` is absent from PATH.
_DEFAULT_AGY_BIN_PATH = "/usr/local/bin/agy"
# Switch to stream-json stdin on Windows well below CreateProcessW's 32,767-char argv limit.
_WIN_ARGV_PROMPT_MAX_CHARS = 24_000
# Match fenced JSON code blocks when `--json-schema` is omitted.
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\r?\n(.*?)\r?\n```", re.DOTALL | re.IGNORECASE)
# Scrub accidental token-like substrings before surfacing CLI stderr diagnostics.
# Per-event-loop lock serializing live `agy` subprocesses against CLI print timeouts.
_AGY_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


# Return the active event loop's lock guarding concurrent OS `agy` invocations.
def _get_agy_loop_lock() -> asyncio.Lock:
    """Return one `asyncio.Lock` per running event loop for live `agy` calls."""
    loop = asyncio.get_running_loop()
    lock = _AGY_LOOP_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _AGY_LOOP_LOCKS[loop] = lock
    return lock


_STDERR_TOKEN_RE = re.compile(
    r"(?:Bearer\s+\S+|(?:AIza|ghp_|sk-|ya29\.)[A-Za-z0-9._-]+|(?:api[_-]?key|key)=[^\s&\"']+)",
    re.IGNORECASE,
)
# Strict JSON Schema envelope bridging ADK multi-turn tool loops over `agy -p`.
_TOOL_ENVELOPE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["tool_calls", "final"]},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
                "required": ["name", "arguments"],
                "additionalProperties": False,
            },
        },
        "text": {"type": "string"},
    },
    "required": ["kind"],
    "additionalProperties": False,
}


# Recoverable headless `agy` CLI outage triggering transparent local Ollama fallback.
class AgyCliUnavailableError(StudioError):
    """Raised when `agy` CLI is missing, unauthenticated, timed out, or quota-limited."""


# Locate the unmodified `agy` executable without touching credential files.
def resolve_agy_bin(explicit_bin: str | None = None) -> str:
    """Resolve the unmodified `agy` CLI path or raise `AgyCliUnavailableError`."""
    if explicit_bin is not None:
        cleaned = explicit_bin.strip()
        exp_path = Path(cleaned) if cleaned else None
        if cleaned and (
            (exp_path is not None and exp_path.is_file() and os.access(exp_path, os.X_OK))
            or shutil.which(cleaned)
        ):
            return cleaned
        raise AgyCliUnavailableError(
            f"Configured agy binary not found or not executable: {explicit_bin!r}."
        )
    # Honor explicit AGY_BIN override fail-closed when set in environment.
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        env_path = Path(env_bin)
        if (env_path.is_file() and os.access(env_path, os.X_OK)) or shutil.which(env_bin):
            return env_bin
        raise AgyCliUnavailableError(
            f"AGY_BIN points to a missing or non-executable binary: {env_bin!r}."
        )
    # Prefer PATH discovery before probing the standard Colab `/usr/local/bin/agy` path.
    found = shutil.which("agy")
    if found:
        return found
    if Path(_DEFAULT_AGY_BIN_PATH).is_file() and os.access(_DEFAULT_AGY_BIN_PATH, os.X_OK):
        return _DEFAULT_AGY_BIN_PATH
    raise AgyCliUnavailableError("Unmodified `agy` CLI binary was not found on PATH.")


# Reap a timed-out or cancelled child process group safely across POSIX/non-POSIX hosts.
async def _reap_process(proc: Any) -> None:
    """Terminate child process (and POSIX process group when distinct) and reap cleanly."""
    reaped_pg = False
    pid = getattr(proc, "pid", None)
    if (
        sys.platform != "win32"
        and os.name == "posix"
        and hasattr(os, "killpg")
        and hasattr(os, "getpgid")
        and isinstance(pid, int)
        and pid > 0
    ):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            pgid = os.getpgid(pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
                reaped_pg = True
    if not reaped_pg:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    with contextlib.suppress(OSError):
        await proc.wait()


# Build verified `shell=False` argv for `-p <prompt>` or `stream-json` stdin delivery.
def build_agy_cli_argv(
    *,
    agy_bin: str,
    endpoint: ModelEndpointSpec,
    prompt_text: str,
    schema_path: Path | None = None,
    allow_fs_read: bool = False,
    use_stream_json: bool = False,
) -> list[str]:
    """Build exact `agy` CLI argv for `-p` or `stream-json` stdin delivery."""
    # Go `time.Duration` requires an explicit unit suffix (`s`) on `--print-timeout`.
    timeout_s = max(1, int(endpoint.timeout_seconds))
    argv = [
        agy_bin,
        "--model",
        endpoint.model_name,
        "--disable-slash-commands",
    ]
    if use_stream_json:
        # Stream NDJSON prompt on stdin to stay below Win32 CreateProcessW argv limits.
        argv.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
    else:
        argv.extend(["--output-format", "json"])
    argv.extend(["--print-timeout", f"{timeout_s}s"])
    if schema_path is not None:
        argv.extend(["--json-schema", str(schema_path)])
    if allow_fs_read:
        # Scope read-only plan mode strictly to the ephemeral staged-image temp cwd.
        argv.extend(["--mode", "plan"])
    if not use_stream_json:
        # Verified agy quirk: `-p` consumes its immediately following argument as prompt.
        argv.extend(["-p", prompt_text])
    return argv


# Serialize multi-turn messages, tool declarations, and staged image filenames cleanly.
def _build_prompt_text(
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDeclaration],
    staged_images: Sequence[str],
    *,
    json_mode: bool,
) -> str:
    """Serialize ordered multi-turn `ChatMessage` history into one prompt block."""
    sections: list[str] = ["[LUCIDIA SUBAGENT REQUEST]"]
    for msg in messages:
        hdr = (
            f"[TOOL_RESULT name={msg.tool_name or 'tool'}]"
            if msg.role == "tool"
            else f"[{msg.role.upper()}]"
        )
        parts = [msg.content] if msg.content else []
        if msg.tool_calls:
            calls_json = json.dumps(
                [{"name": tc.name, "arguments": dict(tc.arguments)} for tc in msg.tool_calls],
                ensure_ascii=False,
            )
            parts.append(f"Prior tool calls: {calls_json}")
        if parts:
            sections.append(f"{hdr}\n" + "\n".join(parts))

    # Direct agy to inspect staged PNGs when present, otherwise forbid native CLI tools.
    if staged_images:
        files_csv = ", ".join(staged_images)
        sections.append(
            f"[STAGED IMAGES]\nInspect the staged image file(s) in the current working "
            f"directory using your file reader tool: {files_csv}. Do not modify or write files."
        )
    else:
        sections.append(
            "[EXECUTION CONSTRAINT]\nDo NOT invoke any CLI, filesystem, or shell tools "
            "of your own; reply directly in one turn."
        )

    # Emit either the ADK tool-call JSON contract or strict raw-JSON output instructions.
    if tools:
        specs = [
            {"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in tools
        ]
        sections.append(
            "[AVAILABLE LUCIDIA TOOLS]\n"
            + json.dumps(specs, ensure_ascii=False)
            + '\nRespond strictly using the JSON schema envelope: emit {"kind": "tool_calls", '
            '"tool_calls": [{"name": "...", "arguments": {...}}]} to call tools above, or '
            '{"kind": "final", "text": "..."} when done.'
        )
    elif json_mode:
        sections.append(
            "[OUTPUT FORMAT]\nReturn ONLY one valid JSON object matching the instructions "
            "with zero surrounding prose or markdown fences."
        )
    return "\n\n".join(sections)


# Unwrap `stream-json` `{"event": "result", "result": {...}}` envelopes when present.
def _unwrap_result_envelope(parsed: dict[str, Any]) -> dict[str, Any]:
    """Return inner `result` dict for `stream-json` result events, else `parsed`."""
    inner = parsed.get("result")
    if parsed.get("event") == "result" and isinstance(inner, dict):
        return dict(inner)
    return parsed


# Decode `agy --output-format json` or `stream-json` stdout into its payload dictionary.
def _parse_agy_stdout_json(stdout_text: str) -> dict[str, Any]:
    """Parse stdout JSON or `stream-json` NDJSON envelope emitted by `agy`."""
    cleaned = stdout_text.strip()
    if not cleaned:
        raise AgyCliUnavailableError("agy CLI returned empty stdout.")
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return _unwrap_result_envelope(parsed)
    except json.JSONDecodeError:
        pass
    # Scan NDJSON lines from bottom up, preferring the final `event=="result"` wrapper.
    fallback: dict[str, Any] | None = None
    for line in reversed(cleaned.splitlines()):
        cand = line.strip()
        if cand.startswith("{") and cand.endswith("}"):
            try:
                parsed = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            if parsed.get("event") == "result" and isinstance(parsed.get("result"), dict):
                return _unwrap_result_envelope(parsed)
            if fallback is None:
                fallback = parsed
    if fallback is not None:
        return _unwrap_result_envelope(fallback)
    raise AgyCliUnavailableError(f"agy CLI emitted non-JSON stdout: {cleaned[:200]!r}")


# Extract a fenced or embedded JSON object when `--json-schema` was omitted.
def _extract_json_text(raw_text: str) -> str:
    """Extract fenced or embedded JSON payload from raw text."""
    stripped = raw_text.strip()
    if not stripped:
        return ""
    match = _JSON_FENCE_RE.search(stripped)
    if match is not None:
        return match.group(1).strip()
    start, end = stripped.find("{"), stripped.rfind("}")
    if start != -1 and end > start:
        cand = stripped[start : end + 1]
        try:
            json.loads(cand)
            return cand
        except json.JSONDecodeError:
            pass
    return stripped


# Parse `kind=tool_calls` / `kind=final` JSON envelope into ADK `ChatResponse`.
def _decode_tool_envelope(
    structured: Any, raw_resp: str, in_tok: int, out_tok: int
) -> ChatResponse:
    """Translate `agy` tool-envelope JSON into `TOOL_USE`, `END_TURN`, or malformed stop."""
    from src.adapters.agent_runtime.transport import ChatResponse, StopReason, ToolCallRequest

    def _bad(reason: str) -> ChatResponse:
        return ChatResponse(
            text="",
            stop_reason=StopReason.MALFORMED_TOOL_CALL,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason=reason,
        )

    env: Any = structured if isinstance(structured, Mapping) and "kind" in structured else None
    if env is None:
        try:
            env = json.loads(_extract_json_text(raw_resp))
        except json.JSONDecodeError:
            return _bad("invalid_tool_envelope_json")
    if not isinstance(env, Mapping):
        return _bad("non_object_tool_envelope")
    kind = str(env.get("kind") or "").strip().lower()
    if kind == "final":
        return ChatResponse(
            text=str(env.get("text") or ""),
            stop_reason=StopReason.END_TURN,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason="final",
        )
    if kind != "tool_calls":
        return _bad(f"unknown_envelope_kind:{kind}")
    # Normalize each requested tool invocation; parse stringified JSON arguments safely.
    calls: list[ToolCallRequest] = []
    for item in env.get("tool_calls") or ():
        if not isinstance(item, Mapping):
            continue
        name, raw_args = str(item.get("name") or "").strip(), item.get("arguments")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError:
                raw_args = None
        if name and isinstance(raw_args, Mapping):
            calls.append(
                ToolCallRequest(
                    call_id=f"agy-{uuid.uuid4().hex[:8]}", name=name, arguments=dict(raw_args)
                )
            )
    if not calls:
        return _bad("empty_tool_calls")
    return ChatResponse(
        text="",
        tool_calls=tuple(calls),
        stop_reason=StopReason.TOOL_USE,
        input_tokens=in_tok,
        output_tokens=out_tok,
        raw_stop_reason="tool_calls",
    )


# Map decoded `agy` JSON payload into normalized `ChatResponse` + `StopReason`.
def _decode_agy_response(
    payload: Mapping[str, Any], *, has_tools: bool, json_mode: bool, has_schema: bool
) -> ChatResponse:
    """Convert `agy` JSON payload to `ChatResponse`, preferring `structured_output`."""
    from src.adapters.agent_runtime.transport import ChatResponse, StopReason

    status = str(payload.get("status") or "").strip().upper()
    if (status and status != "SUCCESS") or (not status and payload.get("error")):
        raise AgyCliUnavailableError(
            f"agy CLI returned error/non-SUCCESS status: {status or payload.get('error')!r}"
        )
    usage = payload.get("usage")

    def _safe_tok(val: Any) -> int:
        try:
            return max(0, int(val or 0))
        except (TypeError, ValueError):
            return 0

    in_tok = _safe_tok(usage.get("input_tokens")) if isinstance(usage, Mapping) else 0
    out_tok = _safe_tok(usage.get("output_tokens")) if isinstance(usage, Mapping) else 0
    structured = payload.get("structured_output")
    raw_resp = str(payload.get("response") or "")
    if has_tools:
        return _decode_tool_envelope(structured, raw_resp, in_tok, out_tok)
    # Prefer verified `structured_output` over `response` whenever non-empty.
    if (
        has_schema
        and isinstance(structured, (dict, list))
        and not (isinstance(structured, dict) and not structured and raw_resp.strip())
    ):
        return ChatResponse(
            text=json.dumps(structured, ensure_ascii=False),
            stop_reason=StopReason.END_TURN,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason="structured_output",
        )
    if json_mode:
        text_out = (
            json.dumps(structured, ensure_ascii=False)
            if isinstance(structured, Mapping) and structured
            else _extract_json_text(raw_resp)
        )
        return ChatResponse(
            text=text_out,
            stop_reason=StopReason.END_TURN,
            input_tokens=in_tok,
            output_tokens=out_tok,
            raw_stop_reason="json_mode",
        )
    return ChatResponse(
        text=raw_resp.strip(),
        stop_reason=StopReason.END_TURN,
        input_tokens=in_tok,
        output_tokens=out_tok,
        raw_stop_reason="response",
    )


# Execute one headless `agy -p` subagent turn inside an isolated ephemeral cwd.
async def call_agy_cli_chat(
    *,
    endpoint: ModelEndpointSpec,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDeclaration] = (),
    json_mode: bool = False,
    json_schema: Mapping[str, Any] | None = None,
    agy_bin: str | None = None,
    subprocess_exec: Callable[..., Any] | None = None,
    max_timeout_retries: int = 1,
    serialize_cli: bool | None = None,
) -> ChatResponse:
    """Invoke unmodified `agy` in headless mode inside an ephemeral scratch directory."""
    exe = resolve_agy_bin(agy_bin)
    exec_fn = subprocess_exec or asyncio.create_subprocess_exec
    # Ephemeral temp cwd isolates staged PNGs/schemas; ignore Windows handle release races.
    with tempfile.TemporaryDirectory(
        prefix="lucidia_agy_",
        ignore_cleanup_errors=sys.platform == "win32",
    ) as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged_images: list[str] = []
        for msg in messages:
            for png_bytes in msg.images:
                fname = f"input_image_{len(staged_images)}.png"
                (tmp_root / fname).write_bytes(png_bytes)
                staged_images.append(fname)
        # Write explicit tool or caller JSON Schema file inside the ephemeral cwd.
        schema_path: Path | None = None
        if tools or json_schema is not None:
            schema_path = tmp_root / "_lucidia_schema.json"
            schema_obj = _TOOL_ENVELOPE_SCHEMA if tools else dict(json_schema or {})
            schema_path.write_text(json.dumps(schema_obj, ensure_ascii=False), encoding="utf-8")
        prompt_text = _build_prompt_text(messages, tools, staged_images, json_mode=json_mode)
        # Deliver oversized Windows prompts over stream-json stdin to avoid Win32 argv limits.
        use_stream_json = sys.platform == "win32" and len(prompt_text) > _WIN_ARGV_PROMPT_MAX_CHARS
        argv = build_agy_cli_argv(
            agy_bin=exe,
            endpoint=endpoint,
            prompt_text=prompt_text,
            schema_path=schema_path,
            allow_fs_read=bool(staged_images),
            use_stream_json=use_stream_json,
        )
        exec_kwargs: dict[str, Any] = {
            "cwd": tmp_dir,
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        stdin_bytes: bytes | None = None
        if use_stream_json:
            exec_kwargs["stdin"] = asyncio.subprocess.PIPE
            user_event = {
                "event": "user",
                "message": {"role": "user", "content": prompt_text},
            }
            stdin_bytes = (json.dumps(user_event, ensure_ascii=False) + "\n").encode("utf-8")
        # Start an isolated POSIX process group for real subprocesses to reap descendants.
        if subprocess_exec is None and os.name == "posix":
            exec_kwargs["start_new_session"] = True
        wall_timeout = float(endpoint.timeout_seconds) + 15.0
        attempts = max(1, 1 + max(0, int(max_timeout_retries)))
        use_lock = (subprocess_exec is None) if serialize_cli is None else bool(serialize_cli)
        stdout_s, stderr_s = "", ""
        # Serialize live OS `agy` calls while allowing CPU/GPU stages to overlap freely.
        cli_cm: Any = _get_agy_loop_lock() if use_lock else contextlib.nullcontext()
        async with cli_cm:
            for attempt_idx in range(attempts):
                try:
                    proc = await exec_fn(*argv, **exec_kwargs)
                except OSError as err:
                    raise AgyCliUnavailableError(f"Failed launching agy CLI: {err}") from err
                try:
                    comm_coro = (
                        proc.communicate(input=stdin_bytes)
                        if stdin_bytes is not None
                        else proc.communicate()
                    )
                    stdout_b, stderr_b = await asyncio.wait_for(comm_coro, timeout=wall_timeout)
                except TimeoutError as err:
                    # Always kill and reap timed-out process groups so Colab never leaks orphans.
                    await _reap_process(proc)
                    raise AgyCliUnavailableError(
                        f"agy CLI timed out after {wall_timeout:.0f}s "
                        f"for model {endpoint.model_name!r}."
                    ) from err
                except BaseException:
                    # Reap child process group cleanly on asyncio task cancellation too.
                    await _reap_process(proc)
                    raise
                stdout_s = stdout_b.decode("utf-8", errors="replace")
                stderr_s = stderr_b.decode("utf-8", errors="replace").strip()
                if proc.returncode == 0:
                    break
                raw_detail = (stderr_s or stdout_s.strip())[:240]
                detail = _STDERR_TOKEN_RE.sub("[REDACTED]", raw_detail)
                # Retry transient agy rc=3 print timeouts once before failing over.
                if proc.returncode == 3 and attempt_idx + 1 < attempts:
                    if subprocess_exec is None:
                        await asyncio.sleep(2.0)
                    continue
                raise AgyCliUnavailableError(
                    f"agy CLI exited rc={proc.returncode} for {endpoint.model_name!r}: {detail}"
                )
        return _decode_agy_response(
            _parse_agy_stdout_json(stdout_s),
            has_tools=bool(tools),
            json_mode=json_mode,
            has_schema=schema_path is not None,
        )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "AgyCliUnavailableError",
    "build_agy_cli_argv",
    "call_agy_cli_chat",
    "resolve_agy_bin",
]
