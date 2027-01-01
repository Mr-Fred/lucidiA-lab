"""Isolated Chatterbox TTS child worker (`src.adapters._chatterbox_tts_worker`).

Executed via `sys.executable -m src.adapters._chatterbox_tts_worker --manifest <path>`
(`shell=False`) so a single model load synthesizes all episode beats with
clause-level punctuation pauses and OS process exit reclaims 100% of CUDA VRAM.
"""

from __future__ import annotations

import argparse
import array
import importlib
import inspect
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, field_validator

from src.adapters._batch_manifest import read_regular_json_text
from src.adapters._os_compat import open_regular_fd
from src.adapters.ffmpeg_media_finalizer import atomic_write_text
from src.adapters.wav_stitcher import atomic_write_bytes, pcm16_to_wav_bytes

DEFAULT_FRENCH_CHECKPOINT_REPO = "Thomcles/Chatterbox-TTS-French"
DEFAULT_FRENCH_CHECKPOINT_FILE = "t3_cfg.safetensors"
DEFAULT_PAUSE_SENTENCE_MS = 320
DEFAULT_PAUSE_COLON_MS = 220
DEFAULT_PAUSE_COMMA_MS = 140
MAX_VOICE_REF_BYTES = 25 * 1024 * 1024
_DEFAULT_SAMPLE_RATE = 24000
_TRAILING_SILENCE_THRESHOLD = 1e-3
_TRAILING_RELEASE_MS = 40

_STRICT_CONFIG = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SAFETENSORS_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+\.safetensors$")

# Linear-time non-splitting span matchers (URLs, spaced acronyms, abbreviations, numbers).
_PROTECT_SPAN_RE = re.compile(
    r"https?://\S+(?<![.!?,;:])"
    r"|(?<!\w)(?:P\u00e9|[A-Z])\.(?: (?:P\u00e9|[A-Z0-9])"
    r"(?:\.(?! (?!P\u00e9(?![A-Za-z\u00c0-\u024f]))[A-Z\u00c0-\u00de][a-z\u00e0-\u00ff]))?"
    r"(?![A-Za-z0-9\u00c0-\u024f])){1,8}"
    r"|(?<!\w)(?:e\.g\.|i\.e\.|etc\.|Dr\.|Mr\.|Mrs\.|Ms\.|Mme\.|Mlle\.|St\.)(?!\w)"
    r"|(?<!\w)M\.(?= [A-Z])"
    r"|\d{1,12}[.,:]\d{1,12}(?:[.,:]\d{1,12})?"
)
_CLAUSE_SPLIT_WITH_COMMAS_RE = re.compile(
    r"([ \t\u00a0\u202f]*(?:\.{3}|\u2026|[.!?]+|[:;,])[\u00bb\"'\)\]]*)(?:\s+|$)"
)
_CLAUSE_SPLIT_NO_COMMAS_RE = re.compile(
    r"([ \t\u00a0\u202f]*(?:\.{3}|\u2026|[.!?]+|[:;])[\u00bb\"'\)\]]*)(?:\s+|$)"
)
_CLOSING_WRAPPER_CHARS = " \t\u00a0\u202f\u00bb\"')]"

# Injectable model loader seam for `< 2s` hermetic worker unit tests.
type ModelLoaderFn = Callable[[WorkerManifest], tuple[Any, int, str | None]]


# Strict per-beat synthesis specification inside the worker JSON manifest.
class WorkerBeatSpec(BaseModel):
    """Validated per-beat narration item passed to the isolated TTS worker."""

    model_config = _STRICT_CONFIG

    beat_id: str = Field(min_length=1, max_length=96)
    text: str = Field(min_length=1, max_length=16384)
    output_wav: str = Field(min_length=1, max_length=4096)

    @field_validator("beat_id")
    @classmethod
    def _validate_beat_id(cls, value: str) -> str:
        """Enforce traversal-safe slug syntax on `beat_id`."""
        cleaned = value.strip()
        if _SAFE_SLUG_RE.fullmatch(cleaned) is None or ".." in cleaned:
            raise ValueError(f"Unsafe beat_id in Chatterbox manifest: {value!r}")
        return cleaned


