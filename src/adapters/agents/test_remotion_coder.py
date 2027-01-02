"""Co-located hermetic tests for the isolated `remotion_coder` agent slice.

Covers fenced TSX extraction, static-guard and Remotion linter repair contracts,
prompt payload hygiene, bounded in-loop self-repair and escalation handling,
skill/kit drift guards, deterministic `StudioLlmAdapter` routing, and full ADK
Stage A -> HITL Gate 2 -> Stage B -> Stage C E2E dry-runs (`16:9` multi-locale
and `9:16` Shorts) with real sockets blocked.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS
from src.adapters.agent_runtime import (
    ChatMessage,
    ChatResponse,
    StopReason,
    ToolCallRequest,
    ToolDeclaration,
)
from src.adapters.agents import AgentRunContext
from src.adapters.agents.remotion_coder import run_remotion_coder
from src.adapters.agents.remotion_coder.schemas import (
    build_remotion_coder_prompt,
    cap_repair_feedback,
)
from src.adapters.agents.remotion_coder.tools import check_remotion_source, extract_tsx_block
from src.adapters.fakes.fake_studio_ports import (
    FakeArtifactStorePort,
    FakeAudioTranscriptionPort,
    FakeTtsPort,
)
from src.adapters.manim_renderer_adapter import SubprocessResult
from src.adapters.remotion_renderer_adapter import RemotionRendererAdapter
from src.adapters.studio_llm_adapter import StudioLlmAdapter
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import AudioTranscriptionResult, TtsSynthesisResult
from src.studio import (
    AlignmentTrack,
    AspectProfile,
    LocalizedScriptPack,
    NodeRole,
    StudioGraphOrchestrator,
    StudioGraphStatus,
    VisualStyle,
    WordTiming,
    get_model_routing_profile,
)
from src.studio.exceptions import HumanEscalationError, StaticGuardError
from src.studio.models import BeatSpan, SceneBeatSpec, SceneBlueprint
from src.studio.remotion_linter import REMOTION_KIT_EXPORTS

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

# Valid clean-room two-beat TSX fixture passing static_guard and remotion_linter.
_VALID_TWO_BEAT_TSX = (
    "import React from 'react';\n"
    "import { Sequence, useCurrentFrame } from 'remotion';\n"
    "import {\n"
    "  FeatureGrid,\n"
    "  HeroCallout,\n"
    "  StageFrame,\n"
    "  createBeatClock,\n"
    "  createStringLookup,\n"
    "  resolvePalette,\n"
    "} from './kit';\n"
    "import type { SceneInputProps } from './kit';\n\n"
    "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
    "  const frame = useCurrentFrame();\n"
    "  const palette = resolvePalette(props.palette);\n"
    "  const clock = createBeatClock(props.alignment, props.fps);\n"
    "  const t = createStringLookup(props.strings);\n"
    "  const progress = clock.progressAtFrame(frame);\n"
    "  const b1 = clock.beatWindow('b1_intro_hook');\n"
    "  const b2 = clock.beatWindow('b2_flow');\n"
    "  return (\n"
    "    <>\n"
    "      <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
    "        <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
    "direction={props.direction} fontFamily={props.fontFamily} progress={progress} "
    "attributionFooter={props.attributionFooter} beatDurationInFrames={b1.durationInFrames}>\n"
    "          <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
    "icon='cpu' title={t('b1_title')} subtitle={t('b1_sub')} />\n"
    "        </StageFrame>\n"
    "      </Sequence>\n"
    "      <Sequence from={b2.from} durationInFrames={b2.durationInFrames}>\n"
    "        <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
    "direction={props.direction} fontFamily={props.fontFamily} header={t('b2_hdr')} "
    "progress={progress} attributionFooter={props.attributionFooter} "
    "beatDurationInFrames={b2.durationInFrames}>\n"
    "          <FeatureGrid palette={palette} aspectProfile={props.aspectProfile} "
    "cueFrames={[0, clock.wordFrameInBeat('b2_flow', 'step')]} "
    "cards={[{ title: t('b2_n1'), body: t('b2_b1'), icon: 'layers' }, "
    "{ title: t('b2_n2'), body: t('b2_b2'), icon: 'check' }]} />\n"
    "        </StageFrame>\n"
    "      </Sequence>\n"
    "    </>\n"
    "  );\n"
    "};\n"
)


# Allow only local self-pipe socketpairs and fail closed on any real outbound socket.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block outbound sockets while allowing `asyncio` event-loop self-pipes."""
    in_self_pipe = False

    # Guard socketpair creation so POSIX tests only permit AF_UNIX event-loop pipes.
    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs required by `asyncio`."""
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        # Allow loopback families on Windows and AF_UNIX only on POSIX platforms.
        if sys.platform == "win32":
            allowed: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed.add(af_unix)
            if args and args[0] not in allowed:
                raise AssertionError("Non-loopback socketpair forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            raise AssertionError("Non-AF_UNIX socketpair forbidden in hermetic tests.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

    # Reject real network sockets created outside the guarded self-pipe scope.
    class _GuardedSocket(_ORIG_SOCKET):
        """Socket subclass blocking direct construction outside event-loop `socketpair`."""

        def __new__(
            cls,
            family: int = socket.AF_INET,
            type_: int = socket.SOCK_STREAM,
            proto: int = 0,
            fileno: int | None = None,
        ) -> _GuardedSocket:
            """Allocate a socket strictly while `_guarded_socketpair` is active.

            Args:
                family: Socket address family.
                type_: Socket type constant.
                proto: Protocol number.
                fileno: Optional pre-existing file descriptor from `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Allow socket allocation solely inside `_guarded_socketpair`.
            if (
                sys.platform == "win32"
                and in_self_pipe
                and family in {socket.AF_INET, socket.AF_INET6}
            ):
                return super().__new__(cls)
            if (
                sys.platform != "win32"
                and in_self_pipe
                and family == getattr(socket, "AF_UNIX", None)
                and fileno is not None
            ):
                return super().__new__(cls)
            raise AssertionError("Real socket creation forbidden in hermetic tests.")

    # Fail closed on outbound TCP/UDP connects while allowing asyncio self-pipe loopback.
    def _blocked_connect(*args: Any, **kwargs: Any) -> None:
        """Allow internal asyncio self-pipe connects while rejecting outbound connections."""
        if in_self_pipe:
            _ORIG_CONNECT(*args, **kwargs)
            return
        raise AssertionError("Real socket connect forbidden in hermetic tests.")

    # Patch connect on the saved original socket class before replacing socket.socket.
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)


# Minimal valid PNG header bytes accepted by vision_critic PNG guard.
def _make_png_bytes() -> bytes:
    """Return minimal valid PNG magic + IHDR bytes for fake contact sheets."""
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
    )


# Build clean-room SynthesisBrief fixture for Remotion unit and E2E tests.
def _make_brief(
    *,
    target_locales: tuple[str, ...] = ("fr-FR", "en-US"),
    target_format: VideoFormat = VideoFormat.DUAL_FUNNEL,
) -> SynthesisBrief:
    """Create a validated immutable `SynthesisBrief` fixture."""
    item = ContentItem(
        item_id="item-rc-1",
        source_id="src-rc",
        canonical_url="https://example.org/motion-guide",
        source_locale="en-US",
        title="Modular System Pipelines",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="d" * 64,
        simhash_64="0" * 16,
        attribution_text="Open Guide (CC-BY-4.0)",
        discovered_at="2026-12-24T00:00:00Z",
        updated_at="2026-12-24T00:00:00Z",
    )
    ev = TriageEvaluation(
        eval_id="eval-rc-1",
        item_id="item-rc-1",
        revision_id="rev-rc-1",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=88,
            visual_explainability=92,
            learner_relevance=86,
            language_gap=84,
            hook_strength=90,
        ),
        weighted_score=88.0,
        recommended_format=target_format,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={loc: "Clear visual pipeline." for loc in target_locales},
        rationale="Ideal motion-graphics explainer.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-24T00:00:00Z",
    )
    # Omit preserved tech terms so fake localization passes without X1000X masking.
    return build_synthesis_brief(
        brief_id="brief-rc-1",
        primary_item=item,
        evaluation=ev,
        clustered_items=(),
        target_locales=target_locales,
        target_format=target_format,
        merged_source_markdown="Step one prepares data, step two validates outputs.",
        preserved_tech_terms=(),
    )


# Build consistent Remotion blueprint, localized pack, and monotonic alignment track.
def _make_scene_fixtures(
    *,
    visual_style: VisualStyle = VisualStyle.REMOTION_MOTION,
    aspect: AspectProfile = AspectProfile.LANDSCAPE_16X9,
    locale: str = "fr-FR",
) -> tuple[SceneBlueprint, LocalizedScriptPack, AlignmentTrack]:
    """Create matching blueprint, script pack, and alignment fixtures."""
    prof = resolve_locale_font_profile(locale)
    # Construct a valid two-beat storyboard matching `_VALID_TWO_BEAT_TSX` keys.
    bp = SceneBlueprint(
        brief_id="brief-rc-1",
        scene_id="rc-scene-01",
        visual_style=visual_style,
        aspect_profile=aspect,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("b1_title", "b1_sub"),
                visual_intent="Hero opening callout",
                visual_archetype="callout",
                camera_action="focus_zoom",
            ),
            SceneBeatSpec(
                beat_id="b2_flow",
                string_keys=("b2_hdr", "b2_n1", "b2_b1", "b2_n2", "b2_b2"),
                visual_intent="Two-step card flow",
                visual_archetype="cards",
                camera_action="step_reveal",
            ),
        ),
        target_duration_seconds=6.0,
    )
    # Seed localized UI strings and matching narration text for both beats.
    pack = LocalizedScriptPack(
        brief_id="brief-rc-1",
        locale=prof.locale,
        script_direction=prof.direction,
        font_family=prof.font_family,
        code_font_family=prof.code_font_family,
        visual_qa_supported=prof.visual_qa_supported,
        strings={
            "b1_title": "Pipeline clair",
            "b1_sub": "Deux etapes simples",
            "b2_hdr": "Flux principal",
            "b2_n1": "Preparation",
            "b2_b1": "Structure nette",
            "b2_n2": "Validation",
            "b2_b2": "Sortie verifiee",
        },
        narration_beats={
            "b1_intro_hook": "Voici un pipeline clair.",
            "b2_flow": "First step validates data.",
        },
        phonetic_glossary=(),
        title="Pipeline clair",
        description="Motion explainer.",
        hashtags=("#LucidiaLab",),
        cc_by_attribution_footer="Open Guide (CC-BY-4.0)",
    )
    # Provide monotonic word timings and beat spans aligned with the 6.0s duration.
    track = AlignmentTrack(
        locale=prof.locale,
        words=(
            WordTiming(word="Voici", start=0.0, end=0.5),
            WordTiming(word="pipeline", start=0.5, end=1.0),
            WordTiming(word="First", start=3.0, end=3.5),
            WordTiming(word="step", start=3.5, end=4.0),
        ),
        total_duration_seconds=6.0,
        beat_spans=(
            BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=3.0),
            BeatSpan(beat_id="b2_flow", start_seconds=3.0, end_seconds=6.0),
        ),
    )
    return bp, pack, track


# Minimal scripted multi-turn chat transport returning queued ChatResponse items.
class _ScriptedTransport:
    """FIFO scripted `StudioChatTransport` recording system prompts and calls."""

    def __init__(self, responses: Sequence[ChatResponse]) -> None:
        """Store queued responses and initialize prompt capture log."""
        self._queue = list(responses)
        self.system_prompts: list[str] = []
        self.user_prompts: list[str] = []

    # Capture system/user turns so routing tests can verify which prompt executed.
    async def chat(
        self,
        *,
        endpoint: Any,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Record prompt roles and pop the next scripted response."""
        del endpoint, tools, json_mode, think, thinking_token_budget
        sys_txt = next((m.content for m in messages if m.role == "system"), "")
        usr_txt = next((m.content for m in messages if m.role == "user"), "")
        self.system_prompts.append(sys_txt)
        self.user_prompts.append(usr_txt)
        # Fail immediately if an unexpected extra LLM turn is requested.
        assert self._queue, "Unexpected extra LLM call in _ScriptedTransport."
        return self._queue.pop(0)


# Fake subprocess runner simulating Remotion, FFprobe, and FFmpeg for ADK E2E runs.
class _FakeRemotionPipelineRunner:
    """Hermetic `SubprocessRunner` recording `input_props.json` and emitting valid artifacts."""

    def __init__(self) -> None:
        """Initialize recorded locales and raw subprocess invocation log."""
        self.locales_rendered: list[str] = []
        self.aspect_profiles_rendered: list[str] = []
        self.calls: list[list[str]] = []

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        input_text: str | None = None,
    ) -> SubprocessResult:
        """Simulate Remotion render, FFprobe duration, mux, and contact sheet generation."""
        del cwd, env, timeout_seconds, input_text
        cmd = list(argv)
        self.calls.append(cmd)
        # Simulate Remotion render, ffprobe, rawvideo contact sheet, and final mux.
        is_remotion = (
            any("remotion" in Path(a).name.lower() for a in cmd[:3]) and "render" in cmd[1:4]
        )
        if is_remotion:
            # Capture locale and aspect from staged input_props.json to verify reuse.
            props_arg = next(a for a in cmd if a.startswith("--props="))
            props_data = json.loads(Path(props_arg.split("=", 1)[1]).read_text(encoding="utf-8"))
            self.locales_rendered.append(str(props_data["locale"]))
            self.aspect_profiles_rendered.append(str(props_data["aspectProfile"]))
            out_mp4 = Path(cmd[cmd.index("render") + 3])
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_mp4.write_bytes(b"fake-raw-remotion-mp4")
            return SubprocessResult(0, "ok", "")
        exe = Path(cmd[0]).name
        # Return matching 6.0s duration from ffprobe so tpad calculation stays deterministic.
        if "ffprobe" in exe:
            return SubprocessResult(0, "6.0\n", "")
        if "ffmpeg" in exe and "rawvideo" in cmd:
            # Emit PNG header bytes plus centered non-blank grayscale frames passing Gate A.
            sheet_png = next(Path(a) for a in cmd if a.endswith(".png"))
            sheet_png.parent.mkdir(parents=True, exist_ok=True)
            sheet_png.write_bytes(_make_png_bytes())
            gray_path = Path(cmd[cmd.index("rawvideo") + 1])
            scale_tok = next(tok for tok in cmd if "scale=" in tok and "format=gray" in tok)
            dims = scale_tok.split("scale=")[1].split(",")[0].split(":")
            w, h = int(dims[0]), int(dims[1])
            # Draw distinct centered animated rectangles so Gate A sees motion and safe margins.
            frames_bytes = bytearray()
            for f_idx in range(4):
                frame_buf = bytearray(w * h)
                pad_x = max(1, w // 4 - f_idx)
                pad_y = max(1, h // 4 - f_idx)
                luma = 160 + f_idx * 25
                for y in range(pad_y, h - pad_y):
                    for x in range(pad_x, w - pad_x):
                        frame_buf[y * w + x] = luma
                frames_bytes.extend(frame_buf)
            gray_path.write_bytes(bytes(frames_bytes))
            return SubprocessResult(0, "", "")
        if "ffmpeg" in exe:
            # Write stub muxed MP4 file when finalization invokes FFmpeg mux.
            out_path = Path(cmd[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"fake-final-muxed-mp4")
            return SubprocessResult(0, "", "")
        return SubprocessResult(0, "", "")


# 1. Verify fenced TSX extraction ranks complete GeneratedScene exports highest.
def test_extract_tsx_block_ranking_and_fallbacks() -> None:
    """Confirm `extract_tsx_block` handles fences, ranking, EOF, raw imports, and prose."""
    # Verify fence ranking selects the exported GeneratedScene block over short snippets.
    mixed = (
        "Here is a snippet:\n```ts\nconst x = 1;\n```\n"
        "Full scene:\n```tsx\nexport const GeneratedScene = () => null;\n```\n"
    )
    assert extract_tsx_block(mixed) == "export const GeneratedScene = () => null;"
    # Unclosed EOF jsx fence, raw ESM import fallback, and prose-only rejection.
    assert extract_tsx_block("```jsx\nexport const GeneratedScene = () => <div/>;") is not None
    assert extract_tsx_block("import React from 'react';\nexport default 1;") is not None
    assert extract_tsx_block("No code block here, just prose.") is None


