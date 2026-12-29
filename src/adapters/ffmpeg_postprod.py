"""FFmpeg audio post-production (`loudnorm`, BGM ducking, SFX mixing) adapter.

Provides immutable `AudioPostProdConfig`, deterministic `shell=False` FFmpeg
filtergraph construction (`build_postprod_ffmpeg_args`), and sandboxed
`SubprocessRunner` execution (`postprocess_audio`) with strict `work_dir`
containment and `<= 60s` timeout enforcement (`src.adapters.ffmpeg_postprod`).
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import struct
import tempfile
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from src.adapters._micro_sfx import (
    VALID_MICRO_SFX_KINDS,
    MicroSfxKind,
    synthesize_micro_sfx_wav,
)
from src.studio.exceptions import RenderError
from src.studio.models import AspectProfile

_logger = logging.getLogger(__name__)
_MAX_TIMEOUT_SECONDS = 60.0
# Mirror allowlisted child environment keys so post-prod subprocesses never see secrets.
_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {"PATH", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONPATH"}
)
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)
_LOUDNORM_REQUIRED_KEYS: tuple[str, ...] = (
    "input_i",
    "input_lra",
    "input_tp",
    "input_thresh",
    "target_offset",
)


# Structural subprocess result & runner protocols avoiding circular imports.
@runtime_checkable
class _SubprocessResultLike(Protocol):
    """Minimal read-only structural subprocess return contract."""

    @property
    def returncode(self) -> int:
        """Exit code returned by subprocess."""
        ...

    @property
    def stderr(self) -> str:
        """Captured standard error."""
        ...


@runtime_checkable
class PostProdRunner(Protocol):
    """Minimal async subprocess runner matching `manim_renderer_adapter.SubprocessRunner`."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> _SubprocessResultLike:
        """Execute a `shell=False` command inside `cwd` with scrubbed `env`.

        Args:
            argv: Explicit command and arguments sequence.
            cwd: Working directory for the child process.
            env: Allowlisted scrubbed environment mapping.
            timeout_seconds: Bounded execution timeout in seconds.
            input_text: Optional UTF-8 stdin payload passed to the process.

        Returns:
            Subprocess result exposing `returncode` and `stderr`.
        """
        ...


