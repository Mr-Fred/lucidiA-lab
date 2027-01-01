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


# Build a minimal valid mono PCM16 RIFF WAV payload of `duration_s` seconds.
def _make_mono_wav(duration_s: float, *, sample_rate: int = 24000) -> bytes:
    """Create valid mono 16-bit PCM RIFF WAV bytes for hermetic TTS tests."""
    import io

    nframes = max(1, round(duration_s * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * nframes)
    return buf.getvalue()


# Build a valid LocalizedScriptPack fixture for Chatterbox adapter tests.
def _make_script_pack(
    locale: str = "fr-FR",
    beats: dict[str, str] | None = None,
    glossary: tuple[Any, ...] = (),
) -> Any:
    """Construct a valid `LocalizedScriptPack` for Chatterbox unit tests."""
    from src.studio.locale_pack import LocalizedScriptPack

    return LocalizedScriptPack(
        brief_id="brief-cb-57",
        locale=locale,
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        strings={"title": "Demo"},
        narration_beats=beats
        or {
            "b1_hook": "ML et MCP sur HTTP et API.",
            "b2_body": "ADK avec LLM et SQL.",
            "b3_list": "TCP, UDP et NLP sur HTTPS.",
            "b4_outro": "Validation finale propre.",
        },
        phonetic_glossary=glossary,
        title="Demo",
        description="Test Chatterbox adapter",
        hashtags=("#AI",),
        cc_by_attribution_footer="Source: Example (CC-BY-4.0)",
    )


# Verify French acronym normalization, URL safety, glossary precedence, and English no-op.
def test_normalize_chatterbox_french_acronyms_and_glossary_precedence() -> None:
    """Normalize French ML/trailing-P acronyms only, keeping ADK/LLM/SQL and en-US intact."""
    from src.adapters.chatterbox_tts_adapter import (
        _apply_french_acronyms_after_glossary,
        normalize_chatterbox_french_acronyms,
    )
    from src.studio.locale_pack import PhoneticEntry

    fr = (
        "ML Kit utilise MCP, HTTP, HTTPS, TCP, UDP, NLP et API "
        "avec ADK, LLM, SQL, RAG, SDK, CLI, GPU, CPU sur https://api.dev/MCP/ML."
    )
    out = normalize_chatterbox_french_acronyms(fr, locale="fr-FR")
    assert "M L Kit utilise M C P\u00e9, H T T P\u00e9, H T T P\u00e9 S" in out
    assert "T C P\u00e9, U D P\u00e9, N L P\u00e9 et A P\u00e9 I" in out
    assert "ADK, LLM, SQL, RAG, SDK, CLI, GPU, CPU" in out
    assert "https://api.dev/MCP/ML." in out
    # English locale stays completely untouched.
    assert normalize_chatterbox_french_acronyms("ML MCP HTTP API", locale="en-US") == (
        "ML MCP HTTP API"
    )
    # Explicit glossary override (even verbatim MCP -> "MCP") beats default normalization.
    override = _apply_french_acronyms_after_glossary(
        "On garde MCP tel quel mais ML change.",
        (PhoneticEntry(term="MCP", display="MCP", tts_hint="MCP"),),
        locale="fr-FR",
    )
    assert override == "On garde MCP tel quel mais M L change."


# Verify single-load 4-beat batching, FFmpeg atempo=0.92 vs 1.0, env isolation, and lock order.
def test_chatterbox_adapter_batching_lock_atempo_and_env_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invoke worker once for 4 beats, honor GPU lock, pace via FFmpeg, and isolate secrets."""
    import asyncio
    from collections.abc import Mapping, Sequence

    from src.adapters.chatterbox_tts_adapter import ChatterboxTtsAdapter
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
    from src.adapters.manim_renderer_adapter import SubprocessResult
    from src.ports.studio_port import TtsPort
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    monkeypatch.setenv("HF_TOKEN", "hf_liveUnitToken999999")
    monkeypatch.setenv("HUGGINGFACE_HUB_TOKEN", "hf_hubUnitToken888888")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDoNotForwardToWorker")
    monkeypatch.delenv("LUCIDIA_CHATTERBOX_VOICE_REF", raising=False)

    recorder = GpuLockRecorder()
    gpu_lock = GpuResourceLock(tmp_path / "cb.lock", poll_interval_s=0.005, recorder=recorder)
    events: list[str] = []
    worker_calls: list[tuple[list[str], dict[str, str], Path]] = []
    ffmpeg_calls: list[tuple[list[str], dict[str, str]]] = []
    manifest_seen: list[dict[str, Any]] = []

    class _FakeRunner:
        """Fake SubprocessRunner simulating Chatterbox worker and FFmpeg atempo."""

        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del timeout_seconds, input_text
            cmd = list(argv)
            if "src.adapters._chatterbox_tts_worker" in cmd:
                # Confirm GPU lock is currently held while worker runs.
                assert gpu_lock._thread_lock.locked()
                events.append("worker_run")
                worker_calls.append((cmd, dict(env), cwd))
                m_path = Path(cmd[cmd.index("--manifest") + 1])
                data = json.loads(m_path.read_text(encoding="utf-8"))
                manifest_seen.append(data)
                for beat in data["beats"]:
                    Path(beat["output_wav"]).write_bytes(_make_mono_wav(1.0))
                Path(data["receipt_path"]).write_text(
                    json.dumps(
                        {"ok": True, "sample_rate": 24000, "beats_written": len(data["beats"])}
                    ),
                    encoding="utf-8",
                )
                # Pollute stdout with PyTorch/CUDA warning noise to prove receipt.json immunity.
                return SubprocessResult(0, 'UserWarning: cuda noisy banner\n{"ok": true}\n', "")
            if cmd[0] == "ffmpeg":
                # GPU lock must already be released before FFmpeg post-pacing runs.
                assert not gpu_lock._thread_lock.locked()
                ffmpeg_calls.append((cmd, dict(env)))
                Path(cmd[-1]).write_bytes(_make_mono_wav(1.087))
                return SubprocessResult(0, "", "")
            raise AssertionError(f"Unexpected command: {cmd}")

    ep = ModelEndpointSpec(
        provider="chatterbox",
        model_name="chatterbox-french-v1",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    adapter = ChatterboxTtsAdapter(
        subprocess_runner=_FakeRunner(),
        gpu_lock=gpu_lock,
        default_output_dir=tmp_path / "audio_out",
        atempo=0.92,
    )
    assert isinstance(adapter, TtsPort)
    pack = _make_script_pack()
    res = asyncio.run(adapter.synthesize_narration(pack, ep))

    # Single-load batching: 1 worker call for 4 beats, 4 FFmpeg atempo=0.92 calls.
    assert len(worker_calls) == 1
    assert len(ffmpeg_calls) == 4
    assert [ev.holder for ev in recorder.events] == ["chatterbox_tts"]
    assert not gpu_lock._thread_lock.locked()

    # Worker env gets HF_TOKEN but NEVER GEMINI_API_KEY; FFmpeg env NEVER gets HF_TOKEN.
    _, w_env, w_cwd = worker_calls[0]
    assert w_cwd == Path(__file__).resolve().parents[2]
    assert w_env["HF_TOKEN"] == "hf_liveUnitToken999999"
    assert "GEMINI_API_KEY" not in w_env
    for ff_cmd, ff_env in ffmpeg_calls:
        assert "-nostdin" in ff_cmd
        assert ff_cmd[ff_cmd.index("-af") + 1] == "atempo=0.92"
        assert "HF_TOKEN" not in ff_env
        assert "HUGGINGFACE_HUB_TOKEN" not in ff_env

    # Worker received normalized French acronyms while AlignmentTrack keeps clean tokens.
    beat_texts = [b["text"] for b in manifest_seen[0]["beats"]]
    assert beat_texts[0] == "M L et M C P\u00e9 sur H T T P\u00e9 et A P\u00e9 I."
    assert beat_texts[1] == "ADK avec LLM et SQL."
    align_words = [w.word for w in res.alignment.words]
    assert "ML" in align_words and "MCP" in align_words
    assert [s.beat_id for s in res.alignment.beat_spans] == [
        "b1_hook",
        "b2_body",
        "b3_list",
        "b4_outro",
    ]
    # 4 * 1.087 + 3 * 0.45 + 0.40 = 6.098s (exact alignment against paced WAVs).
    assert res.alignment.total_duration_seconds == pytest.approx(6.098, abs=0.01)

    # atempo=1.0 bypasses FFmpeg completely.
    ffmpeg_calls.clear()
    adapter_1x = ChatterboxTtsAdapter(
        subprocess_runner=_FakeRunner(),
        gpu_lock=gpu_lock,
        default_output_dir=tmp_path / "audio_1x",
        atempo=1.0,
    )
    res_1x = asyncio.run(adapter_1x.synthesize_narration(pack, ep))
    assert ffmpeg_calls == []
    assert res_1x.alignment.total_duration_seconds == pytest.approx(5.75, abs=0.01)


# Verify secret scrubbing on worker failure, lock release on error, and invalid VOICE_REF/config.
def test_chatterbox_failure_scrubbing_lock_release_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scrub HF secrets on crash, release GPU lock, reject bad VOICE_REF & out-of-range params."""
    import asyncio
    from collections.abc import Mapping, Sequence

    from src.adapters.chatterbox_tts_adapter import (
        CHATTERBOX_PASSTHROUGH_ENV_KEYS,
        ChatterboxTtsAdapter,
        is_chatterbox_runtime_available,
        resolve_tts_provider,
    )
    from src.adapters.gpu_resource_lock import GpuLockRecorder, GpuResourceLock
    from src.adapters.manim_renderer_adapter import (
        DefaultSubprocessRunner,
        SubprocessResult,
        _validate_subprocess_args,
        build_scrubbed_env,
    )
    from src.studio.exceptions import ModelRoutingError, RenderError
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    monkeypatch.setenv("HF_TOKEN", "hf_secretToken123456")
    monkeypatch.setenv("HUGGINGFACE_HUB_TOKEN", "hubSecretToken987654")
    rec = GpuLockRecorder()
    lock = GpuResourceLock(tmp_path / "fail.lock", poll_interval_s=0.005, recorder=rec)
    calls = 0

    class _FailingRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            nonlocal calls
            del argv, cwd, env, timeout_seconds, input_text
            calls += 1
            return SubprocessResult(
                1,
                "stdout leak Bearer liveBearerTok123",
                "RuntimeError with hf_secretToken123456 and hubSecretToken987654",
            )

    ep = ModelEndpointSpec(
        provider="chatterbox",
        model_name="chatterbox-french-v1",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    pack = _make_script_pack()

    # 1. Missing or symlink VOICE_REF fails closed BEFORE acquiring GPU lock or launching worker.
    bad_missing = ChatterboxTtsAdapter(
        subprocess_runner=_FailingRunner(),
        gpu_lock=lock,
        voice_ref_path=tmp_path / "does_not_exist.wav",
    )
    with pytest.raises(AudioQaError, match="VOICE_REF"):
        asyncio.run(bad_missing.synthesize_narration(pack, ep))
    assert calls == 0 and len(list(rec.events)) == 0

    real_wav = tmp_path / "real_ref.wav"
    real_wav.write_bytes(_make_mono_wav(0.5))
    sym_wav = tmp_path / "sym_ref.wav"
    sym_wav.symlink_to(real_wav)
    bad_sym = ChatterboxTtsAdapter(
        subprocess_runner=_FailingRunner(),
        gpu_lock=lock,
        voice_ref_path=sym_wav,
    )
    with pytest.raises(AudioQaError, match="symlink"):
        asyncio.run(bad_sym.synthesize_narration(pack, ep))
    assert calls == 0 and len(list(rec.events)) == 0

    # 2. Worker failure redacts all secrets across stdout/stderr and always releases GPU lock.
    monkeypatch.delenv("LUCIDIA_CHATTERBOX_VOICE_REF", raising=False)
    failing = ChatterboxTtsAdapter(subprocess_runner=_FailingRunner(), gpu_lock=lock)
    with pytest.raises(AudioQaError) as exc_info:
        asyncio.run(failing.synthesize_narration(pack, ep))
    msg = str(exc_info.value)
    assert "hf_secretToken123456" not in msg
    assert "hubSecretToken987654" not in msg
    assert "liveBearerTok123" not in msg
    assert "[REDACTED]" in msg
    assert [ev.holder for ev in rec.events] == ["chatterbox_tts"]
    assert not lock._thread_lock.locked()

    # 3. Parameter bounds, resolve_tts_provider, availability probe, and env allowlist isolation.
    with pytest.raises(AudioQaError):
        ChatterboxTtsAdapter(atempo=0.5)
    with pytest.raises(AudioQaError):
        ChatterboxTtsAdapter(atempo=1.5)
    with pytest.raises(AudioQaError):
        ChatterboxTtsAdapter(cfg_weight=float("nan"))
    with pytest.raises(AudioQaError):
        ChatterboxTtsAdapter(timeout_seconds=601.0)
    assert resolve_tts_provider(None, env={}) == "auto"
    assert resolve_tts_provider(None, env={"LUCIDIA_TTS_PROVIDER": "chatterbox"}) == "chatterbox"
    assert resolve_tts_provider("piper", env={"LUCIDIA_TTS_PROVIDER": "chatterbox"}) == "piper"
    with pytest.raises(ModelRoutingError):
        resolve_tts_provider("legacy_tts", env={})
    assert (
        is_chatterbox_runtime_available(spec_finder=lambda _: None, gpu_probe=lambda: True) is False
    )
    assert (
        is_chatterbox_runtime_available(spec_finder=lambda _: object(), gpu_probe=lambda: False)
        is False
    )
    assert (
        is_chatterbox_runtime_available(spec_finder=lambda _: object(), gpu_probe=lambda: True)
        is True
    )

    # Default runner forbids HF_TOKEN; Chatterbox allowlist permits it up to 600s.
    with pytest.raises(RenderError, match="Unscrubbed"):
        _validate_subprocess_args(["ffmpeg"], {**build_scrubbed_env(), "HF_TOKEN": "hf_x"}, 30.0)
    assert isinstance(
        DefaultSubprocessRunner(
            allowed_env_keys=CHATTERBOX_PASSTHROUGH_ENV_KEYS, max_timeout_seconds=600.0
        ),
        DefaultSubprocessRunner,
    )
    _validate_subprocess_args(
        ["python", "-m", "worker"],
        {**build_scrubbed_env(), "HF_TOKEN": "hf_x"},
        600.0,
        allowed_env_keys=CHATTERBOX_PASSTHROUGH_ENV_KEYS,
        max_timeout_override=600.0,
    )


# PR #57 ratchet: confirm legacy TTS adapter, extra, and references stay fully removed.
def test_pr57_zero_legacy_tts_references_remain() -> None:
    """Verify legacy TTS adapter is deleted and zero stray references remain in code/notebooks."""
    repo_root = Path(__file__).resolve().parents[2]
    legacy = "kok" + "oro"
    assert not (repo_root / "src" / "adapters" / f"{legacy}_tts_adapter.py").exists()
    bad: list[str] = []
    for base in ("src", "scripts", "notebooks"):
        for cand in sorted((repo_root / base).rglob("*")):
            if (
                cand.is_file()
                and cand.suffix in {".py", ".ipynb", ".md"}
                and legacy in cand.read_text(encoding="utf-8").lower()
            ):
                bad.append(str(cand.relative_to(repo_root)))
    for root_file in ("pyproject.toml", "lucidia_tool.py"):
        if legacy in (repo_root / root_file).read_text(encoding="utf-8").lower():
            bad.append(root_file)
    assert bad == [], f"Leftover legacy TTS references found: {bad}"


# PR #57 ZTV ratchets: M2 acronyms, L4 URLs, M3 ancestor symlinks, M4 O(N), M6 en-US.
def test_pr57_ztv_ratchet_acronyms_ancestor_symlink_perf_and_english_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard against M2-M6 and L1/L2/L4/L5 regressions deterministically."""
    import asyncio
    import time
    from collections.abc import Mapping, Sequence

    from src.adapters.chatterbox_tts_adapter import (
        ChatterboxTtsAdapter,
        normalize_chatterbox_french_acronyms,
        scrub_chatterbox_error,
    )
    from src.adapters.manim_renderer_adapter import SubprocessResult
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    # M2 + L4: Spaced acronyms and URLs never swallow sentence-ending periods or next capitals.
    assert split_text_for_pauses("On lance M. C. Pé. Ensuite on continue la démonstration.") == [
        ("On lance M. C. Pé.", 320),
        ("Ensuite on continue la démonstration.", 0),
    ]
    assert split_text_for_pauses("On lance A. Pé. I. Puis on valide tout ensemble ici.") == [
        ("On lance A. Pé. I.", 320),
        ("Puis on valide tout ensemble ici.", 0),
    ]
    assert split_text_for_pauses("M. L. Aujourd'hui on lance le pipeline complet pour tester.") == [
        ("M. L. Aujourd'hui on lance le pipeline complet pour tester.", 0),
    ]
    assert split_text_for_pauses(
        "Consultez le guide https://example.org/a. Ensuite on continue la suite."
    ) == [
        ("Consultez le guide https://example.org/a.", 320),
        ("Ensuite on continue la suite.", 0),
    ]

    # M3: Ancestor symlink directory is rejected fail-closed by validate_regular_voice_ref.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real_file = real_dir / "voice.wav"
    real_file.write_bytes(_make_mono_wav(0.2))
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        validate_regular_voice_ref(str(link_dir / "voice.wav"))

    # M4: Fragment merging scales linearly O(N) on pathological short-clause inputs.
    t0 = time.monotonic()
    res_big = split_text_for_pauses("a" + " .)" * 2000 + "b")
    assert len(res_big) >= 1
    assert (time.monotonic() - t0) < 0.25

    # L1, L2, L5: Eager pause bounds, secret= scrubbing, and ellipsis collapse.
    with pytest.raises(AudioQaError, match="pause_colon_ms"):
        ChatterboxTtsAdapter(pause_colon_ms=True)
    with pytest.raises(AudioQaError, match="pause_sentence_ms"):
        ChatterboxTtsAdapter(pause_sentence_ms=-1)
    assert "topsecret99" not in scrub_chatterbox_error("err secret=topsecret99")
    assert normalize_chatterbox_french_acronyms("API... puis fin.", locale="fr-FR") == (
        "A Pé I... puis fin."
    )

    # M6: en-US worker_text applies normalize_tts_technical_tokens matching AlignmentTrack.words.
    monkeypatch.delenv("LUCIDIA_CHATTERBOX_VOICE_REF", raising=False)
    captured_worker_text: list[str] = []

    class _EnRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del cwd, env, timeout_seconds, input_text
            cmd = list(argv)
            m_path = Path(cmd[cmd.index("--manifest") + 1])
            data = json.loads(m_path.read_text(encoding="utf-8"))
            for beat in data["beats"]:
                captured_worker_text.append(beat["text"])
                Path(beat["output_wav"]).write_bytes(_make_mono_wav(0.5))
            Path(data["receipt_path"]).write_text(
                json.dumps({"ok": True, "sample_rate": 24000, "beats_written": len(data["beats"])}),
                encoding="utf-8",
            )
            return SubprocessResult(0, "", "")

    en_pack = _make_script_pack(
        locale="en-US",
        beats={"b1": "GLM-5.3 runs on 2xPP8 GPUs."},
    )
    en_ep = ModelEndpointSpec(
        provider="chatterbox",
        model_name="chatterbox-french-v1",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    en_adapter = ChatterboxTtsAdapter(
        subprocess_runner=_EnRunner(),
        default_output_dir=tmp_path / "en_out",
        atempo=1.0,
    )
    en_res = asyncio.run(en_adapter.synthesize_narration(en_pack, en_ep))
    expected_en = "GLM-5 point 3 runs on 2 times PP8 GPUs."
    assert captured_worker_text == [expected_en]
    assert " ".join(w.word for w in en_res.alignment.words) == expected_en


# Verify live-T4 ratchets: LD_LIBRARY_PATH/HOME pass-through, perth shim, and tail error scrub.
def test_pr57_live_t4_ratchets_env_passthrough_perth_shim_and_tail_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard live-T4 operational invariants: CUDA/cache env, perth shim, and tail tracebacks."""
    import asyncio
    from collections.abc import Mapping, Sequence

    from src.adapters.chatterbox_tts_adapter import (
        ChatterboxTtsAdapter,
        scrub_chatterbox_error,
    )
    from src.adapters.manim_renderer_adapter import SubprocessResult
    from src.studio.model_routing import ModelEndpointSpec, ModelTier

    # 1. Worker receives LD_LIBRARY_PATH and HOME (for Colab CUDA & HF cache); FFmpeg does not.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/lib64-nvidia")
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.delenv("LUCIDIA_CHATTERBOX_VOICE_REF", raising=False)
    seen_worker_env: dict[str, str] = {}
    seen_ffmpeg_env: dict[str, str] = {}

    class _EnvProbeRunner:
        async def run(
            self,
            argv: Sequence[str],
            *,
            cwd: Path,
            env: Mapping[str, str],
            timeout_seconds: float,
            input_text: str | None = None,
        ) -> SubprocessResult:
            del cwd, timeout_seconds, input_text
            cmd = list(argv)
            if "src.adapters._chatterbox_tts_worker" in cmd:
                seen_worker_env.update(env)
                m_path = Path(cmd[cmd.index("--manifest") + 1])
                data = json.loads(m_path.read_text(encoding="utf-8"))
                for beat in data["beats"]:
                    Path(beat["output_wav"]).write_bytes(_make_mono_wav(0.5))
                Path(data["receipt_path"]).write_text(
                    json.dumps(
                        {"ok": True, "sample_rate": 24000, "beats_written": len(data["beats"])}
                    ),
                    encoding="utf-8",
                )
                return SubprocessResult(0, "", "")
            if cmd[0] == "ffmpeg":
                seen_ffmpeg_env.update(env)
                Path(cmd[-1]).write_bytes(_make_mono_wav(0.54))
                return SubprocessResult(0, "", "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

    ep = ModelEndpointSpec(
        provider="chatterbox",
        model_name="chatterbox-french-v1",
        tier=ModelTier.TTS_NARRATION,
        zero_cost_local=True,
    )
    adapter = ChatterboxTtsAdapter(
        subprocess_runner=_EnvProbeRunner(),
        default_output_dir=tmp_path / "env_out",
        atempo=0.92,
    )
    asyncio.run(adapter.synthesize_narration(_make_script_pack(beats={"b1": "Bonjour."}), ep))
    assert seen_worker_env["LD_LIBRARY_PATH"] == "/usr/lib64-nvidia"
    assert seen_worker_env["HOME"] == "/root"
    assert "LD_LIBRARY_PATH" not in seen_ffmpeg_env
    assert "HOME" not in seen_ffmpeg_env

    # 2. _load_chatterbox_model shims perth.PerthImplicitWatermarker -> DummyWatermarker when None.
    class _DummyWM:
        pass

    fake_perth = types.ModuleType("perth")
    fake_perth.__dict__["PerthImplicitWatermarker"] = None
    fake_perth.__dict__["DummyWatermarker"] = _DummyWM
    fake_torch = types.ModuleType("torch")
    fake_torch.__dict__["cuda"] = types.SimpleNamespace(is_available=lambda: False)

    class _FakeT3:
        def load_state_dict(self, weights: Any, *, strict: bool = False) -> None:
            del weights, strict

    class _FakeCB:
        @classmethod
        def from_pretrained(cls, *, device: str) -> Any:
            del device
            # Mirror ChatterboxTTS.__init__ instantiating PerthImplicitWatermarker().
            assert fake_perth.__dict__["PerthImplicitWatermarker"] is _DummyWM
            return types.SimpleNamespace(sr=24000, t3=_FakeT3())

    fake_cb = types.ModuleType("chatterbox")
    fake_cb_tts = types.ModuleType("chatterbox.tts")
    fake_cb_tts.__dict__["ChatterboxTTS"] = _FakeCB
    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.__dict__["hf_hub_download"] = lambda *, repo_id, filename: f"/c/{repo_id}/{filename}"
    fake_st = types.ModuleType("safetensors")
    fake_st_torch = types.ModuleType("safetensors.torch")
    fake_st_torch.__dict__["load_file"] = lambda path, *, device: {"w": 1}

    for mod_name, mod_obj in (
        ("perth", fake_perth),
        ("torch", fake_torch),
        ("chatterbox", fake_cb),
        ("chatterbox.tts", fake_cb_tts),
        ("huggingface_hub", fake_hf),
        ("safetensors", fake_st),
        ("safetensors.torch", fake_st_torch),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)
    importlib.invalidate_caches()

    work_dir = tmp_path / "perth_work"
    work_dir.mkdir()
    manifest = WorkerManifest(
        allowed_output_dir=str(work_dir),
        receipt_path=str(work_dir / "receipt.json"),
        locale="fr-FR",
        beats=[WorkerBeatSpec(beat_id="b1", text="Test.", output_wav=str(work_dir / "b1.wav"))],
    )
    _, sr_loaded, _ = _load_chatterbox_model(manifest)
    assert sr_loaded == 24000
    assert fake_perth.__dict__["PerthImplicitWatermarker"] is _DummyWM

    # 3. scrub_chatterbox_error preserves traceback tail while scrubbing tokens.
    noisy = ("FutureWarning: loud deprecation banner\n" * 80) + (
        "RuntimeError: real root cause with hf_secretTail999999"
    )
    scrubbed = scrub_chatterbox_error(noisy, secrets=("hf_secretTail999999",), max_chars=120)
    assert scrubbed.startswith("...")
    assert len(scrubbed) == 120
    assert "RuntimeError: real root cause" in scrubbed
    assert "hf_secretTail999999" not in scrubbed
    assert scrub_chatterbox_error("Error: 1234567890", max_chars=0) == ""
    assert scrub_chatterbox_error("Error: 1234567890", max_chars=-5) == ""
    assert scrub_chatterbox_error("abcdef", max_chars=3) == "def"
    assert scrub_chatterbox_error("abcdef", max_chars=4) == "...f"

    # 4. DefaultSubprocessRunner rejects LD_LIBRARY_PATH/HOME unless Chatterbox allowlist used.
    from src.adapters.chatterbox_tts_adapter import CHATTERBOX_PASSTHROUGH_ENV_KEYS
    from src.adapters.manim_renderer_adapter import _validate_subprocess_args, build_scrubbed_env
    from src.studio.exceptions import RenderError

    gpu_env = {**build_scrubbed_env(), "LD_LIBRARY_PATH": "/usr/lib64-nvidia", "HOME": "/root"}
    with pytest.raises(RenderError, match="Unscrubbed"):
        _validate_subprocess_args(["ffmpeg"], gpu_env, 30.0)
    _validate_subprocess_args(
        ["python", "-m", "worker"],
        gpu_env,
        600.0,
        allowed_env_keys=CHATTERBOX_PASSTHROUGH_ENV_KEYS,
        max_timeout_override=600.0,
    )