# Strict worker manifest read from the private temporary working directory.
class WorkerManifest(BaseModel):
    """Strict Pydantic v2 manifest governing one isolated Chatterbox worker run."""

    model_config = _STRICT_CONFIG

    allowed_output_dir: str = Field(min_length=1, max_length=4096)
    receipt_path: str = Field(min_length=1, max_length=4096)
    locale: str = Field(min_length=2, max_length=32)
    beats: list[WorkerBeatSpec] = Field(min_length=1, max_length=200)
    device: Literal["auto", "cuda", "cpu"] = "auto"
    cfg_weight: StrictFloat = Field(default=0.40, ge=0.0, le=1.0)
    exaggeration: StrictFloat = Field(default=0.40, ge=0.0, le=1.5)
    voice_ref_path: str | None = None
    french_checkpoint_repo: str = DEFAULT_FRENCH_CHECKPOINT_REPO
    french_checkpoint_file: str = DEFAULT_FRENCH_CHECKPOINT_FILE
    pause_sentence_ms: StrictInt = Field(default=DEFAULT_PAUSE_SENTENCE_MS, ge=0, le=5000)
    pause_colon_ms: StrictInt = Field(default=DEFAULT_PAUSE_COLON_MS, ge=0, le=5000)
    pause_comma_ms: StrictInt = Field(default=DEFAULT_PAUSE_COMMA_MS, ge=0, le=5000)

    @field_validator("french_checkpoint_repo")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        """Reject traversal segments or malformed Hugging Face repo IDs."""
        cleaned = value.strip()
        if ".." in cleaned or _HF_REPO_RE.fullmatch(cleaned) is None:
            raise ValueError(f"Invalid french_checkpoint_repo: {value!r}")
        return cleaned

    @field_validator("french_checkpoint_file")
    @classmethod
    def _validate_file(cls, value: str) -> str:
        """Allow strictly flat `.safetensors` filenames without path separators."""
        cleaned = value.strip()
        if ".." in cleaned or "/" in cleaned or _SAFETENSORS_FILE_RE.fullmatch(cleaned) is None:
            raise ValueError(f"Invalid french_checkpoint_file: {value!r}")
        return cleaned


# Strict atomic receipt verified by the parent adapter independently of stdout noise.
class WorkerReceipt(BaseModel):
    """Immutable completion receipt written atomically by the TTS worker."""

    model_config = _STRICT_CONFIG

    ok: bool
    sample_rate: StrictInt = Field(gt=0)
    beats_written: StrictInt = Field(ge=1)


# Count alphanumeric spoken word tokens, ignoring standalone French punctuation marks.
def _count_real_words(text: str) -> int:
    """Return count of whitespace tokens containing at least one alphanumeric char."""
    return sum(1 for tok in text.split() if any(ch.isalnum() for ch in tok))


