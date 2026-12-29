"""Procedural micro-SFX WAV synthesis for Motion Grammar Library v1.

Generates three deterministic, clean-room stereo PCM16 RIFF WAV accents using
only the Python standard library (`camera_whoosh`, `ui_tick`, `lock_on_ping`)
with strict `work_dir` containment and atomic filesystem replacement.
"""

from __future__ import annotations

import io
import math
import os
import random
import struct
import tempfile
import wave
from pathlib import Path
from typing import Literal

from src.studio.exceptions import RenderError

MicroSfxKind = Literal[
    "camera_whoosh",
    "whoosh_tactile_paper",
    "ui_tick",
    "ui_tick_crisp",
    "lock_on_ping",
    "lock_on_ping_glass",
    "chapter_riser_subbass",
]
# Map PR #47 canonical playbook SFX names to their procedural synthesis families.
_SFX_ALIASES: dict[str, str] = {
    "camera_whoosh": "camera_whoosh",
    "whoosh_tactile_paper": "camera_whoosh",
    "ui_tick": "ui_tick",
    "ui_tick_crisp": "ui_tick",
    "lock_on_ping": "lock_on_ping",
    "lock_on_ping_glass": "lock_on_ping",
    "chapter_riser_subbass": "chapter_riser_subbass",
}
VALID_MICRO_SFX_KINDS: frozenset[str] = frozenset(_SFX_ALIASES.keys())
_VALID_SFX_KINDS: frozenset[str] = VALID_MICRO_SFX_KINDS
# Target durations (seconds) and peak ceiling levels (dBFS) per PR #45 + PR #47 specs.
_SFX_SPEC: dict[str, tuple[float, float]] = {
    "camera_whoosh": (0.28, -20.0),
    "ui_tick": (0.045, -22.0),
    "lock_on_ping": (0.35, -18.0),
    "chapter_riser_subbass": (1.80, -15.0),
}


# Convert negative dBFS peak ceiling to linear normalized sample amplitude in (0, 1].
def _dbfs_to_amp(dbfs: float) -> float:
    """Convert a dBFS level (e.g. `-20.0`) into linear amplitude."""
    return float(10.0 ** (dbfs / 20.0))


# Atomically persist stereo PCM16 RIFF WAV bytes strictly inside optional `work_dir`.
def _write_stereo_wav_atomic(
    output_path: Path | str,
    *,
    sample_rate: int,
    pcm_bytes: bytes,
    work_dir: Path | None = None,
) -> Path:
    """Write stereo PCM16 WAV bytes atomically while enforcing optional `work_dir` bounds.

    Args:
        output_path: Target `.wav` path.
        sample_rate: Sample rate in Hz (`>= 8000`).
        pcm_bytes: Interleaved little-endian stereo signed 16-bit PCM payload.
        work_dir: Optional workspace root that `output_path` must remain inside.

    Returns:
        Resolved output `Path`.

    Raises:
        RenderError: If `output_path` is blank, escapes `work_dir`, or write fails.
    """
    out_str = str(output_path).strip()
    if not out_str or "\x00" in out_str:
        raise RenderError("output_path must be a clean non-blank path.")
    raw_out = Path(out_str)
    if raw_out.is_symlink() or raw_out.parent.is_symlink():
        raise RenderError(f"Micro-SFX output path must not traverse a symlink: {raw_out}")
    out_path = raw_out.resolve()
    if work_dir is not None and not out_path.is_relative_to(work_dir.resolve()):
        raise RenderError(f"Micro-SFX path {out_path} escapes workspace {work_dir.resolve()}.")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    wav_bytes = buf.getvalue()
    tmp_name: str | None = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "wb", dir=out_path.parent, prefix=".tmp-micro-sfx-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(wav_bytes)
            tmp.flush()
        os.replace(tmp_name, out_path)
    except OSError as err:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise RenderError(f"Failed writing micro-SFX WAV {out_path}: {err}") from err
    return out_path


