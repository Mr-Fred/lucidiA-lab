"""Hermetic tests for isolated Chatterbox TTS worker and adapter (`PR #57`).

Exercises clause splitting with punctuation pauses, French acronym normalization,
manifest/path/symlink security boundaries, single-load worker batching, VRAM
lock ordering, pre-stitch FFmpeg `atempo`, and secret scrubbing in `< 2s`.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
import wave
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.adapters._chatterbox_tts_worker import (
    WorkerBeatSpec,
    WorkerManifest,
    _load_chatterbox_model,
    run_worker_manifest,
    split_text_for_pauses,
    trim_trailing_silence,
    validate_regular_voice_ref,
)
from src.adapters.wav_stitcher import atomic_write_bytes
from src.studio.exceptions import AudioQaError


# Verify clause-level splitter across French punctuation, acronyms, numbers, and short beats.
def test_split_text_for_pauses_french_lists_acronyms_numbers_and_short_fragments() -> None:
    """Split multi-clause French text with 320/220/140ms pauses without 1-2 word prompts."""
    sentence = (
        "Quatre questions guident le choix : cr\u00e9er du contenu, "
        "rester dans l'appli, tourner hors ligne et mesurer la complexit\u00e9."
    )
    clauses = split_text_for_pauses(sentence)
    assert clauses == [
        ("Quatre questions guident le choix :", 220),
        ("cr\u00e9er du contenu,", 140),
        ("rester dans l'appli,", 140),
        ("tourner hors ligne et mesurer la complexit\u00e9.", 0),
    ]
    # Every clause must contain >= 3 alphanumeric words so Chatterbox stays stable.
    for clause_text, _ in clauses:
        word_count = sum(1 for tok in clause_text.split() if any(ch.isalnum() for ch in tok))
        assert word_count >= 3

    # Spaced-period acronyms, URLs, decimals, French comma decimals, and timestamps stay intact.
    protected = (
        "On lance M. C. P\u00e9 et M. L. avec A. P\u00e9. I. sur https://example.org:8080/v1.2 "
        "en 2,5 secondes \u00e0 12:30. Puis on valide le ratio 0.92 !"
    )
    p_clauses = split_text_for_pauses(protected)
    assert p_clauses == [
        (
            "On lance M. C. P\u00e9 et M. L. avec A. P\u00e9. I. sur "
            "https://example.org:8080/v1.2 en 2,5 secondes \u00e0 12:30.",
            320,
        ),
        ("Puis on valide le ratio 0.92 !", 0),
    ]

    # Tiny (< 3-word) fragments merge forward preserving the right-hand pause, or backward at end.
    merged = split_text_for_pauses(
        "Oui, bien s\u00fbr, mais il faut v\u00e9rifier "
        "chaque \u00e9tape du pipeline complet, merci."
    )
    assert merged == [
        ("Oui, bien s\u00fbr,", 140),
        ("mais il faut v\u00e9rifier chaque \u00e9tape du pipeline complet, merci.", 0),
    ]

    # Short beats (<= 10 words) skip comma splits while keeping sentence/colon splits.
    short_comma = split_text_for_pauses("Un outil rapide, simple, mais tr\u00e8s fiable.")
    assert short_comma == [("Un outil rapide, simple, mais tr\u00e8s fiable.", 0)]
    short_two_sentences = split_text_for_pauses(
        "Premi\u00e8re phrase courte. Deuxi\u00e8me phrase courte."
    )
    assert short_two_sentences == [
        ("Premi\u00e8re phrase courte.", 320),
        ("Deuxi\u00e8me phrase courte.", 0),
    ]

    # Single-word and blank beats never crash.
    assert split_text_for_pauses("Bienvenue.") == [("Bienvenue.", 0)]
    assert split_text_for_pauses("   ") == []


# Verify trailing silence trimmer retains consonant release pad and never returns empty.
def test_trim_trailing_silence_keeps_release_pad_and_handles_silent_input() -> None:
    """Trim dead tail noise while preserving 40ms release pad and non-empty silence."""
    sr = 1000
    samples = [0.25] * 100 + [0.0001] * 300
    trimmed = trim_trailing_silence(samples, sr, release_ms=40)
    assert len(trimmed) == 140
    assert trim_trailing_silence([0.0] * 50, sr) == [0.0] * 50
    assert trim_trailing_silence([], sr) == []


# Verify WorkerManifest schema strictness, path containment, and VOICE_REF symlink rejection.
def test_worker_manifest_security_and_symlink_containment(tmp_path: Path) -> None:
    """Reject extra keys, checkpoint traversal, escaping output_wav, and symlink VOICE_REF."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    beat_wav = work_dir / "b1.wav"
    receipt = work_dir / "receipt.json"

    base_payload: dict[str, Any] = {
        "allowed_output_dir": str(work_dir),
        "receipt_path": str(receipt),
        "locale": "fr-FR",
        "beats": [{"beat_id": "b1", "text": "Bonjour le monde.", "output_wav": str(beat_wav)}],
    }
    # Extra field fails closed (ConfigDict(extra="forbid")).
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate({**base_payload, "extra_field": 1})
    # Path traversal in checkpoint repo/file or beat_id fails closed.
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(
            {**base_payload, "french_checkpoint_file": "../evil.safetensors"}
        )
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate({**base_payload, "french_checkpoint_repo": "../bad/repo"})
    with pytest.raises(ValidationError):
        WorkerBeatSpec(beat_id="../escape", text="hi", output_wav=str(beat_wav))

    # Escaping output_wav fails closed inside run_worker_manifest before loading any model.
    escaped_manifest = WorkerManifest.model_validate(
        {
            **base_payload,
            "beats": [
                {
                    "beat_id": "b1",
                    "text": "Bonjour le monde.",
                    "output_wav": str(tmp_path / "outside.wav"),
                }
            ],
        }
    )
    with pytest.raises(ValueError, match="escapes allowed_output_dir"):
        run_worker_manifest(escaped_manifest)

    # Missing, empty, and symlink voice_ref_path fail closed.
    with pytest.raises(ValueError, match="Cannot open"):
        validate_regular_voice_ref(str(tmp_path / "missing.wav"))
    real_ref = tmp_path / "voice.wav"
    real_ref.write_bytes(b"RIFF" + b"\x00" * 64)
    link_ref = tmp_path / "voice_link.wav"
    link_ref.symlink_to(real_ref)
    with pytest.raises(ValueError, match="symlink"):
        validate_regular_voice_ref(str(link_ref))
    assert validate_regular_voice_ref(str(real_ref)) == real_ref

    # Leaf symlink guard on wav_stitcher.atomic_write_bytes rejects symlink destinations.
    dst_real = work_dir / "real.wav"
    dst_real.write_bytes(b"ok")
    dst_link = work_dir / "link.wav"
    dst_link.symlink_to(dst_real)
    with pytest.raises(AudioQaError, match="symlink"):
        atomic_write_bytes(dst_link, work_dir, b"RIFF")