# Split one beat into balanced clauses with deterministic trailing punctuation pauses.
def split_text_for_pauses(
    text: str,
    *,
    pause_sentence_ms: int = DEFAULT_PAUSE_SENTENCE_MS,
    pause_colon_ms: int = DEFAULT_PAUSE_COLON_MS,
    pause_comma_ms: int = DEFAULT_PAUSE_COMMA_MS,
) -> list[tuple[str, int]]:
    """Split narration text into clauses paired with deterministic silence durations.

    Protects URLs, numeric decimals/French comma decimals/timestamps, and
    spaced-period phonetic acronyms (`M. L.`, `M. C. P\u00e9`, `A. P\u00e9. I.`)
    from mid-token splitting. Splits on `.`, `?`, `!`, `\u2026`, `:`, `;`, plus
    `,` when the beat exceeds 10 real words, merges `< 3`-word fragments so
    Chatterbox never receives 1-2 word prompts, and sets final-clause pause to 0.

    Args:
        text: Beat narration prose to split into clauses.
        pause_sentence_ms: Silence after `.`, `?`, `!`, or ellipses (ms).
        pause_colon_ms: Silence after `:` or `;` (ms).
        pause_comma_ms: Silence after `,` on beats with `> 10` real words (ms).

    Returns:
        Ordered list of `(clause_text, trailing_pause_ms)` tuples.
    """
    collapsed = " ".join(text.split())
    if not collapsed:
        return []

    # Mask URLs, numbers, and phonetic acronyms with word-like placeholder tokens.
    protected_tokens: list[str] = []

    def _mask(match: re.Match[str]) -> str:
        token = f"CBPROT{len(protected_tokens)}X"
        protected_tokens.append(match.group(0))
        return token

    masked = _PROTECT_SPAN_RE.sub(_mask, collapsed)
    splitter = (
        _CLAUSE_SPLIT_WITH_COMMAS_RE
        if _count_real_words(masked) > 10
        else _CLAUSE_SPLIT_NO_COMMAS_RE
    )

    # Extract raw `(clause, pause_ms)` pairs keeping punctuation & closing quotes attached.
    raw_clauses: list[tuple[str, int]] = []
    cursor = 0
    for match in splitter.finditer(masked):
        clause = masked[cursor : match.end(1)].strip()
        cursor = match.end()
        if not clause:
            continue
        punct = match.group(1).strip(_CLOSING_WRAPPER_CHARS)
        pause_ms = (
            int(pause_colon_ms)
            if punct.startswith((":", ";"))
            else int(pause_comma_ms)
            if punct.startswith(",")
            else int(pause_sentence_ms)
        )
        raw_clauses.append((clause, pause_ms))
    tail = masked[cursor:].strip()
    if tail:
        raw_clauses.append((tail, 0))
    if not raw_clauses:
        return [(collapsed, 0)]

    # End-of-beat pause is handled by wav_stitcher; final clause gets 0 ms.
    raw_clauses[-1] = (raw_clauses[-1][0], 0)

    # Merge tiny (< 3-word) fragments in O(N) time, preserving right-hand pause.
    merged: list[tuple[str, int]] = []
    pending_parts: list[str] = []
    pending_words = 0
    for clause, pause_ms in raw_clauses:
        pending_parts.append(clause)
        pending_words += _count_real_words(clause)
        if pending_words >= 3:
            merged.append((" ".join(pending_parts), pause_ms))
            pending_parts.clear()
            pending_words = 0
    if pending_parts:
        tail_merged = " ".join(pending_parts)
        if merged:
            prev_text, _ = merged[-1]
            merged[-1] = (f"{prev_text} {tail_merged}".strip(), 0)
        else:
            merged.append((tail_merged, 0))
    merged[-1] = (merged[-1][0], 0)

    # Restore all masked spans verbatim while preserving clause pause assignments.
    restored: list[tuple[str, int]] = []
    for clause, pause_ms in merged:
        out = clause
        for idx, original in enumerate(protected_tokens):
            out = out.replace(f"CBPROT{idx}X", original)
        restored.append((out, pause_ms))
    return restored


# Normalize tensor/array/iterable audio output into flat mono float samples.
def _to_mono_floats(raw_audio: Any) -> list[float]:
    """Extract flat mono float samples in `[-1.0, 1.0]` from tensor or sequence."""
    data = raw_audio
    for attr in ("detach", "cpu", "squeeze", "tolist"):
        if hasattr(data, attr):
            data = getattr(data, attr)()
    if isinstance(data, (int, float)):
        return [float(data)]
    if not isinstance(data, Iterable):
        return []
    items = list(data)
    if items and isinstance(items[0], (list, tuple)):
        items = list(items[0])
    return [float(x) for x in items]