# Synthesize a soft bandpass-swept pink-noise whoosh (220Hz -> 900Hz -> 300Hz, 0.28s).
def _render_camera_whoosh(n_samples: int, sample_rate: int) -> tuple[list[float], list[float]]:
    """Generate stereo float samples for `camera_whoosh` using deterministic pink noise."""
    rng = random.Random(4501)
    # Paul Kellet 7-pole pink-noise state registers keep low-end air velvety and deterministic.
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    # Dual State-Variable Filter (SVF) registers for subtle L/R stereo air spread.
    lp_l = bp_l = 0.0
    lp_r = bp_r = 0.0
    left: list[float] = []
    right: list[float] = []
    q_damp = 0.52
    inv_n = 1.0 / max(1, n_samples - 1)
    for i in range(n_samples):
        u = i * inv_n
        white = rng.uniform(-1.0, 1.0)
        b0 = 0.99886 * b0 + white * 0.0555179
        b1 = 0.99332 * b1 + white * 0.0750759
        b2 = 0.96900 * b2 + white * 0.1538520
        b3 = 0.86650 * b3 + white * 0.3104856
        b4 = 0.55000 * b4 + white * 0.5329522
        b5 = -0.7616 * b5 - white * 0.0168980
        pink = b0 + b1 + b2 + b3 + b4 + b5 + b6 + white * 0.5362
        b6 = white * 0.115926
        # Sweep bandpass center frequency smoothly: 220Hz -> 900Hz -> 300Hz.
        if u < 0.45:
            p = u / 0.45
            fc = 220.0 + (900.0 - 220.0) * (0.5 - 0.5 * math.cos(math.pi * p))
        else:
            p = (u - 0.45) / 0.55
            fc = 900.0 + (300.0 - 900.0) * (0.5 - 0.5 * math.cos(math.pi * p))
        # Apply slightly offset cutoff between L and R for crisp spatial pan breadth.
        f_l = min(0.75, 2.0 * math.sin(math.pi * (fc * 0.97) / sample_rate))
        f_r = min(0.75, 2.0 * math.sin(math.pi * (fc * 1.03) / sample_rate))
        hp_l = pink - lp_l - q_damp * bp_l
        bp_l += f_l * hp_l
        lp_l += f_l * bp_l
        hp_r = pink - lp_r - q_damp * bp_r
        bp_r += f_r * hp_r
        lp_r += f_r * bp_r
        # Raised-cosine bell envelope eliminates start/end clicks cleanly.
        env = math.sin(math.pi * u) ** 1.35
        left.append(bp_l * env)
        right.append(bp_r * env)
    return left, right


# Synthesize a crisp damped 1800Hz sine + transient UI spotlight click (0.045s).
def _render_ui_tick(n_samples: int, sample_rate: int) -> tuple[list[float], list[float]]:
    """Generate stereo float samples for `ui_tick`."""
    rng = random.Random(4502)
    left: list[float] = []
    right: list[float] = []
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / sample_rate
    for i in range(n_samples):
        t = i * inv_sr
        attack = min(1.0, t / 0.0012)
        decay = math.exp(-t / 0.0095)
        transient = (rng.uniform(-1.0, 1.0) * math.exp(-t / 0.0016)) * 0.25
        tone_l = math.sin(two_pi * 1796.0 * t) + 0.22 * math.sin(two_pi * 3592.0 * t)
        tone_r = math.sin(two_pi * 1804.0 * t) + 0.22 * math.sin(two_pi * 3608.0 * t)
        env = attack * decay
        left.append((tone_l * env) + transient)
        right.append((tone_r * env) + transient)
    return left, right


# Synthesize a soft harmonic two-tone chime (523Hz + 784Hz, 0.35s) for key reveals/chapters.
def _render_lock_on_ping(n_samples: int, sample_rate: int) -> tuple[list[float], list[float]]:
    """Generate stereo float samples for `lock_on_ping`."""
    left: list[float] = []
    right: list[float] = []
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / sample_rate
    second_onset = 0.022
    for i in range(n_samples):
        t = i * inv_sr
        env1 = (
            (0.5 - 0.5 * math.cos(math.pi * (t / 0.012)))
            if t < 0.012
            else math.exp(-7.2 * (t - 0.012))
        )
        t2 = max(0.0, t - second_onset)
        env2 = (
            0.0
            if t < second_onset
            else (
                (0.5 - 0.5 * math.cos(math.pi * (t2 / 0.012)))
                if t2 < 0.012
                else math.exp(-6.8 * (t2 - 0.012))
            )
        )
        val_l = 0.62 * env1 * math.sin(two_pi * 522.85 * t) + 0.48 * env2 * math.sin(
            two_pi * 783.59 * t2
        )
        val_r = 0.62 * env1 * math.sin(two_pi * 523.65 * t) + 0.48 * env2 * math.sin(
            two_pi * 784.39 * t2
        )
        left.append(val_l)
        right.append(val_r)
    return left, right