# Validate finite non-bool numeric parameters and optional inclusive/exclusive bounds.
def _require_finite(
    value: float,
    name: str,
    *,
    lo: float | None = None,
    hi: float | None = None,
    lo_inc: bool = True,
    hi_inc: bool = True,
) -> float:
    """Validate that `value` is finite non-bool and within optional `[lo, hi]` bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RenderError(f"{name} must be a finite float, got {value!r}.")
    num = float(value)
    if (lo is not None and (num < lo if lo_inc else num <= lo)) or (
        hi is not None and (num > hi if hi_inc else num >= hi)
    ):
        raise RenderError(f"{name} out of bounds, got {num!r}.")
    return num


# Format integer-valued floats without trailing `.0` for crisp FFmpeg filter strings.
def _fmt_num(value: float) -> str:
    """Format a finite float cleanly (`-16.0` -> `'-16'`, `-1.5` -> `'-1.5'`)."""
    return str(int(value)) if value.is_integer() else f"{value:g}"


# Immutable broadcast audio post-production specification.
@dataclass(frozen=True)
class AudioPostProdConfig:
    """Immutable configuration for EBU R128 `loudnorm`, BGM ducking, and SFX mixing."""

    # Default to YouTube broadcast target loudness (-14 LUFS) with -1.5 dBTP headroom.
    target_lufs: float = -14.0
    true_peak_db: float = -1.5
    lra: float = 11.0
    bgm_path: str | None = None
    bgm_volume_db: float = -22.0
    sfx_events: tuple[tuple[str, float], ...] = ()
    duck_threshold: float = 0.03
    duck_ratio: float = 4.0
    transition_sfx_path: str | None = None
    accent_sfx_path: str | None = None

    def __post_init__(self) -> None:
        """Validate loudness targets, sidechain ducking ratios, and optional asset paths.

        Raises:
            RenderError: If any numeric parameter, `bgm_path`, or `sfx_events` is invalid.
        """
        # Validate EBU R128 loudness bounds and sidechain compression thresholds.
        lufs = _require_finite(self.target_lufs, "target_lufs", lo=-70.0, hi=0.0, hi_inc=False)
        tp = _require_finite(self.true_peak_db, "true_peak_db", lo=-9.0, hi=0.0)
        lra_val = _require_finite(self.lra, "lra", lo=0.0, hi=50.0, lo_inc=False)
        bgm_vol = _require_finite(self.bgm_volume_db, "bgm_volume_db")
        thresh = _require_finite(
            self.duck_threshold, "duck_threshold", lo=0.0, hi=1.0, lo_inc=False
        )
        ratio = _require_finite(self.duck_ratio, "duck_ratio", lo=1.0)
        # Normalize optional BGM path and validate each (sfx_path, delay_seconds) pair.
        cleaned_bgm = None if self.bgm_path is None else self.bgm_path.strip()
        if self.bgm_path is not None and not cleaned_bgm:
            raise RenderError("bgm_path must not be blank when provided.")
        cleaned_trans = (
            None if self.transition_sfx_path is None else self.transition_sfx_path.strip()
        )
        if self.transition_sfx_path is not None and not cleaned_trans:
            raise RenderError("transition_sfx_path must not be blank when provided.")
        cleaned_accent = None if self.accent_sfx_path is None else self.accent_sfx_path.strip()
        if self.accent_sfx_path is not None and not cleaned_accent:
            raise RenderError("accent_sfx_path must not be blank when provided.")
        cleaned_sfx: list[tuple[str, float]] = []
        for sfx_path, delay_s in self.sfx_events:
            cleaned_path = str(sfx_path).strip()
            if not cleaned_path:
                raise RenderError("sfx_events paths must not be blank.")
            cleaned_sfx.append((cleaned_path, _require_finite(delay_s, "sfx_events delay", lo=0.0)))
        updates = {
            "target_lufs": lufs,
            "true_peak_db": tp,
            "lra": lra_val,
            "bgm_path": cleaned_bgm,
            "bgm_volume_db": bgm_vol,
            "sfx_events": tuple(cleaned_sfx),
            "duck_threshold": thresh,
            "duck_ratio": ratio,
            "transition_sfx_path": cleaned_trans,
            "accent_sfx_path": cleaned_accent,
        }
        for attr, val in updates.items():
            object.__setattr__(self, attr, val)


# Parse trailing FFmpeg EBU R128 loudnorm JSON stats for accurate two-pass normalization.
def parse_loudnorm_stats(stderr: str) -> dict[str, str] | None:
    """Extract finite loudnorm measurement fields from Pass-1 FFmpeg `stderr`.

    Args:
        stderr: Raw UTF-8 stderr text emitted by FFmpeg `loudnorm=print_format=json`.

    Returns:
        Dict containing `input_i`, `input_lra`, `input_tp`, `input_thresh`, and
        `target_offset` string values, or `None` if absent or non-finite.
    """
    matches = _LOUDNORM_JSON_RE.findall(stderr or "")
    if not matches:
        return None
    try:
        parsed = json.loads(matches[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    stats: dict[str, str] = {}
    for key in _LOUDNORM_REQUIRED_KEYS:
        raw_val = parsed.get(key)
        if raw_val is None or isinstance(raw_val, bool):
            return None
        try:
            num = float(str(raw_val).strip())
        except ValueError:
            return None
        if not math.isfinite(num):
            return None
        stats[key] = f"{num:.2f}"
    return stats


# Build the canonical EBU R128 loudnorm filter specification string.
def build_loudnorm_filter(
    config: AudioPostProdConfig | None = None,
    *,
    measured_stats: Mapping[str, str] | None = None,
    print_json: bool = False,
) -> str:
    """Return the FFmpeg `loudnorm` filter expression for `config`.

    Args:
        config: Optional `AudioPostProdConfig` (defaults to `-14 LUFS / -1.5 dBTP / 11 LRA`).
        measured_stats: Optional Pass-1 stats dict enabling linear Pass-2 normalization.
        print_json: When True, emit Pass-1 JSON measurement summary to stderr.

    Returns:
        FFmpeg `loudnorm=...` audio filter string.
    """
    cfg = config or AudioPostProdConfig()
    base = (
        f"loudnorm=I={_fmt_num(cfg.target_lufs)}"
        f":TP={_fmt_num(cfg.true_peak_db)}"
        f":LRA={_fmt_num(cfg.lra)}"
    )
    if measured_stats is not None:
        return (
            f"{base}:linear=true"
            f":measured_I={measured_stats['input_i']}"
            f":measured_LRA={measured_stats['input_lra']}"
            f":measured_TP={measured_stats['input_tp']}"
            f":measured_thresh={measured_stats['input_thresh']}"
            f":offset={measured_stats['target_offset']}"
        )
    if print_json:
        return f"{base}:print_format=json"
    return base


# Construct shell=False FFmpeg argv for loudness normalization, BGM ducking, and SFX mixing.
def build_postprod_ffmpeg_args(
    narration_path: Path | str,
    output_audio_path: Path | str,
    config: AudioPostProdConfig | None = None,
    *,
    ffmpeg_bin: str = "ffmpeg",
    work_dir: Path | None = None,
    measured_stats: Mapping[str, str] | None = None,
    null_pass: bool = False,
) -> list[str]:
    """Build explicit `shell=False` FFmpeg arguments for audio post-production.

    Args:
        narration_path: Path to primary narration audio track.
        output_audio_path: Target post-processed audio file path.
        config: Optional `AudioPostProdConfig` controlling loudness, BGM, and SFX.
        ffmpeg_bin: FFmpeg executable name or path.
        work_dir: Optional bounded workspace root enforcing `output_audio_path` containment.
        measured_stats: Optional Pass-1 loudnorm JSON measurements for linear Pass 2.
        null_pass: When True, emit a Pass-1 analysis command outputting `-f null -`.

    Returns:
        Explicit `argv` list suitable for `subprocess.run(..., shell=False)`.

    Raises:
        RenderError: If paths are blank, `ffmpeg_bin` is blank, or `output_audio_path`
            escapes `work_dir`.
    """
    cfg = config or AudioPostProdConfig()
    # Enforce non-blank inputs and bounded work_dir containment for output files.
    narr_str, out_str, bin_str = (
        str(narration_path).strip(),
        str(output_audio_path).strip(),
        ffmpeg_bin.strip(),
    )
    if not narr_str or not out_str or not bin_str:
        raise RenderError("narration_path, output_audio_path, and ffmpeg_bin must not be blank.")
    out_path = Path(out_str)
    if work_dir is not None:
        base, resolved_out = work_dir.resolve(), out_path.resolve()
        if not resolved_out.is_relative_to(base):
            raise RenderError(f"Post-prod output path {resolved_out} escapes workspace {base}.")
        out_path = resolved_out

    argv: list[str] = [bin_str, "-y", "-i", narr_str]
    loudnorm_expr = build_loudnorm_filter(cfg, measured_stats=measured_stats, print_json=null_pass)
    # Fast single-input path when neither BGM ducking nor SFX overlays are configured.
    if cfg.bgm_path is None and not cfg.sfx_events:
        argv.extend(["-af", loudnorm_expr])
    else:
        filters: list[str] = []
        mix_inputs: list[str] = []
        next_idx = 1
        # Sidechain-duck background music under narration voice when BGM is configured.
        if cfg.bgm_path is not None:
            argv.extend(["-stream_loop", "-1", "-i", cfg.bgm_path])
            filters.extend(
                [
                    "[0:a]aformat=channel_layouts=stereo,asplit=2[voice][sc]",
                    f"[{next_idx}:a]volume={_fmt_num(cfg.bgm_volume_db)}dB[bgm_lvl]",
                    "[bgm_lvl][sc]sidechaincompress="
                    f"threshold={_fmt_num(cfg.duck_threshold)}"
                    f":ratio={_fmt_num(cfg.duck_ratio)}:attack=20:release=180[bgm_duck]",
                ]
            )
            mix_inputs.extend(["[voice]", "[bgm_duck]"])
            next_idx += 1
        else:
            mix_inputs.append("[0:a]")
        # Delay each SFX event to its millisecond offset and mix cleanly with narration.
        for sfx_i, (sfx_path, delay_s) in enumerate(cfg.sfx_events):
            argv.extend(["-i", sfx_path])
            delay_ms = max(0, round(delay_s * 1000.0))
            filters.append(f"[{next_idx}:a]adelay={delay_ms}|{delay_ms}[sfx{sfx_i}]")
            mix_inputs.append(f"[sfx{sfx_i}]")
            next_idx += 1
        # Mix narration voice, ducked BGM, and delayed SFX streams before loudnorm.
        filters.append(
            f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:normalize=0[mixed]"
        )
        filters.append(f"[mixed]{loudnorm_expr}[out]")
        argv.extend(["-filter_complex", ";".join(filters), "-map", "[out]"])

    # Emit null sink for Pass-1 measurement, else stereo PCM16/AAC at 48 kHz.
    if null_pass:
        return [*argv, "-f", "null", "-"]
    codec_args = (
        ["-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000"]
        if out_path.suffix.lower() == ".wav"
        else ["-c:a", "aac", "-ac", "2", "-b:a", "192k", "-ar", "48000"]
    )
    return [*argv, *codec_args, str(out_path)]


# Execute FFmpeg post-production inside bounded work_dir with scrubbed env and timeout.
async def postprocess_audio(
    narration_path: Path | str,
    output_audio_path: Path | str,
    *,
    work_dir: Path,
    config: AudioPostProdConfig | None = None,
    runner: PostProdRunner,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = 60.0,
    ffmpeg_bin: str = "ffmpeg",
) -> Path:
    """Run FFmpeg post-production via `runner` within `work_dir` containment.

    Args:
        narration_path: Path to input narration audio file.
        output_audio_path: Output path inside `work_dir`.
        work_dir: Bounded workspace directory containing `output_audio_path`.
        config: Optional `AudioPostProdConfig`.
        runner: Sandboxed `SubprocessRunner` executing `shell=False` FFmpeg.
        env: Optional allowlisted child environment mapping.
        timeout_seconds: Bounded execution timeout (`0 < timeout <= 60.0`).
        ffmpeg_bin: FFmpeg executable name or path.

    Returns:
        Resolved output `Path` inside `work_dir`.

    Raises:
        RenderError: If timeout, env keys, path containment, or FFmpeg execution fails.
    """
    # Reject bool/out-of-range timeouts and unscrubbed child environments pre-spawn.
    timeout = _require_finite(timeout_seconds, "timeout_seconds", lo=0.0, hi=_MAX_TIMEOUT_SECONDS)
    if timeout <= 0.0:
        raise RenderError(
            f"Post-prod timeout must be in (0, {_MAX_TIMEOUT_SECONDS}], got {timeout!r}."
        )
    if env is None:
        clean_env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k)) is not None}
    else:
        if disallowed := (set(env.keys()) - _SAFE_ENV_KEYS):
            raise RenderError(
                f"Unscrubbed environment keys forbidden in postprod: {sorted(disallowed)}"
            )
        clean_env = {str(k): str(v) for k, v in env.items()}

    # Run Pass 1 loudnorm JSON analysis, then Pass 2 (linear when measured stats parse cleanly).
    base = work_dir.resolve()
    pass1_argv = build_postprod_ffmpeg_args(
        narration_path,
        output_audio_path,
        config,
        ffmpeg_bin=ffmpeg_bin,
        work_dir=base,
        null_pass=True,
    )
    pass1_res = await runner.run(pass1_argv, cwd=base, env=clean_env, timeout_seconds=timeout)
    measured = parse_loudnorm_stats(pass1_res.stderr or "") if pass1_res.returncode == 0 else None
    if pass1_res.returncode != 0:
        _logger.warning(
            "FFmpeg loudnorm pass 1 failed (rc=%d); falling back to single-pass.",
            pass1_res.returncode,
        )
    argv = build_postprod_ffmpeg_args(
        narration_path,
        output_audio_path,
        config,
        ffmpeg_bin=ffmpeg_bin,
        work_dir=base,
        measured_stats=measured,
    )
    resolved_out = Path(argv[-1]).resolve()
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    res = await runner.run(argv, cwd=base, env=clean_env, timeout_seconds=timeout)
    if res.returncode != 0:
        _logger.warning(
            "FFmpeg post-production failed (rc=%d): %s", res.returncode, (res.stderr or "")[:200]
        )
        raise RenderError(f"ffmpeg postprod failed (rc={res.returncode}): {res.stderr}")
    return resolved_out


# Atomic WAV writer ensuring output containment and clean temp-file removal on error.
def _write_wav_atomic(
    output_path: Path | str,
    *,
    channels: int,
    sample_rate: int,
    pcm_bytes: bytes,
    prefix: str,
    label: str,
    work_dir: Path | None = None,
) -> Path:
    """Atomically write PCM16 RIFF WAV bytes strictly inside optional `work_dir`."""
    out_str = str(output_path).strip()
    if not out_str:
        raise RenderError("output_path must not be blank.")
    out_path = Path(out_str).resolve()
    if work_dir is not None and not out_path.is_relative_to(work_dir.resolve()):
        raise RenderError(f"{label} path {out_path} escapes workspace {work_dir.resolve()}.")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    wav_bytes = buf.getvalue()
    tmp_name: str | None = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "wb", dir=out_path.parent, prefix=prefix, delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(wav_bytes)
            tmp.flush()
        os.replace(tmp_name, out_path)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise RenderError(f"Failed writing {label} WAV {out_path}: {err}") from err
    return out_path


# Synthesize a warm, clean-room loopable stereo ambient editorial pad WAV using pure stdlib.
def synthesize_ambient_bgm_wav(
    output_path: Path | str,
    *,
    duration_seconds: float = 12.0,
    sample_rate: int = 24000,
    work_dir: Path | None = None,
) -> Path:
    """Generate a seamless warm stereo PCM16 RIFF WAV pad for ducked BGM mixing.

    Args:
        output_path: Target `.wav` file path.
        duration_seconds: Loop duration in seconds (`> 0.0`, default `12.0`).
        sample_rate: Output sample rate in Hz (`>= 8000`, default `24000`).
        work_dir: Optional bounded directory that `output_path` must stay inside.

    Returns:
        Resolved written `Path`.

    Raises:
        RenderError: If parameters are invalid, path escapes `work_dir`, or write fails.
    """
    dur = _require_finite(duration_seconds, "duration_seconds", lo=0.0, lo_inc=False)
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate < 8000:
        raise RenderError(f"sample_rate must be an integer >= 8000, got {sample_rate!r}.")

    n_samples = max(1, round(dur * sample_rate))
    # Gentle evolving Cmaj9 -> Am9 -> Fmaj9 -> G6 pad with mellow low-order harmonics.
    chords: tuple[tuple[float, ...], ...] = (
        (130.81, 196.00, 246.94, 293.66),
        (110.00, 164.81, 196.00, 246.94),
        (87.31, 130.81, 164.81, 220.00),
        (98.00, 146.83, 196.00, 246.94),
    )
    pcm = bytearray(n_samples * 4)
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / sample_rate
    num_chords = len(chords)
    fade_len = min(n_samples // 8, round(sample_rate * 0.25))
    for i in range(n_samples):
        t = i * inv_sr
        pos = (t / dur) * num_chords
        idx_a = int(pos) % num_chords
        idx_b = (idx_a + 1) % num_chords
        frac = pos - math.floor(pos)
        blend = 0.5 - 0.5 * math.cos(math.pi * frac)
        breath = 0.78 + 0.22 * math.sin(two_pi * (t / dur))
        # Subtle edge envelope ensures click-free loop boundaries.
        edge = 1.0
        if fade_len > 0:
            if i < fade_len:
                edge = i / fade_len
            elif i >= n_samples - fade_len:
                edge = (n_samples - 1 - i) / fade_len
        # Accumulate left/right channels with tiny stereo detuning for editorial warmth.
        left_a = right_a = left_b = right_b = 0.0
        for freq in chords[idx_a]:
            left_a += math.sin(two_pi * (freq - 0.35) * t) + 0.22 * math.sin(
                two_pi * 2.0 * freq * t
            )
            right_a += math.sin(two_pi * (freq + 0.35) * t) + 0.18 * math.sin(
                two_pi * 2.0 * freq * t
            )
        for freq in chords[idx_b]:
            left_b += math.sin(two_pi * (freq - 0.35) * t) + 0.22 * math.sin(
                two_pi * 2.0 * freq * t
            )
            right_b += math.sin(two_pi * (freq + 0.35) * t) + 0.18 * math.sin(
                two_pi * 2.0 * freq * t
            )
        scale = 0.15 * breath * edge / 4.8
        s_l = max(-0.18, min(0.18, scale * ((1.0 - blend) * left_a + blend * left_b)))
        s_r = max(-0.18, min(0.18, scale * ((1.0 - blend) * right_a + blend * right_b)))
        struct.pack_into("<hh", pcm, i * 4, round(s_l * 32767.0), round(s_r * 32767.0))

    return _write_wav_atomic(
        output_path,
        channels=2,
        sample_rate=sample_rate,
        pcm_bytes=bytes(pcm),
        prefix=".tmp-bgm-",
        label="Ambient BGM",
        work_dir=work_dir,
    )


# Synthesize a subtle soft stereo editorial transition chime/swell WAV using pure stdlib.
def synthesize_transition_sfx_wav(
    output_path: Path | str,
    *,
    duration_seconds: float = 0.28,
    sample_rate: int = 24000,
    work_dir: Path | None = None,
) -> Path:
    """Generate a soft 0.28s stereo harmonic transition chime WAV for beat boundaries.

    Args:
        output_path: Target `.wav` file path.
        duration_seconds: Chime length in seconds (`> 0.0`, default `0.28`).
        sample_rate: Output sample rate in Hz (`>= 8000`, default `24000`).
        work_dir: Optional bounded directory that `output_path` must stay inside.

    Returns:
        Resolved written `Path`.

    Raises:
        RenderError: If parameters are invalid, path escapes `work_dir`, or write fails.
    """
    dur = _require_finite(duration_seconds, "duration_seconds", lo=0.0, lo_inc=False)
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate < 8000:
        raise RenderError(f"sample_rate must be an integer >= 8000, got {sample_rate!r}.")

    n_samples = max(1, round(dur * sample_rate))
    attack_s = min(0.035, dur * 0.25)
    pcm = bytearray(n_samples * 4)
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / sample_rate
    # Soft G4 / D5 / G5 harmonic triad with gentle exponential tail.
    voices = ((392.00, 0.50), (587.33, 0.32), (783.99, 0.18))
    for i in range(n_samples):
        t = i * inv_sr
        if t < attack_s and attack_s > 0.0:
            env = 0.5 - 0.5 * math.cos(math.pi * (t / attack_s))
        else:
            env = math.exp(-7.5 * max(0.0, t - attack_s) / max(dur, 1e-6))
        val_l = sum(amp * math.sin(two_pi * (freq - 0.5) * t) for freq, amp in voices)
        val_r = sum(amp * math.sin(two_pi * (freq + 0.5) * t) for freq, amp in voices)
        s_l = max(-0.14, min(0.14, 0.12 * env * val_l))
        s_r = max(-0.14, min(0.14, 0.12 * env * val_r))
        struct.pack_into("<hh", pcm, i * 4, round(s_l * 32767.0), round(s_r * 32767.0))

    return _write_wav_atomic(
        output_path,
        channels=2,
        sample_rate=sample_rate,
        pcm_bytes=bytes(pcm),
        prefix=".tmp-sfx-",
        label="Transition SFX",
        work_dir=work_dir,
    )


# Immutable video delivery settings controlling burned-in captions and H.264 bitrate profile.
@dataclass(frozen=True)
class VideoDeliveryConfig:
    """Immutable FFmpeg video delivery, burned-in captions, and mobile encoding settings."""

    burn_captions: bool = False
    encoding_profile: Literal["standard", "data_saver"] = "standard"

    def __post_init__(self) -> None:
        """Validate boolean caption flag and supported H.264 encoding profile.

        Raises:
            RenderError: If `burn_captions` is not a bool or `encoding_profile` is invalid.
        """
        if not isinstance(self.burn_captions, bool):
            raise RenderError(f"burn_captions must be a bool, got {self.burn_captions!r}.")
        if self.encoding_profile not in {"standard", "data_saver"}:
            raise RenderError(
                f"encoding_profile must be 'standard' or 'data_saver', "
                f"got {self.encoding_profile!r}."
            )


# Escape path characters that have special meaning inside FFmpeg subtitles filter expressions.
def _escape_subtitles_filter_path(path_str: str) -> str:
    """Escape backslashes, colons, quotes, brackets, commas, and semicolons for FFmpeg."""
    escaped = path_str
    for ch in ("\\", ":", "'", "[", "]", ",", ";"):
        escaped = escaped.replace(ch, f"\\{ch}")
    return escaped


# Build FFmpeg libass subtitles filter for high-contrast burned-in captions on 16:9 or 9:16.
def build_burn_captions_filter(
    srt_path: Path | str,
    *,
    aspect_profile: AspectProfile,
    font_family: str = "Noto Sans",
    work_dir: Path | None = None,
) -> str:
    """Build an FFmpeg `subtitles=...:force_style=...` filter for burned-in captions.

    Args:
        srt_path: Path to the UTF-8 `.srt` subtitle file.
        aspect_profile: Target `AspectProfile` (`LANDSCAPE_16X9` or `PORTRAIT_9X16`).
        font_family: Font family name sanitized for libass `force_style`.
        work_dir: Optional bounded workspace root enforcing `srt_path` containment.

    Returns:
        FFmpeg `subtitles='...':force_style='...'` filter string.

    Raises:
        RenderError: If `srt_path` is blank or escapes `work_dir`.
    """
    raw_srt = str(srt_path).strip()
    if not raw_srt:
        raise RenderError("srt_path must not be blank.")
    srt_file = Path(raw_srt)
    if work_dir is not None:
        base = work_dir.resolve()
        resolved = srt_file.resolve()
        if not resolved.is_relative_to(base):
            raise RenderError(f"Subtitle path {resolved} escapes workspace {base}.")
        # Use relative POSIX path inside work_dir so spaces/colons never break filter parsing.
        display_path = resolved.relative_to(base).as_posix()
    else:
        display_path = srt_file.as_posix()

    # Strip ASS style separator characters before interpolating font_family.
    clean_font = font_family
    for ch in (",", "'", ":", ";", "="):
        clean_font = clean_font.replace(ch, "")
    clean_font = clean_font.strip() or "Noto Sans"

    # ASS uses &HAABBGGRR byte order; #0F172A at ~80% opacity is &H332A170F.
    geom = (
        "FontSize=12,MarginV=40,MarginL=18,MarginR=18"
        if aspect_profile == AspectProfile.PORTRAIT_9X16
        else "FontSize=15,MarginV=36,MarginL=28,MarginR=28"
    )
    style = (
        f"FontName={clean_font},{geom},BorderStyle=3,"
        "PrimaryColour=&H00FFFFFF,OutlineColour=&H332A170F,BackColour=&H332A170F,"
        "Bold=1,Outline=4,Shadow=0,Alignment=2"
    )
    escaped_path = _escape_subtitles_filter_path(display_path)
    return f"subtitles='{escaped_path}':force_style='{style}'"


# Build FFmpeg video/audio codec flags for standard or mobile data-saver H.264 delivery.
def build_video_encoding_args(config: VideoDeliveryConfig | None = None) -> list[str]:
    """Return FFmpeg H.264 + AAC codec flags for `config.encoding_profile`.

    Args:
        config: Optional `VideoDeliveryConfig` (defaults to `encoding_profile="standard"`).

    Returns:
        List of explicit FFmpeg CLI arguments for video/audio encoding.
    """
    cfg = config or VideoDeliveryConfig()
    # Tag HD BT.709 colorimetry explicitly so players never default to legacy SD bt470bg.
    if cfg.encoding_profile == "data_saver":
        # Tuned for crisp flat vector animation at low mobile bandwidth (~<= 900 kbps).
        return [
            "-c:v",
            "libx264",
            "-profile:v",
            "main",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-preset",
            "medium",
            "-tune",
            "animation",
            "-crf",
            "28",
            "-maxrate",
            "900k",
            "-bufsize",
            "1800k",
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            "96k",
            "-ar",
            "48000",
        ]
    return [
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-ar",
        "48000",
    ]


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "VALID_MICRO_SFX_KINDS",
    "AudioPostProdConfig",
    "MicroSfxKind",
    "PostProdRunner",
    "VideoDeliveryConfig",
    "build_burn_captions_filter",
    "build_loudnorm_filter",
    "build_postprod_ffmpeg_args",
    "build_video_encoding_args",
    "parse_loudnorm_stats",
    "postprocess_audio",
    "synthesize_ambient_bgm_wav",
    "synthesize_micro_sfx_wav",
    "synthesize_transition_sfx_wav",
]