# Trim trailing low-amplitude edge noise while retaining a consonant-safe release pad.
def trim_trailing_silence(
    samples: Sequence[float],
    sample_rate: int,
    *,
    threshold: float = _TRAILING_SILENCE_THRESHOLD,
    release_ms: int = _TRAILING_RELEASE_MS,
) -> list[float]:
    """Trim dead trailing edge noise from synthesized clause audio safely.

    Args:
        samples: Mono float audio samples.
        sample_rate: Sample rate in Hz (`> 0`).
        threshold: Minimum absolute amplitude considered audible speech.
        release_ms: Consonant-safe release pad kept after last audible sample.

    Returns:
        Trimmed non-empty float sample list (empty only if input was empty).
    """
    if not samples:
        return []
    last_active = next(
        (idx for idx in range(len(samples) - 1, -1, -1) if abs(samples[idx]) >= threshold),
        -1,
    )
    if last_active < 0:
        return list(samples)
    pad_samples = max(0, round(sample_rate * release_ms / 1000.0))
    cutoff = min(len(samples), last_active + 1 + pad_samples)
    return list(samples[:cutoff])


# Encode mono float samples into signed 16-bit little-endian PCM bytes.
def _floats_to_pcm16(samples: Sequence[float]) -> bytes:
    """Clamp float samples into `[-1.0, 1.0]` and pack as mono PCM16 bytes."""
    pcm = array.array(
        "h",
        (max(-32767, min(32767, round(max(-1.0, min(1.0, s)) * 32767.0))) for s in samples),
    )
    if sys.byteorder != "little":
        pcm.byteswap()
    return pcm.tobytes()


# Re-validate regular non-symlink voice reference file inside the worker process.
def validate_regular_voice_ref(raw_path: str) -> Path:
    """Validate `voice_ref_path` via `O_NOFOLLOW`, `S_ISREG`, and byte cap.

    Args:
        raw_path: Candidate path to the optional reference WAV file.

    Returns:
        Verified `Path` to a regular non-symlink file `<= 25 MiB`.

    Raises:
        ValueError: If path is blank, contains NUL, is a symlink, non-regular,
            missing, empty, or exceeds `MAX_VOICE_REF_BYTES`.
    """
    if "\x00" in raw_path or not raw_path.strip():
        raise ValueError("voice_ref_path must be a non-blank filesystem path.")
    candidate = Path(os.path.abspath(raw_path.strip()))
    # Reject symlinked leaf or ancestor directory components before opening.
    if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents):
        raise ValueError(f"voice_ref_path must not traverse a symlink: {candidate}")
    try:
        fd = open_regular_fd(candidate, os.O_RDONLY, nonblock=True)
    except OSError as err:
        raise ValueError(f"Cannot open voice_ref_path {candidate}: {err}") from err
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"voice_ref_path must be a regular file: {candidate}")
        if st.st_size <= 0 or st.st_size > MAX_VOICE_REF_BYTES:
            raise ValueError(
                f"voice_ref_path size {st.st_size} outside (0, {MAX_VOICE_REF_BYTES}]: {candidate}"
            )
    finally:
        os.close(fd)
    return candidate


# Verify target output file sits inside `allowed_root` without traversing symlinks.
def _validate_contained_target(raw_target: str, allowed_root: Path, *, label: str) -> Path:
    """Reject symlink leaves/ancestors and paths escaping `allowed_root`."""
    if "\x00" in raw_target or not raw_target.strip():
        raise ValueError(f"{label} must be a non-blank path.")
    target = Path(raw_target)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError(f"Refusing symlink {label}: {target}")
    resolved = target.resolve()
    if not resolved.is_relative_to(allowed_root) or resolved == allowed_root:
        raise ValueError(f"{label} escapes allowed_output_dir ({allowed_root}): {target}")
    return target