# 2. Verify check_remotion_source enforces security guards, exports, keys, prose, icons, R3.
def test_check_remotion_source_accepts_clean_and_flags_defects() -> None:
    """Verify clean TSX passes and every security/lint defect returns structured hints."""
    allowed = ("b1_title", "b1_sub", "b2_hdr", "b2_n1", "b2_b1", "b2_n2", "b2_b2")
    # Clean two-beat fixture must satisfy both static_guard and remotion_linter.
    assert check_remotion_source(_VALID_TWO_BEAT_TSX, allowed) == {"ok": True}

    # Exercise static-guard bans (fetch, disallowed/namespace/media/kit imports) and lint rules.
    cases: list[tuple[str, str, str]] = [
        ("   ", "STATIC_GUARD_FAILED", "empty"),
        (
            "import { useCurrentFrame } from 'remotion';\nfetch('https://x');\n",
            "STATIC_GUARD_FAILED",
            "forbidden",
        ),
        (
            "import { renderMedia } from '@remotion/renderer';\n",
            "STATIC_GUARD_FAILED",
            "@remotion/renderer",
        ),
        (
            "import * as R from 'remotion';\nexport const GeneratedScene = () => null;\n",
            "STATIC_GUARD_FAILED",
            "Namespace",
        ),
        (
            "import { Video } from 'remotion';\nexport const GeneratedScene = () => null;\n",
            "STATIC_GUARD_FAILED",
            "Video",
        ),
        (
            "import { MissingWidget, StageFrame } from './kit';\n"
            "export const GeneratedScene = () => <StageFrame/>;\n",
            "STATIC_GUARD_FAILED",
            "Unknown kit export",
        ),
        (
            "import React from 'react';\nimport { HeroCallout } from './kit';\n"
            "export const GeneratedScene = () => <HeroCallout title={t('wrong_key')} />;\n",
            "LINT_FAILED",
            "Bad key",
        ),
        (
            "import React from 'react';\nimport { HeroCallout } from './kit';\n"
            "export const GeneratedScene = () => <HeroCallout title='Hardcoded Title' />;\n",
            "LINT_FAILED",
            "Hardcoded UI string",
        ),
        (
            "import React from 'react';\nimport { FeatureGrid } from './kit';\n"
            "export const GeneratedScene = () => "
            "<FeatureGrid cards={[{ title: 'Hardcoded', body: 'Hardcoded' }]} />;\n",
            "LINT_FAILED",
            "Hardcoded UI string",
        ),
        (
            "import React from 'react';\nimport { HeroCallout } from './kit';\n"
            "export const GeneratedScene = () => "
            "<HeroCallout icon='rocket' title={t('b1_title')} />;\n",
            "LINT_FAILED",
            "Unknown Lucide icon",
        ),
        # Reject JSX elements passed directly into icon JSX props and card objects.
        (
            "import React from 'react';\nimport { HeroCallout, LucideGlyph } from './kit';\n"
            "export const GeneratedScene = () => "
            "<HeroCallout icon={<LucideGlyph name='cpu' />} title={t('b1_title')} />;\n",
            "LINT_FAILED",
            "NEVER pass <LucideGlyph",
        ),
        (
            "import React from 'react';\nimport { FeatureGrid, LucideGlyph } from './kit';\n"
            "export const GeneratedScene = () => "
            "<FeatureGrid cards={[{ title: t('b1_title'), body: t('b1_sub'), "
            "icon: <LucideGlyph name='layers' /> }]} />;\n",
            "LINT_FAILED",
            "LucideIconName",
        ),
        (
            "import React from 'react';\nimport { StageFrame, HeroCallout } from './kit';\n"
            "export const GeneratedScene = () => "
            "<StageFrame header={t('b1_title')}>"
            "<HeroCallout title={t('b1_title')} /></StageFrame>;\n",
            "LINT_FAILED",
            "Duplicate header-vs-body",
        ),
        (
            "import React from 'react';\nimport { StageFrame } from './kit';\n"
            "export const GeneratedScene = () => { return <StageFrame/>;\n",
            "LINT_FAILED",
            "Unclosed delimiter",
        ),
    ]
    # Confirm every defect returns ok=False alongside error_type and diagnostic needle.
    for bad_src, err_type, needle in cases:
        res = check_remotion_source(bad_src, allowed)
        assert res["ok"] is False, f"Expected failure for {needle}"
        assert res["error_type"] == err_type
        assert any(needle.lower() in s.lower() for s in (*res["issues"], *res["fix_hints"]))