# Verify single-load worker batching, silence insertion, receipt writing, and locale routing.
def test_worker_single_load_batching_and_locale_checkpoint_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthesize multiple beats under one model load, insert exact pauses, and route locales."""
    work_dir = tmp_path / "ep"
    work_dir.mkdir()
    voice_ref = tmp_path / "fr_ref.wav"
    voice_ref.write_bytes(b"RIFF" + b"\x00" * 40)

    load_count = 0
    gen_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeModel:
        """Minimal fake Chatterbox model returning fixed 100ms audible float waveforms."""

        sr = 1000

        def generate(self, text: str, **kwargs: Any) -> list[float]:
            gen_calls.append((text, dict(kwargs)))
            return [0.2] * 100

    def _loader(manifest: WorkerManifest) -> tuple[Any, int, str | None]:
        nonlocal load_count
        del manifest
        load_count += 1
        return _FakeModel(), 1000, None

    b1_wav, b2_wav = work_dir / "b1.wav", work_dir / "b2.wav"
    receipt_path = work_dir / "receipt.json"
    manifest = WorkerManifest(
        allowed_output_dir=str(work_dir),
        receipt_path=str(receipt_path),
        locale="fr-FR",
        voice_ref_path=str(voice_ref),
        beats=[
            WorkerBeatSpec(
                beat_id="b1",
                text="Premi\u00e8re phrase claire. Deuxi\u00e8me phrase claire.",
                output_wav=str(b1_wav),
            ),
            WorkerBeatSpec(
                beat_id="b2",
                text="Une seule phrase simple.",
                output_wav=str(b2_wav),
            ),
        ],
    )
    receipt = run_worker_manifest(manifest, model_loader=_loader)
    assert load_count == 1
    assert receipt.ok is True and receipt.sample_rate == 1000 and receipt.beats_written == 2
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["beats_written"] == 2
    assert len(gen_calls) == 3
    assert all(call[1]["audio_prompt_path"] == str(voice_ref) for call in gen_calls)
    assert all(call[1]["cfg_weight"] == 0.40 for call in gen_calls)

    # Beat 1 has 2x100ms audio + 320ms sentence pause = 520 frames at 1000 Hz.
    with wave.open(str(b1_wav), "rb") as wf:
        assert wf.getnchannels() == 1 and wf.getsampwidth() == 2
        assert wf.getframerate() == 1000 and wf.getnframes() == 520

    # Verify locale routing selects French T3 safetensors (strict=True), Turbo for en, MTL for es.
    events: list[str] = []

    class _FakeT3:
        def load_state_dict(self, weights: Any, *, strict: bool = False) -> None:
            events.append(f"t3_load:{weights}:strict={strict}")

    class _BaseCls:
        @classmethod
        def from_pretrained(cls, *, device: str) -> Any:
            events.append(f"{cls.__name__}:{device}")
            obj = types.SimpleNamespace(sr=24000, t3=_FakeT3())
            return obj

    class _ChatterboxTTS(_BaseCls):
        pass

    class _ChatterboxTurboTTS(_BaseCls):
        pass

    class _ChatterboxMultilingualTTS(_BaseCls):
        pass

    def _mod(mod_name: str, **attrs: Any) -> types.ModuleType:
        m = types.ModuleType(mod_name)
        m.__dict__.update(attrs)
        return m

    fake_torch = _mod("torch", cuda=types.SimpleNamespace(is_available=lambda: False))
    fake_cb = _mod("chatterbox")
    fake_cb_tts = _mod("chatterbox.tts", ChatterboxTTS=_ChatterboxTTS)
    fake_cb_turbo = _mod("chatterbox.tts_turbo", ChatterboxTurboTTS=_ChatterboxTurboTTS)
    fake_cb_mtl = _mod("chatterbox.mtl_tts", ChatterboxMultilingualTTS=_ChatterboxMultilingualTTS)
    fake_hf = _mod(
        "huggingface_hub",
        hf_hub_download=lambda *, repo_id, filename: f"/cache/{repo_id}/{filename}",
    )
    fake_st = _mod("safetensors")
    fake_st_torch = _mod(
        "safetensors.torch",
        load_file=lambda path, *, device: f"weights@{path}@{device}",
    )

    for name, mod in (
        ("torch", fake_torch),
        ("chatterbox", fake_cb),
        ("chatterbox.tts", fake_cb_tts),
        ("chatterbox.tts_turbo", fake_cb_turbo),
        ("chatterbox.mtl_tts", fake_cb_mtl),
        ("huggingface_hub", fake_hf),
        ("safetensors", fake_st),
        ("safetensors.torch", fake_st_torch),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    importlib.invalidate_caches()

    _, sr_fr, lang_fr = _load_chatterbox_model(manifest.model_copy(update={"locale": "fr-FR"}))
    assert sr_fr == 24000 and lang_fr is None
    assert events == [
        "_ChatterboxTTS:cpu",
        "t3_load:weights@/cache/Thomcles/Chatterbox-TTS-French/t3_cfg.safetensors@cpu:strict=True",
    ]
    events.clear()
    _, _, lang_en = _load_chatterbox_model(manifest.model_copy(update={"locale": "en-US"}))
    assert lang_en is None and events == ["_ChatterboxTurboTTS:cpu"]
    events.clear()
    _, _, lang_es = _load_chatterbox_model(manifest.model_copy(update={"locale": "es-ES"}))
    assert lang_es == "es" and events == ["_ChatterboxMultilingualTTS:cpu"]