# Lazily load the locale-appropriate Chatterbox checkpoint once per episode.
def _load_chatterbox_model(manifest: WorkerManifest) -> tuple[Any, int, str | None]:
    """Load Chatterbox TTS model once for `manifest.locale` using lazy imports.

    Args:
        manifest: Validated `WorkerManifest` specifying locale, device, and repo.

    Returns:
        Tuple of `(model, sample_rate_hz, optional_language_id)`.

    Raises:
        RuntimeError: If required ML packages or checkpoints cannot be loaded.
    """
    # Guard resemble-perth against setuptools>=82 removing pkg_resources.
    try:
        perth_mod: Any = importlib.import_module("perth")
        dummy_wm = getattr(perth_mod, "DummyWatermarker", None)
        if getattr(perth_mod, "PerthImplicitWatermarker", None) is None and callable(dummy_wm):
            perth_mod.PerthImplicitWatermarker = dummy_wm
    except ImportError:
        pass
    torch_mod: Any = importlib.import_module("torch")
    device = manifest.device
    if device == "auto":
        device = "cuda" if bool(torch_mod.cuda.is_available()) else "cpu"

    loc_lower = manifest.locale.strip().lower()
    if loc_lower.startswith("fr"):
        # Load base ChatterboxTTS and apply Thomcles French T3 safetensors strictly.
        cb_tts: Any = importlib.import_module("chatterbox.tts")
        hf_hub: Any = importlib.import_module("huggingface_hub")
        st_torch: Any = importlib.import_module("safetensors.torch")
        model = cb_tts.ChatterboxTTS.from_pretrained(device=device)
        ckpt_path = hf_hub.hf_hub_download(
            repo_id=manifest.french_checkpoint_repo,
            filename=manifest.french_checkpoint_file,
        )
        weights = st_torch.load_file(ckpt_path, device=device)
        model.t3.load_state_dict(weights, strict=True)
        return model, int(getattr(model, "sr", _DEFAULT_SAMPLE_RATE)), None

    if loc_lower.startswith("en"):
        # Prefer ChatterboxTurboTTS when available, falling back to ChatterboxTTS.
        try:
            cb_turbo: Any = importlib.import_module("chatterbox.tts_turbo")
            model = cb_turbo.ChatterboxTurboTTS.from_pretrained(device=device)
        except (ImportError, AttributeError):
            cb_tts = importlib.import_module("chatterbox.tts")
            model = cb_tts.ChatterboxTTS.from_pretrained(device=device)
        return model, int(getattr(model, "sr", _DEFAULT_SAMPLE_RATE)), None

    # All other supported locales route through ChatterboxMultilingualTTS.
    cb_mtl: Any = importlib.import_module("chatterbox.mtl_tts")
    model = cb_mtl.ChatterboxMultilingualTTS.from_pretrained(device=device)
    lang_id = loc_lower.split("-", 1)[0]
    return model, int(getattr(model, "sr", _DEFAULT_SAMPLE_RATE)), lang_id