# 3. Verify prompt builder fields and repair feedback bounding preserve latest Human guidance.
def test_build_remotion_coder_prompt_and_feedback_cap() -> None:
    """Confirm prompt JSON exposes direction, fonts, beat_spans, and numbered prior TSX."""
    # Use Arabic RTL fixture to verify direction and typography fields propagate cleanly.
    bp, pack, track = _make_scene_fixtures(locale="ar-MA")
    raw_fb = [
        "Human guidance: old note",
        "diag 1",
        "Human guidance: keep arrows mirrored",
        "diag 1",
    ]
    # Latest Human guidance must survive deduplication and item-count truncation.
    capped = cap_repair_feedback(raw_fb, max_items=2, max_chars=200)
    assert "Human guidance: keep arrows mirrored" in capped
    assert "Human guidance: old note" not in capped

    # Prior TSX must appear strictly numbered (no duplicate raw prior_source field).
    raw = build_remotion_coder_prompt(
        bp, pack, track, prior_source="lineA\nlineB", repair_feedback=raw_fb
    )
    payload = json.loads(raw)
    assert payload["direction"] == "RTL"
    assert payload["font_family"] == pack.font_family
    assert payload["code_font_family"] == pack.code_font_family
    assert len(payload["beat_spans"]) == 2
    assert payload["numbered_prior_source"] == "1: lineA\n2: lineB"
    assert "prior_source" not in payload


# 4. Verify in-loop self-repair, recoverable escalation, non-recoverable abort, and exhaustion.
def test_run_remotion_coder_repair_escalation_and_exhaustion() -> None:
    """Exercise `run_remotion_coder` bounded `_MAX_DRAFTS` retry and escalation paths."""
    bp, pack, track = _make_scene_fixtures()
    ep = get_model_routing_profile("local_l4_v2").resolve(NodeRole.SCENE_CODER_INITIAL)

    # Draft 1 trips bad key + unknown icon; Draft 2 repairs cleanly.
    bad_tsx = (
        "import React from 'react';\n"
        "import { HeroCallout } from './kit';\n"
        "export const GeneratedScene = () => <HeroCallout icon='rocket' title={t('bad_k')} />;\n"
    )
    tr_repair = _ScriptedTransport(
        [
            ChatResponse(text=f"```tsx\n{bad_tsx}\n```"),
            ChatResponse(text=f"```tsx\n{_VALID_TWO_BEAT_TSX}\n```"),
        ]
    )
    out = asyncio.run(
        run_remotion_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=track,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_repair),
        )
    )
    assert "GeneratedScene" in out
    assert "bad_k" in tr_repair.user_prompts[1]

    # Recoverable missing-skill-resource escalation continues to Draft 2.
    tr_esc_ok = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="c1",
                        name="escalate_to_human",
                        arguments={
                            "reason": "resource_not_found in assets/template.txt",
                            "attempted_fixes": ["load_skill"],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
            ChatResponse(text=f"```tsx\n{_VALID_TWO_BEAT_TSX}\n```"),
        ]
    )
    out_esc = asyncio.run(
        run_remotion_coder(
            blueprint=bp,
            script_pack=pack,
            alignment=track,
            endpoint=ep,
            ctx=AgentRunContext(transport=tr_esc_ok),
        )
    )
    assert "GeneratedScene" in out_esc

    # Genuine non-recoverable escalation with no prior source raises HumanEscalationError.
    tr_esc_fail = _ScriptedTransport(
        [
            ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="c2",
                        name="escalate_to_human",
                        arguments={
                            "reason": "Blueprint contradicts locale specification completely.",
                            "attempted_fixes": ["checked schema"],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            ),
        ]
    )
    with pytest.raises(HumanEscalationError):
        asyncio.run(
            run_remotion_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=track,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_esc_fail),
            )
        )

    # Three consecutive invalid drafts raise StaticGuardError carrying candidate_source.
    tr_exhaust = _ScriptedTransport(
        [ChatResponse(text=f"```tsx\n{bad_tsx}\n```") for _ in range(3)]
    )
    with pytest.raises(StaticGuardError) as exc_info:
        asyncio.run(
            run_remotion_coder(
                blueprint=bp,
                script_pack=pack,
                alignment=track,
                endpoint=ep,
                ctx=AgentRunContext(transport=tr_exhaust),
            )
        )
    assert exc_info.value.candidate_source is not None
    assert "bad_k" in exc_info.value.candidate_source


