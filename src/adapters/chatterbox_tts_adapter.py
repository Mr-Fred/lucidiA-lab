"""Subprocess-isolated Chatterbox TTS adapter (`src.adapters.chatterbox_tts_adapter`).

Implements `TtsPort` by running `_chatterbox_tts_worker.py` in a short-lived
`shell=False` child process behind `GpuResourceLock` so OS exit reclaims 100% of
CUDA VRAM, normalizing French tech acronyms, applying pre-stitch FFmpeg `atempo`,
and stitching deterministic beat cadence via `wav_stitcher.py`.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from src.adapters._batch_manifest import read_regular_json_text
from src.adapters._chatterbox_tts_worker import (
    DEFAULT_PAUSE_COLON_MS,
    DEFAULT_PAUSE_COMMA_MS,
    DEFAULT_PAUSE_SENTENCE_MS,
    WorkerBeatSpec,
    WorkerManifest,
    WorkerReceipt,
    validate_regular_voice_ref,
)
from src.adapters.gpu_resource_lock import GpuResourceLock
from src.adapters.manim_renderer_adapter import (
    SAFE_SUBPROCESS_ENV_KEYS,
    DefaultSubprocessRunner,
    SubprocessRunner,
    build_scrubbed_env,
)
from src.adapters.studio_json_transport import redact_secret
from src.adapters.wav_stitcher import (
    DEFAULT_INTER_BEAT_PAUSE_SECONDS,
    DEFAULT_TAIL_SILENCE_SECONDS,
    apply_phonetic_glossary,
    atomic_write_bytes,
    compose_beat_texts,
    resolve_audio_output_path,
    stitch_beat_wavs,
    validate_cadence_seconds,
)
from src.curation.content_normalizer import normalize_unicode_nfc
from src.curation.locale_policy import validate_bcp47_locale
from src.ports.studio_port import TtsSynthesisResult
from src.studio.exceptions import AudioQaError, ModelRoutingError, RenderError
from src.studio.locale_pack import LocalizedScriptPack, PhoneticEntry
from src.studio.model_routing import ModelEndpointSpec

_logger = logging.getLogger(__name__)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_MAX_WORKER_TIMEOUT_SECONDS = 600.0
_MAX_ERROR_CHARS = 2048
_MAX_BEAT_WAV_BYTES = 128 * 1024 * 1024

# Explicit pass-through env allowlist scoped strictly to the Chatterbox worker child.
_CHATTERBOX_PASSTHROUGH_KEYS: frozenset[str] = frozenset(
    {
        "HF_TOKEN",
        "HUGGINGFACE_HUB_TOKEN",
        "HF_HOME",
        "TORCH_HOME",
        "CUDA_VISIBLE_DEVICES",
        "LD_LIBRARY_PATH",
        "HOME",
    }
)
CHATTERBOX_PASSTHROUGH_ENV_KEYS: frozenset[str] = (
    SAFE_SUBPROCESS_ENV_KEYS
    | _CHATTERBOX_PASSTHROUGH_KEYS
    | frozenset({"HF_HUB_DISABLE_PROGRESS_BARS", "TQDM_DISABLE"})
)

_URL_SPAN_RE = re.compile(r"https?://\S+")
# Space-separated French letter forms avoid "M." -> "Monsieur" expansion in Chatterbox French.
_FR_ACRONYM_MAP: dict[str, str] = {
    "ML": "M L",
    "MCP": "M C P\u00e9",
    "HTTPS": "H T T P\u00e9 S",
    "HTTP": "H T T P\u00e9",
    "TCP": "T C P\u00e9",
    "UDP": "U D P\u00e9",
    "NLP": "N L P\u00e9",
    "API": "A P\u00e9 I",
}
_FR_ACRONYM_RE = re.compile(r"\b(?:HTTPS|HTTP|MCP|TCP|UDP|NLP|API|ML)\b")
# Compiled regexes redacting HF tokens, Bearer headers, and URL credentials.
_SECRET_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"hf_[0-9A-Za-z_-]{6,}"), "[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1[REDACTED]"),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"(?i)((?:HF_TOKEN|HUGGINGFACE_HUB_TOKEN|Authorization|api[_-]?key|token|secret)"
            r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}{]{4,})"
        ),
        r"\1[REDACTED]",
    ),
)


# Normalize French-spoken tech acronyms for Chatterbox without touching ADK/LLM/SQL or English.
def normalize_chatterbox_french_acronyms(text: str, *, locale: str = "fr-FR") -> str:
    """Expand French-spoken tech acronyms prone to Chatterbox mispronunciation.

    Strictly gated to `fr*` locales and URL-protected. Normalizes `ML`, `MCP`,
    `HTTP`, `HTTPS`, `TCP`, `UDP`, `NLP`, and `API`, while leaving `ADK`, `LLM`,
    `SQL`, `RAG`, `SDK`, `CLI`, `GPU`, `CPU`, and non-French locales untouched.

    Args:
        text: Spoken beat text.
        locale: Canonical BCP-47 locale tag.

    Returns:
        NFC-normalized spoken text with French acronym expansions applied.
    """
    normalized = normalize_unicode_nfc(text)
    if not normalized.strip() or not locale.strip().lower().startswith("fr"):
        return normalized
    # Protect URL segments verbatim while replacing prose-only uppercase acronyms.
    parts: list[str] = []
    last = 0
    for match in _URL_SPAN_RE.finditer(normalized):
        chunk = normalized[last : match.start()]
        parts.append(_FR_ACRONYM_RE.sub(lambda m: _FR_ACRONYM_MAP[m.group(0)], chunk))
        parts.append(match.group(0))
        last = match.end()
    parts.append(_FR_ACRONYM_RE.sub(lambda m: _FR_ACRONYM_MAP[m.group(0)], normalized[last:]))
    joined = re.sub(r"(?<!\.)\.{4}(?!\.)", "...", "".join(parts))
    return re.sub(r"(?<!\.)\.\.(?!\.)", ".", joined)


# Apply glossary overrides with strict precedence over default French acronym rules.
def _apply_french_acronyms_after_glossary(
    raw_text: str, glossary: Sequence[PhoneticEntry], *, locale: str
) -> str:
    """Apply `phonetic_glossary` first while preserving explicit acronym overrides."""
    if not locale.strip().lower().startswith("fr"):
        return apply_phonetic_glossary(raw_text, glossary)
    # Mask explicit glossary targets touching normalized acronyms so verbatim overrides win.
    acronym_entries = [
        e for e in glossary if any(_FR_ACRONYM_RE.search(s) for s in (e.term, e.display))
    ]
    other_entries = [e for e in glossary if e not in acronym_entries]
    protected_hints: list[str] = []
    masked_entries: list[PhoneticEntry] = []
    for entry in acronym_entries:
        placeholder = f"CBGLOS{len(protected_hints)}X"
        protected_hints.append(entry.tts_hint)
        masked_entries.append(
            PhoneticEntry(term=entry.term, display=entry.display, tts_hint=placeholder)
        )
    spoken = apply_phonetic_glossary(raw_text, [*masked_entries, *other_entries])
    spoken = normalize_chatterbox_french_acronyms(spoken, locale=locale)
    for idx, hint in enumerate(protected_hints):
        spoken = spoken.replace(f"CBGLOS{idx}X", hint)
    return spoken


# Scrub exact HF tokens, hf_* prefixes, Bearer tokens, and URL credentials from logs/errors.
def scrub_chatterbox_error(
    text: str, *, secrets: Sequence[str] = (), max_chars: int = _MAX_ERROR_CHARS
) -> str:
    """Redact credentials from worker error diagnostics and bound message length."""
    cleaned = text
    # Mask exact env secret values first before applying token-pattern regexes.
    for secret in secrets:
        if secret:
            cleaned = redact_secret(cleaned, secret)
    # Scrub residual HF/Bearer/URL secret tokens regardless of env presence.
    for pattern, repl in _SECRET_SCRUB_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = cleaned.strip()
    if max_chars <= 0:
        return ""
    if max_chars > 3 and len(cleaned) > max_chars:
        return "..." + cleaned[-(max_chars - 3) :]
    return cleaned[-max_chars:]


# Eagerly validate LUCIDIA_CHATTERBOX_VOICE_REF before Stage A/B spend tokens or GPU time.
def validate_chatterbox_voice_ref_env(env: Mapping[str, str] | None = None) -> str | None:
    """Validate `LUCIDIA_CHATTERBOX_VOICE_REF` fail-closed when set in environment."""
    source = os.environ if env is None else env
    raw = source.get("LUCIDIA_CHATTERBOX_VOICE_REF")
    if raw is None or raw == "":
        return None
    try:
        return str(validate_regular_voice_ref(raw))
    except ValueError as err:
        raise AudioQaError(f"Invalid Chatterbox VOICE_REF: {err}") from err


# Resolve CLI `--tts-provider` or `LUCIDIA_TTS_PROVIDER` env override fail-closed.
def resolve_tts_provider(
    cli_value: str | None = None, *, env: Mapping[str, str] | None = None
) -> Literal["auto", "chatterbox", "piper"]:
    """Resolve effective TTS provider from CLI flag or `LUCIDIA_TTS_PROVIDER`.

    Args:
        cli_value: Optional CLI `--tts-provider` flag value.
        env: Optional environment mapping (defaults to `os.environ`).

    Returns:
        Canonical provider token (`"auto"`, `"chatterbox"`, or `"piper"`).

    Raises:
        ModelRoutingError: If the configured provider value is unsupported.
    """
    source_env = os.environ if env is None else env
    raw = cli_value if (cli_value is not None and cli_value.strip()) else None
    if raw is None:
        env_raw = source_env.get("LUCIDIA_TTS_PROVIDER")
        raw = env_raw if (env_raw is not None and env_raw.strip()) else "auto"
    # Normalize CLI/env provider token and reject legacy or unknown providers fail-closed.
    token = raw.strip().lower()
    if token == "auto":
        return "auto"
    if token == "chatterbox":
        return "chatterbox"
    if token == "piper":
        return "piper"
    raise ModelRoutingError(
        f"Unsupported TTS provider {raw!r}; expected one of: auto, chatterbox, piper."
    )


# Probe Chatterbox + CUDA runtime availability without importing `torch` in the parent CLI.
def is_chatterbox_runtime_available(
    *,
    spec_finder: Callable[[str], object | None] | None = None,
    gpu_probe: Callable[[], bool] | None = None,
) -> bool:
    """Return True when `chatterbox` package and a CUDA GPU are available.

    Avoids importing `torch` inside the parent CLI process so no CUDA context or
    extra RAM is retained outside the isolated worker subprocess.

    Args:
        spec_finder: Optional injectable module spec finder for tests.
        gpu_probe: Optional injectable CUDA availability probe for tests.

    Returns:
        True iff both `chatterbox` is importable and CUDA GPU hardware responds.
    """
    finder = spec_finder or importlib.util.find_spec
    if finder("chatterbox") is None:
        return False
    if gpu_probe is not None:
        return bool(gpu_probe())
    # Probe CUDA hardware via nvidia-smi so the parent CLI stays free of torch/CUDA.
    nvsmi = shutil.which("nvidia-smi")
    if not nvsmi:
        return False
    try:
        res = subprocess.run(
            [nvsmi, "-L"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


# Parse float config from explicit arg or env var, rejecting bools/NaN/Inf fail-closed.
def _parse_float_setting(
    explicit: float | None,
    env_var: str,
    default: float,
    *,
    lo: float,
    hi: float,
    clamp: bool,
) -> float:
    """Validate finite numeric float settings, optionally clamping out-of-range values."""
    raw: float | str | None = explicit
    if raw is None:
        env_val = os.environ.get(env_var)
        raw = env_val.strip() if env_val is not None and env_val.strip() else default
    # Reject Python bools explicitly because isinstance(True, (int, float)) is True.
    if isinstance(raw, bool):
        raise AudioQaError(f"{env_var} must be a finite float, got bool {raw!r}.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as err:
        raise AudioQaError(f"Invalid float value for {env_var}: {raw!r}") from err
    if not math.isfinite(val):
        raise AudioQaError(f"{env_var} must be finite, got {val!r}.")
    if val < lo or val > hi:
        if clamp:
            clamped = max(lo, min(hi, val))
            _logger.warning(
                "%s=%s outside [%s, %s]; clamping to %s.", env_var, val, lo, hi, clamped
            )
            return clamped
        raise AudioQaError(f"{env_var} must be within [{lo}, {hi}], got {val!r}.")
    return val


# Read a regular non-symlink WAV file safely via O_NOFOLLOW + byte cap.
def _read_regular_wav_bytes(path: Path, *, label: str) -> bytes:
    """Read a regular non-symlink WAV file bounded to `_MAX_BEAT_WAV_BYTES`."""
    if path.is_symlink():
        raise AudioQaError(f"Refusing symlink {label}: {path}")
    try:
        # Open with O_NOFOLLOW | O_NONBLOCK to prevent symlink traversal and FIFO hangs.
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as err:
        raise AudioQaError(f"Missing or unreadable {label} {path}: {err}") from err
    try:
        # Confirm regular file type and enforce 128 MiB cap before reading into memory.
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AudioQaError(f"Rejected non-regular {label}: {path}")
        if st.st_size <= 0 or st.st_size > _MAX_BEAT_WAV_BYTES:
            raise AudioQaError(f"Invalid {label} size ({st.st_size} bytes): {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > _MAX_BEAT_WAV_BYTES:
                raise AudioQaError(f"Oversized {label} (> 128 MiB): {path}")
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


# Format FFmpeg atempo value cleanly (`0.920` -> `"0.92"`, `1.000` -> `"1"`).
def _format_atempo(value: float) -> str:
    """Format `atempo` with up to 3 decimals and trimmed trailing zeros."""
    return f"{value:.3f}".rstrip("0").rstrip(".")


# Subprocess-isolated TtsPort backed by `_chatterbox_tts_worker.py` and FFmpeg atempo.
class ChatterboxTtsAdapter:
    """Local `$0.00` Chatterbox `TtsPort` with OS-level CUDA VRAM release."""

    def __init__(
        self,
        *,
        subprocess_runner: SubprocessRunner | None = None,
        gpu_lock: GpuResourceLock | None = None,
        default_output_dir: Path | str = Path("output/audio"),
        cfg_weight: float | None = None,
        exaggeration: float | None = None,
        atempo: float | None = None,
        voice_ref_path: Path | str | None = None,
        inter_beat_pause_seconds: float = DEFAULT_INTER_BEAT_PAUSE_SECONDS,
        tail_silence_seconds: float = DEFAULT_TAIL_SILENCE_SECONDS,
        timeout_seconds: float = _MAX_WORKER_TIMEOUT_SECONDS,
        device: Literal["auto", "cuda", "cpu"] = "auto",
        pause_sentence_ms: int = DEFAULT_PAUSE_SENTENCE_MS,
        pause_colon_ms: int = DEFAULT_PAUSE_COLON_MS,
        pause_comma_ms: int = DEFAULT_PAUSE_COMMA_MS,
        ffmpeg_bin: str = "ffmpeg",
    ) -> None:
        """Initialize the subprocess-isolated Chatterbox TTS adapter.

        Args:
            subprocess_runner: Optional injectable `SubprocessRunner` for tests.
            gpu_lock: Optional cross-process `GpuResourceLock` guarding VRAM.
            default_output_dir: Default root directory for stitched WAV outputs.
            cfg_weight: Optional CFG weight override (`0.0..1.0`, default `0.40`).
            exaggeration: Optional expressiveness override (`0.0..1.5`, default `0.40`).
            atempo: Optional FFmpeg tempo factor (`0.75..1.25`, default `0.92`).
            voice_ref_path: Optional path to clean 8-12s Metropolitan `fr-FR` WAV.
            inter_beat_pause_seconds: Silence inserted between consecutive beats.
            tail_silence_seconds: Silence appended after the final narration beat.
            timeout_seconds: Worker subprocess timeout cap (`<= 600.0`).
            device: Worker torch device (`"auto"`, `"cuda"`, or `"cpu"`).
            pause_sentence_ms: Clause pause after `.`, `?`, `!` (ms).
            pause_colon_ms: Clause pause after `:` or `;` (ms).
            pause_comma_ms: Clause pause after `,` on `> 10`-word beats (ms).
            ffmpeg_bin: FFmpeg executable name/path for pre-stitch `atempo`.

        Raises:
            AudioQaError: If numeric settings, `atempo`, cadence, or timeout are invalid.
        """
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or not (0.0 < timeout_seconds <= _MAX_WORKER_TIMEOUT_SECONDS)
        ):
            raise AudioQaError(f"timeout_seconds must be in (0, 600], got {timeout_seconds!r}.")
        # Scope extended 600s timeout and HF allowlist strictly to the worker runner.
        self._worker_runner: SubprocessRunner = subprocess_runner or DefaultSubprocessRunner(
            allowed_env_keys=CHATTERBOX_PASSTHROUGH_ENV_KEYS,
            max_timeout_seconds=_MAX_WORKER_TIMEOUT_SECONDS,
        )
        # Keep production FFmpeg strictly on SAFE_SUBPROCESS_ENV_KEYS (zero HF tokens).
        self._ffmpeg_runner: SubprocessRunner = subprocess_runner or DefaultSubprocessRunner()
        self._gpu_lock = gpu_lock
        self._default_output_dir = str(default_output_dir)
        self._cfg_weight = _parse_float_setting(
            cfg_weight, "LUCIDIA_CHATTERBOX_CFG_WEIGHT", 0.40, lo=0.0, hi=1.0, clamp=True
        )
        self._exaggeration = _parse_float_setting(
            exaggeration, "LUCIDIA_CHATTERBOX_EXAGGERATION", 0.40, lo=0.0, hi=1.5, clamp=True
        )
        self._atempo = _parse_float_setting(
            atempo, "LUCIDIA_CHATTERBOX_ATEMPO", 0.92, lo=0.75, hi=1.25, clamp=False
        )
        self._explicit_voice_ref = str(voice_ref_path) if voice_ref_path is not None else None
        self._inter_beat_pause_seconds = validate_cadence_seconds(
            inter_beat_pause_seconds, "inter_beat_pause_seconds"
        )
        self._tail_silence_seconds = validate_cadence_seconds(
            tail_silence_seconds, "tail_silence_seconds"
        )
        self._timeout_seconds = float(timeout_seconds)
        self._device: Literal["auto", "cuda", "cpu"] = device
        for pname, pval in (
            ("pause_sentence_ms", pause_sentence_ms),
            ("pause_colon_ms", pause_colon_ms),
            ("pause_comma_ms", pause_comma_ms),
        ):
            if isinstance(pval, bool) or not isinstance(pval, int) or not (0 <= pval <= 5000):
                raise AudioQaError(f"{pname} must be an integer in [0, 5000], got {pval!r}.")
        self._pause_sentence_ms = pause_sentence_ms
        self._pause_colon_ms = pause_colon_ms
        self._pause_comma_ms = pause_comma_ms
        self._ffmpeg_bin = ffmpeg_bin

    # Resolve optional Metropolitan fr-FR VOICE_REF fail-closed before locking VRAM.
    def _resolve_voice_ref(self) -> str | None:
        """Resolve and fail-closed validate optional `voice_ref_path` before spawn."""
        if self._explicit_voice_ref is not None:
            raw = self._explicit_voice_ref
            if not raw:
                return None
        else:
            env_val = os.environ.get("LUCIDIA_CHATTERBOX_VOICE_REF")
            if env_val is None or env_val == "":
                return None
            raw = env_val
        try:
            return str(validate_regular_voice_ref(raw))
        except ValueError as err:
            raise AudioQaError(f"Invalid Chatterbox VOICE_REF: {err}") from err

    # Construct scrubbed worker env forwarding only explicit HF/Torch/CUDA keys.
    def _build_worker_env(self) -> tuple[dict[str, str], tuple[str, ...]]:
        """Build scrubbed worker env with explicit HF/Torch/CUDA pass-through keys."""
        env = build_scrubbed_env(extra_pythonpath=str(_REPO_ROOT))
        env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        env["TQDM_DISABLE"] = "1"
        secrets: list[str] = []
        # Skip unset or whitespace-only variables so empty tokens never leak to child.
        for key in _CHATTERBOX_PASSTHROUGH_KEYS:
            val = os.environ.get(key)
            if val is not None and val.strip():
                env[key] = val
                if key in {"HF_TOKEN", "HUGGINGFACE_HUB_TOKEN"}:
                    secrets.append(val)
        return env, tuple(secrets)

    async def synthesize_narration(
        self,
        script_pack: LocalizedScriptPack,
        endpoint: ModelEndpointSpec,
        *,
        output_dir: str | None = None,
    ) -> TtsSynthesisResult:
        """Synthesize episode beats in one isolated worker, pace, and stitch WAVs.

        Args:
            script_pack: Validated `LocalizedScriptPack` with beats and glossary.
            endpoint: Resolved Chatterbox `ModelEndpointSpec`.
            output_dir: Optional directory root for final stitched WAV output.

        Returns:
            `TtsSynthesisResult` containing the atomic WAV path and `AlignmentTrack`.

        Raises:
            AudioQaError: If `VOICE_REF`, worker execution, receipt, FFmpeg, or WAVs fail.
        """
        del endpoint
        locale = validate_bcp47_locale(script_pack.locale)
        # Validate VOICE_REF fail-closed before acquiring GPU lock or spawning worker.
        voice_ref = self._resolve_voice_ref()
        alignment_beats = compose_beat_texts(script_pack)
        raw_map = {
            bid: raw.strip() for bid, raw in script_pack.narration_beats.items() if raw.strip()
        }
        is_fr = locale.strip().lower().startswith("fr")
        prepared_beats = [
            (
                beat_id,
                align_text,
                _apply_french_acronyms_after_glossary(
                    raw_map[beat_id], script_pack.phonetic_glossary, locale=locale
                )
                if is_fr
                else align_text,
            )
            for beat_id, align_text in alignment_beats
        ]

        worker_env, secrets = self._build_worker_env()
        with tempfile.TemporaryDirectory(prefix="lucidia_chatterbox_") as tmp_str:
            tmp_dir = Path(tmp_str).resolve()
            receipt_path = tmp_dir / "receipt.json"
            manifest_path = tmp_dir / "manifest.json"
            beat_specs: list[WorkerBeatSpec] = []
            beat_wav_paths: list[tuple[str, str, Path]] = []
            for idx, (beat_id, align_text, worker_text) in enumerate(prepared_beats):
                raw_wav = tmp_dir / f"beat_{idx:03d}_{beat_id}.wav"
                beat_specs.append(
                    WorkerBeatSpec(beat_id=beat_id, text=worker_text, output_wav=str(raw_wav))
                )
                beat_wav_paths.append((beat_id, align_text, raw_wav))

            manifest = WorkerManifest(
                allowed_output_dir=str(tmp_dir),
                receipt_path=str(receipt_path),
                locale=locale,
                beats=beat_specs,
                device=self._device,
                cfg_weight=self._cfg_weight,
                exaggeration=self._exaggeration,
                voice_ref_path=voice_ref,
                pause_sentence_ms=self._pause_sentence_ms,
                pause_colon_ms=self._pause_colon_ms,
                pause_comma_ms=self._pause_comma_ms,
            )
            # Persist manifest strictly inside private 0700 tempdir with 0600 mode.
            fd = os.open(
                str(manifest_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
            )
            try:
                os.write(fd, (manifest.model_dump_json() + "\n").encode("utf-8"))
            finally:
                os.close(fd)

            argv = [
                sys.executable,
                "-m",
                "src.adapters._chatterbox_tts_worker",
                "--manifest",
                str(manifest_path),
            ]
            # Hold GPU lock only around the isolated worker so VRAM hits 0 MiB on exit.
            async with AsyncExitStack() as stack:
                if self._gpu_lock is not None:
                    await stack.enter_async_context(self._gpu_lock.acquire_async("chatterbox_tts"))
                try:
                    res = await self._worker_runner.run(
                        argv,
                        cwd=_REPO_ROOT,
                        env=worker_env,
                        timeout_seconds=self._timeout_seconds,
                    )
                except RenderError as err:
                    safe = scrub_chatterbox_error(str(err), secrets=secrets)
                    raise AudioQaError(f"Chatterbox worker execution failed: {safe}") from err

            # Redact both stderr and stdout on non-zero exit before surfacing AudioQaError.
            if res.returncode != 0:
                diag = scrub_chatterbox_error(f"{res.stderr}\n{res.stdout}", secrets=secrets)
                raise AudioQaError(f"Chatterbox worker exited with code {res.returncode}: {diag}")

            # Verify atomic receipt.json (immune to PyTorch/CUDA stdout warnings).
            try:
                receipt = WorkerReceipt.model_validate_json(
                    read_regular_json_text(receipt_path, label="Chatterbox receipt")
                )
            except (ValueError, ValidationError) as err:
                raise AudioQaError(f"Invalid Chatterbox worker receipt: {err}") from err
            if not receipt.ok or receipt.beats_written != len(beat_wav_paths):
                raise AudioQaError(
                    f"Chatterbox worker receipt mismatch (ok={receipt.ok}, "
                    f"written={receipt.beats_written}, expected={len(beat_wav_paths)})."
                )

            # Apply pitch-preserving FFmpeg atempo pre-stitch using scrubbed env (no HF tokens).
            apply_tempo = abs(self._atempo - 1.0) > 1e-3
            ffmpeg_env = build_scrubbed_env()
            tempo_arg = f"atempo={_format_atempo(self._atempo)}"
            beat_chunks: list[tuple[str, str, bytes]] = []
            for idx, (beat_id, align_text, raw_wav) in enumerate(beat_wav_paths):
                final_beat_wav = raw_wav
                # Apply pitch-preserving FFmpeg atempo per beat so AlignmentTrack stays exact.
                if apply_tempo:
                    paced_wav = tmp_dir / f"paced_{idx:03d}_{beat_id}.wav"
                    ff_argv = [
                        self._ffmpeg_bin,
                        "-nostdin",
                        "-y",
                        "-i",
                        str(raw_wav),
                        "-af",
                        tempo_arg,
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(paced_wav),
                    ]
                    try:
                        ff_res = await self._ffmpeg_runner.run(
                            ff_argv,
                            cwd=tmp_dir,
                            env=ffmpeg_env,
                            timeout_seconds=min(60.0, self._timeout_seconds),
                        )
                    except RenderError as err:
                        safe_err = scrub_chatterbox_error(str(err), secrets=secrets)
                        raise AudioQaError(
                            f"FFmpeg atempo failed for {beat_id!r}: {safe_err}"
                        ) from err
                    if ff_res.returncode != 0:
                        safe_ff = scrub_chatterbox_error(ff_res.stderr, secrets=secrets)
                        raise AudioQaError(
                            f"FFmpeg atempo failed for {beat_id!r} "
                            f"(rc={ff_res.returncode}): {safe_ff}"
                        )
                    final_beat_wav = paced_wav
                wav_bytes = _read_regular_wav_bytes(final_beat_wav, label=f"beat {beat_id} WAV")
                beat_chunks.append((beat_id, align_text, wav_bytes))

        # Stitch per-beat WAVs with exact alignment against paced audio and write atomically.
        stitched_wav, alignment = stitch_beat_wavs(
            beat_chunks,
            locale=locale,
            inter_beat_pause_seconds=self._inter_beat_pause_seconds,
            tail_silence_seconds=self._tail_silence_seconds,
        )
        base_dir, wav_path = resolve_audio_output_path(
            script_pack, output_dir, self._default_output_dir
        )
        written = atomic_write_bytes(wav_path, base_dir, stitched_wav)
        return TtsSynthesisResult(str(written), alignment)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "CHATTERBOX_PASSTHROUGH_ENV_KEYS",
    "ChatterboxTtsAdapter",
    "is_chatterbox_runtime_available",
    "normalize_chatterbox_french_acronyms",
    "resolve_tts_provider",
    "scrub_chatterbox_error",
    "validate_chatterbox_voice_ref_env",
]