# Synthesize a sub-sine 30Hz -> 80Hz riser + subtle 120Hz mobile-audible harmonic (1.8s, -15 dBFS).
def _render_chapter_riser_subbass(
    n_samples: int, sample_rate: int
) -> tuple[list[float], list[float]]:
    """Generate stereo float samples for `chapter_riser_subbass`."""
    left: list[float] = []
    right: list[float] = []
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / sample_rate
    inv_n = 1.0 / max(1, n_samples - 1)
    phase_sub_l = 0.0
    phase_sub_r = 0.0
    phase_harm = 0.0
    for i in range(n_samples):
        u = i * inv_n
        # Smooth upward frequency sweep 30Hz -> 80Hz with slight stereo width on sub-sine.
        freq_sub = 30.0 + 50.0 * (u * u)
        phase_sub_l += two_pi * (freq_sub - 0.35) * inv_sr
        phase_sub_r += two_pi * (freq_sub + 0.35) * inv_sr
        # Subtle 120Hz harmonic layer stays audible on compact laptop/mobile speakers.
        phase_harm += two_pi * 120.0 * inv_sr
        # Smooth rise over first 88% followed by rapid click-free release over final 12%.
        if u < 0.88:
            env = (0.5 - 0.5 * math.cos(math.pi * (u / 0.88))) ** 1.15
        else:
            tail = (u - 0.88) / 0.12
            env = 0.5 + 0.5 * math.cos(math.pi * tail)
        harm = 0.24 * math.sin(phase_harm)
        left.append((0.76 * math.sin(phase_sub_l) + harm) * env)
        right.append((0.76 * math.sin(phase_sub_r) + harm) * env)
    return left, right


# Public entry point for PR #45 + PR #47 Motion Grammar procedural micro-SFX WAV generation.
def synthesize_micro_sfx_wav(
    sfx_kind: MicroSfxKind,
    output_path: Path | str,
    *,
    sample_rate: int = 24000,
    work_dir: Path | None = None,
) -> Path:
    """Synthesize a deterministic Motion Grammar micro-SFX stereo PCM16 RIFF WAV.

    Args:
        sfx_kind: Preset ID (`"camera_whoosh"`, `"ui_tick"`, `"lock_on_ping"`,
            `"chapter_riser_subbass"`, or PR #47 canonical alias).
        output_path: Target `.wav` file path.
        sample_rate: Output sample rate in Hz (`>= 8000`, default `24000`).
        work_dir: Optional bounded workspace directory enforcing containment.

    Returns:
        Resolved written `Path`.

    Raises:
        RenderError: If `sfx_kind` or `sample_rate` is invalid, path escapes `work_dir`,
            or writing fails.
    """
    if sfx_kind not in _VALID_SFX_KINDS:
        raise RenderError(
            f"Unsupported micro-SFX kind {sfx_kind!r}; expected one of {sorted(_VALID_SFX_KINDS)}."
        )
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate < 8000:
        raise RenderError(f"sample_rate must be an integer >= 8000, got {sample_rate!r}.")

    canonical = _SFX_ALIASES[sfx_kind]
    duration_s, target_dbfs = _SFX_SPEC[canonical]
    n_samples = max(1, round(duration_s * sample_rate))
    if canonical == "camera_whoosh":
        left, right = _render_camera_whoosh(n_samples, sample_rate)
    elif canonical == "ui_tick":
        left, right = _render_ui_tick(n_samples, sample_rate)
    elif canonical == "chapter_riser_subbass":
        left, right = _render_chapter_riser_subbass(n_samples, sample_rate)
    else:
        left, right = _render_lock_on_ping(n_samples, sample_rate)

    # Normalize strictly to the preset dBFS peak ceiling so SFX sits gracefully under voice.
    peak = max((max(abs(lv), abs(rv)) for lv, rv in zip(left, right, strict=True)), default=0.0)
    gain = (_dbfs_to_amp(target_dbfs) / peak) if peak > 1e-9 else 0.0
    pcm = bytearray(n_samples * 4)
    for idx, (lv, rv) in enumerate(zip(left, right, strict=True)):
        s_l = max(-1.0, min(1.0, lv * gain))
        s_r = max(-1.0, min(1.0, rv * gain))
        struct.pack_into("<hh", pcm, idx * 4, math.trunc(s_l * 32767.0), math.trunc(s_r * 32767.0))

    return _write_stereo_wav_atomic(
        output_path,
        sample_rate=sample_rate,
        pcm_bytes=bytes(pcm),
        work_dir=work_dir,
    )


__all__ = ["VALID_MICRO_SFX_KINDS", "MicroSfxKind", "synthesize_micro_sfx_wav"]