# 5. Live drift test verifying remotion-scene-coder SKILL.md and kit_components.md stay synced.
def test_remotion_skill_hygiene_and_kit_reference_drift_guard() -> None:
    """Confirm `SKILL.md` frontmatter and `kit_components.md` cover all live exports/icons."""
    skill_root = (
        Path(__file__).resolve().parent / "remotion_coder" / "skills" / "remotion-scene-coder"
    )
    # Check YAML frontmatter budget and required reference links inside SKILL.md.
    skill_md = (skill_root / "SKILL.md").read_text(encoding="utf-8")
    assert len(skill_md.split()) < 900
    fm_match = re.match(r"^---\n(.*?)\n---\n", skill_md, flags=re.DOTALL)
    assert fm_match is not None
    assert "name: remotion-scene-coder" in fm_match.group(1)
    assert "references/kit_components.md" in skill_md
    assert "references/motion_patterns.md" in skill_md

    # Parse kit_components.md for drift against live Python/TS constants.
    kit_ref = (skill_root / "references" / "kit_components.md").read_text(encoding="utf-8")
    # Every runtime export, beat-local clock helper, and supported Lucide icon must appear.
    for symbol in sorted(REMOTION_KIT_EXPORTS):
        assert f"`{symbol}`" in kit_ref, f"Missing export {symbol} in kit_components.md"
    for helper in ("wordFrameInBeat", "toLocalFrame"):
        assert helper in kit_ref, f"Missing BeatClock helper {helper} in kit_components.md"
    for icon in sorted(SUPPORTED_LUCIDE_ICONS):
        assert f"`{icon}`" in kit_ref, f"Missing icon {icon} in kit_components.md"


# 6. Verify StudioLlmAdapter routes REMOTION_MOTION -> remotion_coder and MANIM -> manim_coder.
def test_studio_llm_adapter_dispatches_by_visual_style() -> None:
    """Confirm deterministic Layer 3 dispatch preserves the 4-agent-per-run topology."""
    # Pair identical script/alignment fixtures with different VisualStyle values.
    rem_bp, pack, track = _make_scene_fixtures(visual_style=VisualStyle.REMOTION_MOTION)
    manim_bp, _, _ = _make_scene_fixtures(visual_style=VisualStyle.MANIM_TECHNICAL)
    ep = get_model_routing_profile("local_l4_v2").resolve(NodeRole.SCENE_CODER_INITIAL)
    clean_manim = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class GeneratedScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('ok'))\n"
    )
    # First call serves Remotion TSX; second call serves Manim Python.
    tr = _ScriptedTransport(
        [
            ChatResponse(text=f"```tsx\n{_VALID_TWO_BEAT_TSX}\n```"),
            ChatResponse(text=f"```python\n{clean_manim}\n```"),
        ]
    )
    adp = StudioLlmAdapter(chat_transport=tr)
    tsx_out = asyncio.run(adp.generate_scene_code(rem_bp, pack, track, ep))
    py_out = asyncio.run(adp.generate_scene_code(manim_bp, pack, track, ep))
    assert "GeneratedScene: React.FC" in tsx_out
    assert "class GeneratedScene(Scene):" in py_out
    # System prompt identity proves the correct isolated Layer 2 slice executed.
    assert "remotion_coder" in tr.system_prompts[0]
    assert "manim_coder" in tr.system_prompts[1]