# Execute one validated manifest: single model load, clause synthesis, atomic outputs.
def run_worker_manifest(
    manifest: WorkerManifest,
    *,
    model_loader: ModelLoaderFn | None = None,
) -> WorkerReceipt:
    """Synthesize every beat in `manifest` atomically and emit `WorkerReceipt`.

    Args:
        manifest: Validated `WorkerManifest` with beats and output boundaries.
        model_loader: Optional injectable model loader for `< 2s` hermetic tests.

    Returns:
        Validated `WorkerReceipt` persisted atomically to `manifest.receipt_path`.

    Raises:
        ValueError: If paths escape `allowed_output_dir`, are symlinks, or audio fails.
        RuntimeError: If model loading or synthesis returns empty audio.
    """
    raw_root = Path(manifest.allowed_output_dir)
    if raw_root.is_symlink() or not raw_root.is_dir():
        raise ValueError(f"allowed_output_dir must be an existing non-symlink dir: {raw_root}")
    allowed_root = raw_root.resolve()
    receipt_target = _validate_contained_target(
        manifest.receipt_path, allowed_root, label="receipt_path"
    )
    beat_targets = [
        (b, _validate_contained_target(b.output_wav, allowed_root, label=f"beat {b.beat_id}"))
        for b in manifest.beats
    ]
    voice_ref: str | None = (
        str(validate_regular_voice_ref(manifest.voice_ref_path))
        if manifest.voice_ref_path is not None
        else None
    )

    loader = model_loader or _load_chatterbox_model
    model, sample_rate, language_id = loader(manifest)
    if sample_rate <= 0:
        raise RuntimeError(f"Chatterbox model returned invalid sample_rate: {sample_rate}")

    # Synthesize all episode beats under one model load, stitching clause silences.
    for beat, target_wav in beat_targets:
        clauses = split_text_for_pauses(
            beat.text,
            pause_sentence_ms=manifest.pause_sentence_ms,
            pause_colon_ms=manifest.pause_colon_ms,
            pause_comma_ms=manifest.pause_comma_ms,
        )
        if not clauses:
            raise ValueError(f"Beat {beat.beat_id!r} produced no speakable clauses.")

        combined_samples: list[float] = []
        for clause_text, pause_ms in clauses:
            gen_kwargs: dict[str, Any] = {
                "exaggeration": float(manifest.exaggeration),
                "cfg_weight": float(manifest.cfg_weight),
            }
            if voice_ref is not None:
                gen_kwargs["audio_prompt_path"] = voice_ref
            if language_id is not None:
                gen_kwargs["language_id"] = language_id
            # Drop kwargs unsupported by Turbo variants lacking VAR_KEYWORD.
            sig = inspect.signature(model.generate)
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                gen_kwargs = {k: v for k, v in gen_kwargs.items() if k in sig.parameters}
            raw_wav = model.generate(clause_text, **gen_kwargs)
            trimmed = trim_trailing_silence(_to_mono_floats(raw_wav), sample_rate)
            if not trimmed:
                raise RuntimeError(f"Chatterbox generated empty audio for beat {beat.beat_id!r}.")
            combined_samples.extend(trimmed)
            if pause_ms > 0:
                silence_len = round(sample_rate * pause_ms / 1000.0)
                if silence_len > 0:
                    combined_samples.extend([0.0] * silence_len)

        wav_bytes = pcm16_to_wav_bytes(_floats_to_pcm16(combined_samples), sample_rate=sample_rate)
        atomic_write_bytes(target_wav, allowed_root, wav_bytes)

    receipt = WorkerReceipt(ok=True, sample_rate=sample_rate, beats_written=len(beat_targets))
    atomic_write_text(receipt_target, allowed_root, receipt.model_dump_json() + "\n")
    return receipt


# CLI entrypoint invoked via `python -m src.adapters._chatterbox_tts_worker --manifest <path>`.
def main(argv: Sequence[str] | None = None) -> int:
    """Read manifest safely, synthesize beats, write receipt, and emit stdout JSON."""
    parser = argparse.ArgumentParser(description="Isolated Chatterbox TTS worker")
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    manifest_raw = read_regular_json_text(Path(args.manifest), label="Chatterbox worker manifest")
    manifest = WorkerManifest.model_validate_json(manifest_raw)
    receipt = run_worker_manifest(manifest)
    # Emit one clean JSON summary line to stdout; never print tokens or environment.
    sys.stdout.write(json.dumps(receipt.model_dump(mode="json")) + "\n")
    sys.stdout.flush()
    return 0


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "DEFAULT_FRENCH_CHECKPOINT_FILE",
    "DEFAULT_FRENCH_CHECKPOINT_REPO",
    "DEFAULT_PAUSE_COLON_MS",
    "DEFAULT_PAUSE_COMMA_MS",
    "DEFAULT_PAUSE_SENTENCE_MS",
    "MAX_VOICE_REF_BYTES",
    "ModelLoaderFn",
    "WorkerBeatSpec",
    "WorkerManifest",
    "WorkerReceipt",
    "main",
    "run_worker_manifest",
    "split_text_for_pauses",
    "trim_trailing_silence",
    "validate_regular_voice_ref",
]


if __name__ == "__main__":
    raise SystemExit(main())
