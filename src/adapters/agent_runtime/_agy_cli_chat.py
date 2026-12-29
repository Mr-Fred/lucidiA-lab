"""ToS-compliant headless `agy` CLI subagent transport (`_agy_cli_chat`).

Invokes the unmodified `agy` CLI binary via `asyncio.create_subprocess_exec`
(`shell=False`) inside an ephemeral `tempfile.TemporaryDirectory` cwd per call,
supporting strict `--json-schema` envelopes, staged ephemeral PNG inspection,
timeout kill/reap, and `AgyCliUnavailableError` classification for transparent
local Ollama fallback. Delegates authentication exclusively to `agy login`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.studio.exceptions import StudioError
from src.studio.model_routing import ModelEndpointSpec, ModelRoutingProfile, NodeRole

if TYPE_CHECKING:
    from src.adapters.agent_runtime.transport import ChatMessage, ChatResponse, ToolDeclaration

_logger = logging.getLogger(__name__)
# Fallback standard Colab installation path when `agy` is absent from PATH.
_DEFAULT_AGY_BIN_PATH = "/usr/local/bin/agy"
# Match fenced JSON code blocks when `--json-schema` is omitted.
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\r?\n(.*?)\r?\n```", re.DOTALL | re.IGNORECASE)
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
        if cleaned and (Path(cleaned).is_file() or shutil.which(cleaned)):
            return cleaned
        raise AgyCliUnavailableError(f"Configured agy binary not found: {explicit_bin!r}.")
    # Prefer PATH discovery before probing the standard Colab `/usr/local/bin/agy` path.
    found = shutil.which("agy")
    if found:
        return found
    if Path(_DEFAULT_AGY_BIN_PATH).is_file() and os.access(_DEFAULT_AGY_BIN_PATH, os.X_OK):
        return _DEFAULT_AGY_BIN_PATH
    raise AgyCliUnavailableError("Unmodified `agy` CLI binary was not found on PATH.")


# Build verified `shell=False` argv ensuring all options precede `-p <prompt>`.
def build_agy_cli_argv(
    *,
    agy_bin: str,
    endpoint: ModelEndpointSpec,
    prompt_text: str,
    schema_path: Path | None = None,
    allow_fs_read: bool = False,
) -> list[str]:
    """Build exact `agy` CLI argv with verified flag ordering (`-p` strictly last)."""
    # Go `time.Duration` requires an explicit unit suffix (`s`) on `--print-timeout`.
    timeout_s = max(1, int(endpoint.timeout_seconds))
    argv = [
        agy_bin,
        "--model",
        endpoint.model_name,
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        f"{timeout_s}s",
    ]
    if schema_path is not None:
        argv.extend(["--json-schema", str(schema_path)])
    if allow_fs_read:
        # Scope read-only plan mode strictly to the ephemeral staged-image temp cwd.
        argv.extend(["--mode", "plan"])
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


# Decode `agy --output-format json` stdout into its top-level payload dictionary.
def _parse_agy_stdout_json(stdout_text: str) -> dict[str, Any]:
    """Parse stdout JSON envelope emitted by `agy --output-format json`."""
    cleaned = stdout_text.strip()
    if not cleaned:
        raise AgyCliUnavailableError("agy CLI returned empty stdout.")
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Tolerate leading diagnostic lines by scanning JSON objects from the last line up.
    for line in reversed(cleaned.splitlines()):
        cand = line.strip()
        if cand.startswith("{") and cand.endswith("}"):
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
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
    if status and status != "SUCCESS":
        raise AgyCliUnavailableError(f"agy CLI returned non-SUCCESS status: {status!r}")
    usage = payload.get("usage")
    in_tok = int(usage.get("input_tokens") or 0) if isinstance(usage, Mapping) else 0
    out_tok = int(usage.get("output_tokens") or 0) if isinstance(usage, Mapping) else 0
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
) -> ChatResponse:
    """Invoke unmodified `agy` in headless mode inside an ephemeral scratch directory."""
    exe = resolve_agy_bin(agy_bin)
    exec_fn = subprocess_exec or asyncio.create_subprocess_exec
    # Ephemeral temp cwd isolates staged PNGs/schemas and cleans up deterministically.
    with tempfile.TemporaryDirectory(prefix="lucidia_agy_") as tmp_dir:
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
        argv = build_agy_cli_argv(
            agy_bin=exe,
            endpoint=endpoint,
            prompt_text=prompt_text,
            schema_path=schema_path,
            allow_fs_read=bool(staged_images),
        )
        try:
            proc = await exec_fn(
                *argv,
                cwd=tmp_dir,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            raise AgyCliUnavailableError(f"Failed launching agy CLI: {err}") from err
        wall_timeout = float(endpoint.timeout_seconds) + 15.0
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=wall_timeout)
        except TimeoutError as err:
            # Always kill and reap timed-out subprocesses so Colab never leaks orphans.
            proc.kill()
            await proc.wait()
            raise AgyCliUnavailableError(
                f"agy CLI timed out after {wall_timeout:.0f}s for model {endpoint.model_name!r}."
            ) from err
        stdout_s = stdout_b.decode("utf-8", errors="replace")
        stderr_s = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = (stderr_s or stdout_s.strip())[:240]
            raise AgyCliUnavailableError(
                f"agy CLI exited rc={proc.returncode} for {endpoint.model_name!r}: {detail}"
            )
        return _decode_agy_response(
            _parse_agy_stdout_json(stdout_s),
            has_tools=bool(tools),
            json_mode=json_mode,
            has_schema=schema_path is not None,
        )


# Log one clean startup banner for active `agy_cli` bindings without secrets or emails.
def check_agy_cli_preflight(
    profile: ModelRoutingProfile,
    *,
    agy_bin: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any] | None:
    """Verify `agy --version` once at CLI startup for profiles using `agy_cli` routes."""
    bindings = {
        role.value: ep.model_name
        for role in NodeRole
        if (ep := profile.routes.get(role)) is not None and ep.provider == "agy_cli"
    }
    if not bindings:
        return None
    # Probe `agy --version` with `shell=False` and bounded 5s timeout (never prints PII).
    try:
        exe = resolve_agy_bin(agy_bin)
        res = (run_cmd or subprocess.run)(
            [exe, "--version"], capture_output=True, text=True, timeout=5.0, check=False
        )
        raw_out = (res.stdout or res.stderr or "").strip()
        ver = raw_out.splitlines()[0] if (res.returncode == 0 and raw_out) else ""
    except (AgyCliUnavailableError, OSError, subprocess.SubprocessError) as err:
        _logger.warning("agy_cli preflight unavailable (%s); local Ollama fallbacks active.", err)
        return {"available": False, "version": "", "bindings": bindings}
    if not ver:
        _logger.warning(
            "agy_cli --version returned rc=%d; local Ollama fallbacks active.", res.returncode
        )
        return {"available": False, "version": "", "bindings": bindings}
    summary = ", ".join(f"{k}={v}" for k, v in bindings.items())
    _logger.info("agy_cli v%s ready for profile %s (%s)", ver, profile.profile_id, summary)
    return {"available": True, "version": ver, "bindings": bindings}


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "AgyCliUnavailableError",
    "build_agy_cli_argv",
    "call_agy_cli_chat",
    "check_agy_cli_preflight",
    "resolve_agy_bin",
]