# Build a role-routing scripted transport for full ADK Stage A/B/C E2E tests.
class _E2ERemotionTransport:
    """Scripted transport driving blueprint, localization, remotion_coder, and critic."""

    def __init__(self, aspect: AspectProfile) -> None:
        """Initialize expected aspect and per-role invocation counters."""
        self._aspect = aspect
        self.remotion_coder_calls = 0
        self.seen_coder_aspects: list[str] = []

    async def chat(
        self,
        *,
        endpoint: Any,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDeclaration] = (),
        json_mode: bool = False,
        think: bool | None = None,
        thinking_token_budget: int | None = None,
    ) -> ChatResponse:
        """Route each Studio agent turn cleanly based on tools and system prompt."""
        del endpoint, json_mode, think, thinking_token_budget
        tool_names = {t.name for t in tools}
        sys_txt = next((m.content for m in messages if m.role == "system"), "")
        usr_txt = next((m.content for m in messages if m.role == "user"), "")
        # Handle tool-result follow-up turns after submit_blueprint / submit_localized_pack.
        if any(m.role == "tool" for m in messages):
            return ChatResponse(text='{"done": true}')
        # Submit valid two-beat blueprint satisfying Beat 1 and camera_action invariants.
        if "submit_blueprint" in tool_names:
            return ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="bp-1",
                        name="submit_blueprint",
                        arguments={
                            "scene_id": "rc-e2e-scene",
                            "target_duration_seconds": 6.0,
                            "beats": [
                                {
                                    "beat_id": "b1_intro_hook",
                                    "string_keys": ["b1_title", "b1_sub"],
                                    "visual_intent": "Opening hero callout",
                                    "visual_archetype": "callout",
                                    "camera_action": "focus_zoom",
                                },
                                {
                                    "beat_id": "b2_flow",
                                    "string_keys": ["b2_hdr", "b2_n1", "b2_b1", "b2_n2", "b2_b2"],
                                    "visual_intent": "Two-step card flow",
                                    "visual_archetype": "cards",
                                    "camera_action": "step_reveal",
                                },
                            ],
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        # Submit localized string pack matching all 7 blueprint keys and both beats.
        if "submit_localized_pack" in tool_names:
            return ChatResponse(
                text="",
                tool_calls=(
                    ToolCallRequest(
                        call_id="loc-1",
                        name="submit_localized_pack",
                        arguments={
                            "strings": {
                                "b1_title": "Pipeline clair",
                                "b1_sub": "Deux etapes",
                                "b2_hdr": "Flux principal",
                                "b2_n1": "Preparation",
                                "b2_b1": "Structure nette",
                                "b2_n2": "Validation",
                                "b2_b2": "Sortie verifiee",
                            },
                            "narration_beats": {
                                "b1_intro_hook": "Voici un pipeline clair.",
                                "b2_flow": "First step validates outputs.",
                            },
                            "title": "Pipeline clair",
                            "description": "Motion demo.",
                        },
                    ),
                ),
                stop_reason=StopReason.TOOL_USE,
            )
        # Verify remotion_coder receives the target aspect profile and emit clean TSX.
        if "remotion_coder" in sys_txt:
            self.remotion_coder_calls += 1
            payload = json.loads(usr_txt)
            self.seen_coder_aspects.append(str(payload["aspect"]))
            assert payload["aspect"] == self._aspect.value
            return ChatResponse(text=f"```tsx\n{_VALID_TWO_BEAT_TSX}\n```")
        # Single-pass Zero-History Gate B critic approves contact sheet.
        return ChatResponse(
            text=json.dumps(
                {
                    "verdict": "APPROVE",
                    "issues": [],
                    "suggested_fixes": [],
                    "confidence": 0.94,
                }
            )
        )


# Helper executing full ADK Stage A -> HITL Gate 2 -> Stage B -> Stage C dry-run.
def _run_e2e_remotion_graph(
    tmp_path: Path,
    *,
    locales: tuple[str, ...],
    video_format: VideoFormat,
    expected_aspect: AspectProfile,
) -> tuple[
    Any,
    _E2ERemotionTransport,
    _FakeRemotionPipelineRunner,
    FakeArtifactStorePort,
]:
    """Run an end-to-end ADK `StudioGraphOrchestrator` flow using `REMOTION_MOTION`."""
    brief = _make_brief(target_locales=locales, target_format=video_format)
    transport = _E2ERemotionTransport(expected_aspect)
    llm = StudioLlmAdapter(chat_transport=transport)
    runner = _FakeRemotionPipelineRunner()
    renderer = RemotionRendererAdapter(runner=runner, kit_dir=_REPO_ROOT / "lucidia_remotion_kit")
    artifacts = FakeArtifactStorePort()
    # Seed real dummy WAV files so FakeTtsPort returns existing paths for muxing.
    tts_results = []
    asr_results = []
    for loc in locales:
        wav_path = tmp_path / f"{loc}.wav"
        wav_path.write_bytes(b"fake-wav")
        alignment = AlignmentTrack(
            locale=loc,
            words=(
                WordTiming(word="Voici", start=0.0, end=0.5),
                WordTiming(word="step", start=3.5, end=4.0),
            ),
            total_duration_seconds=6.0,
            beat_spans=(
                BeatSpan(beat_id="b1_intro_hook", start_seconds=0.0, end_seconds=3.0),
                BeatSpan(beat_id="b2_flow", start_seconds=3.0, end_seconds=6.0),
            ),
        )
        tts_results.append(TtsSynthesisResult(audio_path=str(wav_path), alignment=alignment))
        # Return matching transcript text so Stage B word alignment QA succeeds.
        asr_results.append(
            AudioTranscriptionResult(
                locale=loc,
                transcript="Voici un pipeline clair. First step validates outputs.",
                alignment=alignment,
            )
        )
    # Wire real ADK orchestrator with real Stage C adapter, fake subprocess, and memory store.
    tts = FakeTtsPort(tts_results)
    asr = FakeAudioTranscriptionPort(asr_results)
    orch = StudioGraphOrchestrator(
        routing=get_model_routing_profile("local_l4_v2"),
        script_port=llm,
        tts_port=tts,
        transcription_port=asr,
        coder_port=llm,
        renderer_port=renderer,
        vision_port=llm,
        artifact_store=artifacts,
        promote_final=True,
    )

    # Start Stage A, verify Gate 2 HITL pause, then resume with human approval.
    async def _drive() -> Any:
        """Start Stage A, approve HITL Gate 2, and complete Stage B/C."""
        paused = await orch.start(
            brief=brief,
            reviews_dir=tmp_path / "reviews",
            visual_style=VisualStyle.REMOTION_MOTION,
            output_dir=str(tmp_path / "renders"),
        )
        assert paused.status == StudioGraphStatus.AWAITING_HITL_GATE2
        assert paused.pending_interrupt is not None
        return await orch.resume(
            session_id=paused.session_id,
            interrupt_id=paused.pending_interrupt.interrupt_id,
            response={"decision": "approve", "human_notes": "Ship it."},
        )

    final_res = asyncio.run(_drive())
    return final_res, transport, runner, artifacts


# 7. E2E ADK 16:9 multi-locale test verifying master TSX reuse and artifact persistence.
def test_adk_e2e_remotion_16x9_multilocale_reuse_and_artifacts(tmp_path: Path) -> None:
    """Verify `fr-FR` master TSX is coded once and reused for `en-US` with `.tsx` artifacts."""
    final_res, transport, runner, artifacts = _run_e2e_remotion_graph(
        tmp_path,
        locales=("fr-FR", "en-US"),
        video_format=VideoFormat.DUAL_FUNNEL,
        expected_aspect=AspectProfile.LANDSCAPE_16X9,
    )
    # Confirm zero extra coder LLM calls when rendering the secondary en-US locale.
    assert final_res.status == StudioGraphStatus.COMPLETED
    assert transport.remotion_coder_calls == 1
    assert transport.seen_coder_aspects == ["LANDSCAPE_16X9"]
    # Both locales rendered preview + promoted final with LANDSCAPE_16X9 props.
    assert "fr-FR" in runner.locales_rendered and "en-US" in runner.locales_rendered
    assert set(runner.aspect_profiles_rendered) == {"LANDSCAPE_16X9"}

    # Verify master scene.tsx and promoted final.mp4 blobs persist (no duplicate en-US scene.tsx).
    saved = set(asyncio.run(artifacts.list_artifacts(session_id=final_res.session_id)))
    assert {"fr-FR/scene.tsx", "fr-FR/final.mp4", "en-US/final.mp4"} <= saved
    assert "en-US/scene.tsx" not in saved
    loaded = asyncio.run(
        artifacts.load_bytes(session_id=final_res.session_id, filename="fr-FR/scene.tsx")
    )
    assert loaded is not None and loaded[1] == "text/tsx"


# 8. E2E ADK 9:16 Shorts portrait test verifying portrait aspect propagation.
def test_adk_e2e_remotion_9x16_shorts(tmp_path: Path) -> None:
    """Verify `SHORT_ONLY` brief propagates `PORTRAIT_9X16` across coder and renderer."""
    final_res, transport, runner, artifacts = _run_e2e_remotion_graph(
        tmp_path,
        locales=("fr-FR",),
        video_format=VideoFormat.SHORT_ONLY,
        expected_aspect=AspectProfile.PORTRAIT_9X16,
    )
    # Confirm portrait aspect reached coder prompt, staged props, and artifact store.
    assert final_res.status == StudioGraphStatus.COMPLETED
    assert transport.remotion_coder_calls == 1
    assert transport.seen_coder_aspects == ["PORTRAIT_9X16"]
    assert set(runner.aspect_profiles_rendered) == {"PORTRAIT_9X16"}
    saved = set(asyncio.run(artifacts.list_artifacts(session_id=final_res.session_id)))
    assert {"fr-FR/scene.tsx", "fr-FR/final.mp4"} <= saved


# 9. PR #41: Behavioral motion_lint checks and Remotion kit runtime contract verification.
def test_pr41_motion_lint_and_remotion_kit_runtime_contracts() -> None:
    """Verify motion_lint checks (wobble, clustered cues, beatDurationInFrames) & kit contracts."""
    from src.adapters.agents.remotion_coder.motion_lint import lint_remotion_motion

    allowed = ("b1_t", "b1_s", "b2_h", "n1", "n2", "n3")

    # (a) Math.sin / Math.cos wobble is rejected outside strings/comments with [L<n>] + hint.
    wobble_tsx = _VALID_TWO_BEAT_TSX.replace(
        "const progress = clock.progressAtFrame(frame);",
        "const progress = clock.progressAtFrame(frame);\n  const w = Math.sin(frame / 10);",
    )
    res_wobble = check_remotion_source(
        wobble_tsx, ("b1_title", "b1_sub", "b2_hdr", "b2_n1", "b2_b1", "b2_n2", "b2_b2")
    )
    assert res_wobble["ok"] is False and res_wobble["error_type"] == "LINT_FAILED"
    assert any("Math.sin(" in iss and "[L" in iss for iss in res_wobble["issues"])
    assert any("spring()" in h for h in res_wobble["fix_hints"])

    # Comments and string literals mentioning Math.sin must NOT cause false positives.
    comment_ok = _VALID_TWO_BEAT_TSX.replace(
        "const progress = clock.progressAtFrame(frame);",
        "// Avoid Math.sin(frame) wobble\n  const progress = clock.progressAtFrame(frame);",
    )
    assert lint_remotion_motion(comment_ok).issues == ()

    # (b) Clustered literal cueFrames (< 45) on >= 3-item FlowDiagram / FeatureGrid is rejected.
    clustered_flow = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { FlowDiagram, StageFrame, createBeatClock, createStringLookup, "
        "resolvePalette } from './kit';\n"
        "import type { SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b2 = clock.beatWindow('b2_flow');\n"
        "  return (\n"
        "    <Sequence from={b2.from} durationInFrames={b2.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} fontFamily={props.fontFamily} header={t('b2_h')} "
        "progress={clock.progressAtFrame(frame)} attributionFooter={props.attributionFooter} "
        "beatDurationInFrames={b2.durationInFrames}>\n"
        "        <FlowDiagram palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} cueFrames={[0, 15, 30]} "
        "nodes={[{ id: 'a', label: t('n1') }, { id: 'b', label: t('n2') }, "
        "{ id: 'c', label: t('n3') }]} edges={[['a', 'b'], ['b', 'c']]} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    res_cluster = check_remotion_source(clustered_flow, allowed)
    assert res_cluster["ok"] is False and res_cluster["error_type"] == "LINT_FAILED"
    assert any("Clustered literal cueFrames" in iss for iss in res_cluster["issues"])
    assert any("wordFrameInBeat" in h for h in res_cluster["fix_hints"])

    # Omitting cueFrames (BeatDurationContext auto-distribute) or spreading >= 45 passes cleanly.
    omitted_flow = clustered_flow.replace("cueFrames={[0, 15, 30]} ", "")
    spread_flow = clustered_flow.replace("cueFrames={[0, 15, 30]}", "cueFrames={[0, 90, 180]}")
    assert check_remotion_source(omitted_flow, allowed) == {"ok": True}
    assert check_remotion_source(spread_flow, allowed) == {"ok": True}

    # (c) Missing beatDurationInFrames on <StageFrame> inside <Sequence> is rejected.
    no_dur_tsx = omitted_flow.replace("beatDurationInFrames={b2.durationInFrames}", "")
    res_nodur = check_remotion_source(no_dur_tsx, allowed)
    assert res_nodur["ok"] is False and res_nodur["error_type"] == "LINT_FAILED"
    assert any("beatDurationInFrames" in iss for iss in res_nodur["issues"])
    assert any("beatDurationInFrames" in h for h in res_nodur["fix_hints"])

    # (c2) Catch Remotion hooks mis-imported from 'react', omitted hooks, and local SceneInputProps.
    wrong_react_tsx = omitted_flow.replace(
        "import React from 'react';\nimport { Sequence, useCurrentFrame } from 'remotion';",
        "import React, { useCurrentFrame } from 'react';\nimport { Sequence } from 'remotion';",
    )
    res_wrong_react = check_remotion_source(wrong_react_tsx, allowed)
    assert res_wrong_react["ok"] is False and res_wrong_react["error_type"] == "LINT_FAILED"
    assert any("not 'react'" in iss for iss in res_wrong_react["issues"])
    assert any("NEVER 'react'" in h for h in res_wrong_react["fix_hints"])

    missing_hook_tsx = omitted_flow.replace(
        "import { Sequence, useCurrentFrame } from 'remotion';",
        "import { Sequence } from 'remotion';",
    )
    res_missing_hook = check_remotion_source(missing_hook_tsx, allowed)
    assert res_missing_hook["ok"] is False and res_missing_hook["error_type"] == "LINT_FAILED"
    assert any(
        "without being imported from 'remotion'" in iss for iss in res_missing_hook["issues"]
    )

    redef_props_tsx = omitted_flow.replace(
        "import type { SceneInputProps } from './kit';",
        "interface SceneInputProps { alignment: any; fps: number; palette: any; strings: any; "
        "aspectProfile: any; direction: any; fontFamily: string; attributionFooter: string; }",
    )
    res_redef = check_remotion_source(redef_props_tsx, allowed)
    assert res_redef["ok"] is False and res_redef["error_type"] == "LINT_FAILED"
    assert any("Do not redefine SceneInputProps" in iss for iss in res_redef["issues"])

    # (d) Remotion kit invariants: 16-export lock, internal BeatDurationContext, StageFrame props.
    kit_dir = _REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit"
    index_ts = (kit_dir / "index.ts").read_text(encoding="utf-8")
    assert len(REMOTION_KIT_EXPORTS) == 16
    assert "MockupFrame" in REMOTION_KIT_EXPORTS and "MockupFrameProps" in index_ts
    assert "BeatDurationContext" not in index_ts and "BeatDurationProvider" not in index_ts
    stage_tsx = (kit_dir / "StageFrame.tsx").read_text(encoding="utf-8")
    assert "isOpeningBeat?: boolean;" in stage_tsx and "isClosingBeat?: boolean;" in stage_tsx
    assert "BeatDurationProvider" in stage_tsx
    assert "left: safe.paddingX" in stage_tsx and "right: safe.paddingX" in stage_tsx
    assert "left: 0" not in stage_tsx and "right: 0" not in stage_tsx
    assert "scaledTf" in stage_tsx and "mediaCtx.attributionFooter" in stage_tsx
    assert "mediaCtx.fontFamily" in stage_tsx
    tokens_ts = (kit_dir / "tokens.ts").read_text(encoding="utf-8")
    # Default beatWindow crossfade overlap scales with fps while toLocalFrame uses exact spans.
    assert "defaultOverlapFrames" in tokens_ts
    assert "overlapFrames = defaultOverlapFrames" in tokens_ts
    assert "beatWindow(beatId, 0)" in tokens_ts
    root_tsx = (kit_dir.parent / "Root.tsx").read_text(encoding="utf-8")
    assert "attributionFooter={props.attributionFooter}" in root_tsx
    assert "fontFamily={props.fontFamily}" in root_tsx
    comp_tsx = (
        (kit_dir / "components.tsx").read_text(encoding="utf-8")
        + (kit_dir / "FlowDiagram.tsx").read_text(encoding="utf-8")
        + (kit_dir / "CodeAndMetrics.tsx").read_text(encoding="utf-8")
    )
    assert "BeatDurationContext" in comp_tsx and "computeBeatStagger" in comp_tsx
    assert 'dir="ltr"' in comp_tsx and "scaleX(-1)" in comp_tsx


# PR #41 ratchet: catch missing ./kit helper imports and unresolved raw props.palette.
def test_pr41_motion_lint_rejects_missing_kit_imports_and_raw_palette() -> None:
    """Reject omitted createBeatClock/createStringLookup imports and raw props.palette."""
    # Reproduce live qwen3-coder defect: unimported helpers + raw string palette passed to JSX.
    bad_src = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { HeroCallout, StageFrame } from './kit';\n"
        "import type { SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = props.palette;\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b1 = clock.beatWindow('b1_intro_hook');\n"
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} progress={clock.progressAtFrame(frame)} "
        "beatDurationInFrames={b1.durationInFrames} isOpeningBeat={true}>\n"
        "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
        "title={t('b1_title')} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    res = check_remotion_source(bad_src, ("b1_title",))
    # Both omitted ./kit helpers and raw props.palette must be rejected before Remotion runs.
    assert res["ok"] is False
    issues_txt = " ".join(res["issues"])
    hints_txt = " ".join(res["fix_hints"])
    assert "createBeatClock" in issues_txt
    assert "createStringLookup" in issues_txt
    assert "resolvePalette(props.palette)" in issues_txt
    assert "resolvePalette(props.palette)" in hints_txt
    assert "from './kit'" in hints_txt
    # Duplicate header-vs-body fix hint must explicitly permit omitting optional header.
    dup_hdr_src = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { FlowDiagram, StageFrame, createBeatClock, createStringLookup, "
        "resolvePalette } from './kit';\n"
        "import type { SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b1 = clock.beatWindow('b1_intro_hook');\n"
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} header={t('step_1')} progress={clock.progressAtFrame(frame)} "
        "beatDurationInFrames={b1.durationInFrames} isOpeningBeat={true}>\n"
        "        <FlowDiagram palette={palette} aspectProfile={props.aspectProfile} "
        "nodes={[{ id: 'a', label: t('step_1') }, { id: 'b', label: t('step_2') }]} "
        "edges={[['a', 'b']]} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    dup_res = check_remotion_source(dup_hdr_src, ("step_1", "step_2"))
    assert dup_res["ok"] is False
    assert any("OMIT the optional `header`" in h for h in dup_res["fix_hints"])


# PR #43: Verify MockupFrame lint acceptance, missing-import catch, and kit primitive upgrades.
def test_pr43_mockup_frame_lint_and_kit_primitives() -> None:
    """Accept valid `MockupFrame` scenes, reject missing import, and verify PR #43 kit cues."""
    valid_mockup_tsx = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { ComparisonSplit, FlowDiagram, MockupFrame, StageFrame, "
        "createBeatClock, createStringLookup, resolvePalette } from './kit';\n"
        "import type { SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b1 = clock.beatWindow('b1');\n"
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} fontFamily={props.fontFamily} "
        "header={t('b1_hdr')} progress={clock.progressAtFrame(frame)} "
        "attributionFooter={props.attributionFooter} beatDurationInFrames={b1.durationInFrames}>\n"
        "        <MockupFrame variant='diff' title={t('b1_win')} "
        "lines={[t('b1_l1'), t('b1_l2')]} palette={palette} aspectProfile={props.aspectProfile} "
        "codeFontFamily={props.codeFontFamily} />\n"
        "        <ComparisonSplit palette={palette} aspectProfile={props.aspectProfile} "
        "leftTitle={t('b1_l1')} leftItems={[t('b1_l2')]} leftTone='warning' "
        "rightTitle={t('b1_l1')} rightItems={[t('b1_l2')]} rightTone='positive' />\n"
        "        <FlowDiagram palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} nodes={[{ id: 'a', label: t('b1_l1') }, "
        "{ id: 'b', label: t('b1_l2') }]} edges={[['a', 'b']]} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    allowed = ("b1_hdr", "b1_win", "b1_l1", "b1_l2")
    ok_res = check_remotion_source(valid_mockup_tsx, allowed)
    assert ok_res == {"ok": True}, f"Expected valid MockupFrame scene to pass: {ok_res}"

    # Omitting MockupFrame from './kit' import must trigger motion_lint missing-import error.
    missing_imp = valid_mockup_tsx.replace("MockupFrame, ", "")
    bad_res = check_remotion_source(missing_imp, allowed)
    assert bad_res["ok"] is False and bad_res["error_type"] == "LINT_FAILED"
    assert any("MockupFrame" in iss for iss in bad_res["issues"])

    # Verify ComparisonSplit neutral defaults, >= 0.72 legibility, and CodeWindow auto-advance.
    comp_tsx = (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "components.tsx").read_text(
        encoding="utf-8"
    ) + (_REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "CodeAndMetrics.tsx").read_text(
        encoding="utf-8"
    )
    assert 'leftTone = "neutral"' in comp_tsx and 'rightTone = "neutral"' in comp_tsx
    assert "beatDur * 0.48" in comp_tsx
    assert "0.76" in comp_tsx
    assert "zeroBasedOffset" in comp_tsx
    mockup_tsx = (
        _REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit" / "MockupFrame.tsx"
    ).read_text(encoding="utf-8")
    assert 'variant === "browser"' in mockup_tsx and 'variant === "terminal"' in mockup_tsx
    assert 'variant === "diff"' in mockup_tsx


# PR #45: Allow valid TypeScript inline `import { ..., type SceneInputProps } from './kit'`.
def test_pr45_motion_lint_allows_inline_type_scene_input_props_import() -> None:
    """Inline `type SceneInputProps` import specifier must not trigger local-redefinition lint."""
    from src.adapters.agents.remotion_coder.motion_lint import lint_remotion_motion

    inline_type_tsx = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { HeroCallout, StageFrame, createBeatClock, createStringLookup, "
        "resolvePalette, type SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const b1 = clock.beatWindow('b1_intro_hook');\n"
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} progress={clock.progressAtFrame(frame)} "
        "attributionFooter={props.attributionFooter} beatDurationInFrames={b1.durationInFrames} "
        "isOpeningBeat={true}>\n"
        "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
        "title={t('k1')} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    res = lint_remotion_motion(inline_type_tsx)
    issues = res.issues
    assert not any("Do not redefine SceneInputProps" in item for item in issues)


# PR #47 ratchet: reject blueprint camera_action tokens passed into StageFrame cameraMove.
def test_pr47_motion_lint_rejects_blueprint_camera_actions_and_unknown_presets() -> None:
    """Block `dock_and_zoom`/`step_reveal` in `cameraMove` while accepting all v2 presets."""
    valid_v2 = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { ComparisonSplit, StageFrame, createBeatClock, createStringLookup, "
        "resolvePalette } from './kit';\n"
        "import type { SceneInputProps } from './kit';\n"
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b1 = clock.beatWindow('b1');\n"
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} progress={clock.progressAtFrame(frame)} "
        "beatDurationInFrames={b1.durationInFrames} energyTier='punchy_explainer' "
        "cameraMove='whip_slide_transition' atmosphere='radial_spotlight_sweep'>\n"
        "        <ComparisonSplit palette={palette} aspectProfile={props.aspectProfile} "
        "leftTitle={t('a')} leftItems={[t('b')]} rightTitle={t('c')} rightItems={[t('d')]} "
        "spotlightStyle='luminous_bracket_lock_on' choreography='focus_dimming_spotlight' />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    allowed = ("a", "b", "c", "d")
    assert check_remotion_source(valid_v2, allowed) == {"ok": True}

    leaked = valid_v2.replace("cameraMove='whip_slide_transition'", "cameraMove='dock_and_zoom'")
    bad = check_remotion_source(leaked, allowed)
    assert bad["ok"] is False and bad["error_type"] == "LINT_FAILED"
    assert any("Invalid cameraMove='dock_and_zoom'" in iss for iss in bad["issues"])
    assert any("whip_slide_transition" in h for h in bad["fix_hints"])

    bad_tier = valid_v2.replace("energyTier='punchy_explainer'", "energyTier='turbo_mode'")
    res_tier = check_remotion_source(bad_tier, allowed)
    assert res_tier["ok"] is False
    assert any("Invalid energyTier='turbo_mode'" in iss for iss in res_tier["issues"])


# PR #49 Pillar C: Verify motion_audit spread resolution, alias canonicalization & anti-monotony.
def test_pr49_motion_audit_spread_resolution_and_anti_monotony_lint() -> None:
    """Verify {...shell} resolution, override precedence, alias canonicalization & >=3-beat gate."""
    from src.adapters.agents.remotion_coder.motion_audit import extract_motion_audit
    from src.adapters.agents.remotion_coder.motion_lint import lint_remotion_motion

    def _mk_scene(shell_decl: str, stage_attrs: list[str]) -> str:
        seqs = []
        for idx, attrs in enumerate(stage_attrs, 1):
            seqs.append(
                f"      <Sequence from={{b{idx}.from}} "
                f"durationInFrames={{b{idx}.durationInFrames}}>\n"
                f"        <StageFrame {attrs} beatDurationInFrames={{b{idx}.durationInFrames}} "
                f"beatMedia={{props.mediaAssets?.['b{idx}']}}>\n"
                f"          <FeatureGrid palette={{palette}} aspectProfile={{props.aspectProfile}} "
                'spotlightStyle="luminous_bracket_lock_on" '
                'choreography="staggered_spring_cascade" '
                f"cards={{[{{ title: t('k{idx}') }}]}} />\n"
                f"        </StageFrame>\n"
                f"      </Sequence>"
            )
        wins = "\n".join(
            f"  const b{i} = clock.beatWindow('b{i}');" for i in range(1, len(stage_attrs) + 1)
        )
        return (
            "import React from 'react';\n"
            "import { Sequence, useCurrentFrame } from 'remotion';\n"
            "import { FeatureGrid, StageFrame, createBeatClock, createStringLookup, "
            "resolvePalette } from './kit';\n"
            "import type { SceneInputProps } from './kit';\n"
            "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
            "  const frame = useCurrentFrame();\n"
            "  const palette = resolvePalette(props.palette);\n"
            "  const clock = createBeatClock(props.alignment, props.fps);\n"
            "  const t = createStringLookup(props.strings);\n"
            f"{wins}\n"
            f"{shell_decl}\n"
            "  return (<>\n" + "\n".join(seqs) + "\n  </>);\n"
            "};\n"
        )

    # (a) Uniform {...shell} across 3 beats fails BOTH cameraMove & atmosphere anti-monotony.
    uniform_shell = (
        "  const base = { cameraMove: 'parallax_drift', nested: { a: 1, b: 2 } } as const;\n"
        "  const shell = { ...base, atmosphere: 'editorial_paper_grain', "
        "energyTier: 'punchy_explainer' } as const;"
    )
    uniform_src = _mk_scene(uniform_shell, ["{...shell}"] * 3)
    res_uni = lint_remotion_motion(uniform_src)
    joined_uni = " ".join(res_uni.issues)
    assert "Anti-monotony: 3-beat scene uses only 1 distinct cameraMove" in joined_uni
    assert "Anti-monotony: 3-beat scene uses only 1 distinct atmosphere" in joined_uni
    audit_uni = extract_motion_audit(uniform_src)
    assert audit_uni.beat_count == 3
    assert audit_uni.distinct_camera_moves == 1 and audit_uni.distinct_atmospheres == 1
    assert audit_uni.v2_preset_coverage_pct == 100.0

    # (b) Alias-only swapping cannot spoof anti-monotony (canonicalized to 1 distinct).
    alias_src = _mk_scene(
        "",
        [
            'cameraMove="isometric_hud_tilt" atmosphere="architectural_parallax_grid"',
            'cameraMove="isometric_tilt_3d" atmosphere="circuit_grid_parallax"',
            'cameraMove="isometric_hud_tilt" atmosphere="circuit_grid_parallax"',
        ],
    )
    audit_alias = extract_motion_audit(alias_src)
    assert audit_alias.distinct_camera_moves == 1 and audit_alias.distinct_atmospheres == 1
    assert lint_remotion_motion(alias_src).issues

    # (c) Left-to-right precedence: attr AFTER {...shell} wins; BEFORE is overridden.
    varied_src = _mk_scene(
        uniform_shell,
        [
            '{...shell} cameraMove="depth_zoom_push" atmosphere="radial_spotlight_sweep"',
            '{...shell} cameraMove="whip_slide_transition"',
            'cameraMove="spatial_pan_left" {...shell}',
        ],
    )
    audit_var = extract_motion_audit(varied_src)
    assert [b.cameraMove for b in audit_var.beats] == [
        "depth_zoom_push",
        "whip_slide_transition",
        "parallax_drift",
    ]
    assert audit_var.distinct_camera_moves == 3 and audit_var.distinct_atmospheres == 2
    assert lint_remotion_motion(varied_src).issues == ()

    # (d) Invalid preset hidden inside {...shell} is rejected cleanly.
    bad_shell_src = _mk_scene("  const bad = { cameraMove: 'dock_and_zoom' };", ["{...bad}"])
    res_bad = lint_remotion_motion(bad_shell_src)
    assert any("Invalid spread prop cameraMove='dock_and_zoom'" in i for i in res_bad.issues)

    # (e) Negative control: 2-beat uniform scene is NOT rejected by anti-monotony.
    two_beat_src = _mk_scene(uniform_shell, ["{...shell}"] * 2)
    assert lint_remotion_motion(two_beat_src).issues == ()


# PR #51 Pillar C: Choreography anti-monotony, spoof guard, and 9:16 hook budget.
def test_pr51_choreography_lint_spoof_guard_and_shorts_hook_budget() -> None:
    """Verify >=3-beat choreography anti-monotony, string/comment spoof defense, and hook budget."""
    from pathlib import Path

    from src.adapters.agents.remotion_coder.motion_audit import extract_motion_audit
    from src.adapters.agents.remotion_coder.motion_lint import lint_remotion_motion

    def _scene_with_child(child_jsx: str, beats: int = 3) -> str:
        cams = ["depth_zoom_push", "whip_slide_transition", "spatial_pan_left"]
        atmos = ["editorial_paper_grain", "radial_spotlight_sweep", "editorial_paper_grain"]
        seqs = [
            (
                f"      <Sequence from={{b{i + 1}.from}} "
                f"durationInFrames={{b{i + 1}.durationInFrames}}>\n"
                f'        <StageFrame cameraMove="{cams[i % 3]}" atmosphere="{atmos[i % 3]}" '
                f"beatDurationInFrames={{b{i + 1}.durationInFrames}}>\n"
                f"          {child_jsx}\n"
                f"        </StageFrame>\n"
                f"      </Sequence>"
            )
            for i in range(beats)
        ]
        wins = "\n".join(f"  const b{i + 1} = clock.beatWindow('b{i + 1}');" for i in range(beats))
        return (
            "import React from 'react';\n"
            "import { Sequence, useCurrentFrame } from 'remotion';\n"
            "import { CodeWindow, FeatureGrid, StageFrame, createBeatClock, createStringLookup, "
            "resolvePalette } from './kit';\n"
            "import type { SceneInputProps } from './kit';\n"
            "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
            "  const frame = useCurrentFrame();\n"
            "  const palette = resolvePalette(props.palette);\n"
            "  const clock = createBeatClock(props.alignment, props.fps);\n"
            "  const t = createStringLookup(props.strings);\n"
            f"{wins}\n"
            "  return (<>\n" + "\n".join(seqs) + "\n  </>);\n"
            "};\n"
        )

    # 1. >=3-beat scene with 0 named choreography presets must fail anti-monotony with valid hints.
    no_choreo = _scene_with_child(
        "<FeatureGrid palette={palette} aspectProfile={props.aspectProfile} "
        "cards={[{ title: t('k1') }]} />"
    )
    res_no = lint_remotion_motion(no_choreo)
    assert any("0 named choreography presets; require >= 1" in i for i in res_no.issues)
    hints = " ".join(res_no.fix_hints)
    assert "packet_pulse_flow" in hints and "focus_dimming_spotlight" in hints
    assert "staggered_spring_cascade" in hints

    # 2. String literal or comment spoofing must NOT satisfy distinct_choreographies >= 1.
    spoof_str = _scene_with_child(
        "<CodeWindow palette={palette} aspectProfile={props.aspectProfile} "
        'codeFontFamily={props.codeFontFamily} title={t("k1")} '
        """code={'choreography="packet_pulse_flow"'} />"""
    )
    assert extract_motion_audit(spoof_str).distinct_choreographies == 0
    assert any("0 named choreography presets" in i for i in lint_remotion_motion(spoof_str).issues)

    spoof_cmt = _scene_with_child(
        '/* choreography="packet_pulse_flow" */\n'
        "          <FeatureGrid palette={palette} aspectProfile={props.aspectProfile} "
        "cards={[{ title: t('k1') }]} />"
    )
    assert extract_motion_audit(spoof_cmt).distinct_choreographies == 0
    assert any("0 named choreography presets" in i for i in lint_remotion_motion(spoof_cmt).issues)

    # Bare JSX text inside lowercase tags must also never spoof distinct_choreographies.
    spoof_txt = _scene_with_child('<span>choreography="packet_pulse_flow"</span>')
    assert extract_motion_audit(spoof_txt).distinct_choreographies == 0
    assert any("0 named choreography presets" in i for i in lint_remotion_motion(spoof_txt).issues)

    # 3. Real choreography prop passes cleanly, and <=2-beat scenes stay exempt.
    ok_scene = _scene_with_child(
        "<FeatureGrid palette={palette} aspectProfile={props.aspectProfile} "
        'choreography="packet_pulse_flow" cards={[{ title: t("k1") }]} />'
    )
    assert extract_motion_audit(ok_scene).distinct_choreographies == 1
    assert lint_remotion_motion(ok_scene).issues == ()

    two_beat_no_choreo = _scene_with_child(
        "<FeatureGrid palette={palette} aspectProfile={props.aspectProfile} "
        "cards={[{ title: t('k1') }]} />",
        beats=2,
    )
    assert lint_remotion_motion(two_beat_no_choreo).issues == ()

    # 4. Verify C1 9:16 Shorts hook budget guidance across both planner/translator prompts.
    agents_root = Path("src/adapters/agents")
    bp_prompt = (agents_root / "blueprint_architect" / "prompt.md").read_text(encoding="utf-8")
    lt_prompt = (agents_root / "locale_translator" / "prompt.md").read_text(encoding="utf-8")
    rc_prompt = (agents_root / "remotion_coder" / "prompt.md").read_text(encoding="utf-8")
    assert "4.5-6.5s" in bp_prompt and "<= 18" in bp_prompt
    assert "<= 18" in lt_prompt and "b1_intro_hook" in lt_prompt
    assert "choreography" in rc_prompt and "packet_pulse_flow" in rc_prompt
    # Exercise real 9:16 SceneBlueprint + LocalizedScriptPack fixture for hook budget.
    bp_916, pack_916, _ = _make_scene_fixtures(
        aspect=AspectProfile.PORTRAIT_9X16,
        visual_style=VisualStyle.REMOTION_MOTION,
    )
    first_beat = bp_916.beats[0]
    hook_narration = pack_916.narration_beats[first_beat.beat_id]
    assert bp_916.aspect_profile is AspectProfile.PORTRAIT_9X16
    assert 1 <= len(hook_narration.split()) <= 18


# PR #51 live-E2E ratchet: verify 9:16 Shorts b1_intro_hook enforces <= 15 spoken words.
def test_pr51_shorts_intro_hook_spoken_word_cap() -> None:
    """Reject >15 hyphen-split spoken words on 9:16 b1_intro_hook while keeping 16:9 exempt."""
    from src.adapters.agents.locale_translator.schemas import (
        TranslationSubmission,
        verify_submission,
    )

    bp_916, pack_916, _ = _make_scene_fixtures(
        aspect=AspectProfile.PORTRAIT_9X16,
        visual_style=VisualStyle.REMOTION_MOTION,
    )
    bp_169, _, _ = _make_scene_fixtures(
        aspect=AspectProfile.LANDSCAPE_16X9,
        visual_style=VisualStyle.REMOTION_MOTION,
    )
    long_hook = (
        "Meet view-transitions-mock, a spec-compliant polyfill that brings "
        "view transitions to every browser without feature checks."
    )
    short_hook = (
        "Meet view-transitions-mock: spec-compliant view transitions without feature checks."
    )
    base_strings = dict(pack_916.strings)
    base_beats = dict(pack_916.narration_beats)
    sub_long = TranslationSubmission(
        strings=base_strings,
        narration_beats={**base_beats, "b1_intro_hook": long_hook},
        title=pack_916.title,
        description=pack_916.description,
    )
    issues_916, hints_916 = verify_submission(sub_long, bp_916, {})
    assert any("15 spoken words" in iss for iss in issues_916)
    assert any("10-14" in h for h in hints_916)
    # 16:9 explainers remain exempt from the tight 9:16 Shorts hook cap.
    issues_169, _ = verify_submission(sub_long, bp_169, {})
    assert not any("15 spoken words" in iss for iss in issues_169)
    # Crisp <= 15 hyphen-split spoken-word hook passes cleanly on 9:16.
    sub_short = TranslationSubmission(
        strings=base_strings,
        narration_beats={**base_beats, "b1_intro_hook": short_hook},
        title=pack_916.title,
        description=pack_916.description,
    )
    issues_ok, _ = verify_submission(sub_short, bp_916, {})
    assert issues_ok == []
