"""Pure deterministic planner for Phase 3 Track B multi-modal enrichment.

Defines immutable configuration and plan DTOs (`MediaEnrichmentConfig`,
`PlannedVisualJob`, `MediaEnrichmentPlan`) plus `plan_media_enrichment(...)`
implementing Option 1 prompt derivation grounded in `beat.visual_intent` and
optional `beat.media_cue` art-direction hints. Zero network or disk I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from src.adapters._motion_grammar_catalog import (
    render_broll_preset_prompt,
    resolve_palette_broll_preset,
)
from src.ports.media_worker_port import (
    DEFAULT_NEGATIVE_PROMPT,
    OverlayMode,
    SfxAssetRequest,
    VideoClipRequest,
    VisualAssetRequest,
    derive_media_seed,
)
from src.ports.media_worker_profiles import get_media_worker_profile
from src.studio.models import (
    AlignmentTrack,
    AspectProfile,
    SceneBeatSpec,
    SceneBlueprint,
    VisualStyle,
)

# Visual archetypes eligible for automatic B-roll or keyframe enrichment.
_ELIGIBLE_ARCHETYPES: frozenset[str | None] = frozenset(
    {"diagram", "timeline", "comparison", "cards", None}
)
# Palette mood guidance matching editorial light and dark studio presets.
_MOOD_SUFFIX: dict[str, str] = {
    "editorial_light": (
        "clean minimalist editorial illustration, warm off-white paper palette #FAF7F2, "
        "subtle cobalt and amber accents, crisp ink shadows"
    ),
    "studio_dark": (
        "clean minimalist technical editorial render, deep slate background #0B1120, "
        "subtle cyan and indigo highlights"
    ),
}
# Mode-specific composition guidance keeping backdrop centers clear and pip_cards crisp.
_MODE_SUFFIX: dict[OverlayMode, str] = {
    "backdrop": (
        "architectural technical composition pushed to outer periphery and margins "
        "with a calm open negative-space center, zero text, no letters or numbers"
    ),
    "pip_card": (
        "crisp 3D isometric technical subject centered with generous breathing room "
        "on matching surface background, zero text, no letters or numbers"
    ),
    "cutaway": (
        "full-frame cohesive technical editorial illustration centered cleanly "
        "on matching surface background, zero text, no letters or numbers"
    ),
}
# Aspect framing suffixes keeping focal subjects clear of overlay safe zones.
_ASPECT_SUFFIX: dict[AspectProfile, str] = {
    AspectProfile.LANDSCAPE_16X9: "wide 16:9 composition",
    AspectProfile.PORTRAIT_9X16: "vertical 9:16 composition, upper-middle focus",
}
# (keyframe_wh, broll_wh) tuples strictly divisible by 8 for backdrop/cutaway diffusion.
_DIMS_BY_ASPECT: dict[AspectProfile, tuple[tuple[int, int], tuple[int, int]]] = {
    AspectProfile.LANDSCAPE_16X9: ((1024, 576), (832, 480)),
    AspectProfile.PORTRAIT_9X16: ((576, 1024), (480, 832)),
}
# Slot-matched pip_card keyframe dimensions (strictly divisible by 8) to avoid side-cropping.
_PIP_KEYFRAME_DIMS: dict[AspectProfile, tuple[int, int]] = {
    AspectProfile.LANDSCAPE_16X9: (768, 768),
    AspectProfile.PORTRAIT_9X16: (896, 640),
}
# Default Remotion backdrop opacity paired with BackdropMediaLayer's center radial scrim.
_REMOTION_BACKDROP_OPACITY = 0.92
# Regexes stripping quoted titles, numeric ratios, and UI layout tokens from prompts.
_DOUBLE_QUOTED_RE = re.compile(r'"[^"\n]{2,160}"')
_SINGLE_QUOTED_RE = re.compile(r"(?<![A-Za-z])'[^'\n]{2,160}'(?![A-Za-z])")
_NUMERIC_RATIO_RE = re.compile(r"\b\d{1,4}\s*[:/]\s*\d{1,4}\b")
_UI_LAYOUT_WORD_RE = re.compile(
    r"\b(?:split(?:-pane|-screen)?|cards?|footers?|headers?|overlays?|captions?|"
    r"badges?|pills?|callouts?|sidebars?|pip_card|b\d+_[a-z0-9_]+)\b",
    re.IGNORECASE,
)
# UI-chrome container phrases abstracted into text-free optical/architectural metaphors.
_UI_CHROME_CONTAINER_RE = re.compile(
    r"\b(?:web\s+browsers?|browser\s+(?:tabs?|windows?|chrome|ui|interface|viewports?)|"
    r"(?:terminal|console|code\s+editor|ide|application)\s+windows?|"
    r"(?:dashboard|laptop|monitor|computer)\s+screens?|"
    r"devtools\s+(?:panels?|windows?|screens?)|webpage\s+screenshots?)\b",
    re.IGNORECASE,
)
# Pure UI-chrome sub-element phrases stripped outright so FLUX never paints fake chrome/text.
_UI_CHROME_ELEMENT_RE = re.compile(
    r"\b(?:address\s+bars?|url\s+bars?|toolbars?|menu\s+bars?|window\s+titles?|"
    r"title\s+bars?|search\s+bars?|tab\s+bars?|status\s+bars?|nav(?:igation)?\s+bars?|"
    r"(?:text|ui|button)\s+labels?|screen\s+text|syntax[- ]highlighted|"
    r"(?:cli|terminal)\s+commands?|code\s+lines?)\b",
    re.IGNORECASE,
)
_ANTI_CHROME_SUFFIX = (
    "zero text, no letters, no numbers, no labels, "
    "no browser chrome, no address bars, no tabs, no lettering, no typography, no glyphs."
)
# Cap automatic transition SFX cues and skip ultra-short beat spans.
_MAX_SFX_CUES = 3
_MIN_SPAN_SECONDS = 0.25


# Validate non-bool finite float within inclusive `[lo, hi]` bounds.
def _check_float(value: float, name: str, lo: float, hi: float) -> None:
    """Raise `ValueError` when `value` is bool, non-finite, or outside `[lo, hi]`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite float, got {value!r}.")
    if value < lo or value > hi:
        raise ValueError(f"{name} must be in [{lo}, {hi}], got {value!r}.")


# Opt-in configuration governing Track B enrichment modalities and worker profile.
@dataclass(frozen=True)
class MediaEnrichmentConfig:
    """Immutable configuration controlling opt-in multi-modal enrichment."""

    enabled: bool = False
    worker_profile_id: str = "local_l4_v2"
    enable_keyframes: bool = True
    enable_broll: bool = False
    enable_sfx: bool = False
    max_visual_overlays: int = 2
    palette_mood: Literal["editorial_light", "studio_dark"] = "editorial_light"
    default_sfx_duration_seconds: float = 1.5
    default_broll_duration_seconds: float = 4.0
    worker_base_url_override: str | None = None

    def __post_init__(self) -> None:
        """Validate profile ID, overlay count bounds, durations, and palette mood.

        Raises:
            ModelRoutingError: If `worker_profile_id` is unknown.
            ValueError: If numeric bounds or mood literal are invalid.
        """
        # Fail closed on unknown worker profile IDs before any planning executes.
        get_media_worker_profile(self.worker_profile_id)
        if (
            isinstance(self.max_visual_overlays, bool)
            or not isinstance(self.max_visual_overlays, int)
            or not (1 <= self.max_visual_overlays <= 4)
        ):
            raise ValueError(
                f"max_visual_overlays must be an int in [1, 4], got {self.max_visual_overlays!r}."
            )
        if self.palette_mood not in ("editorial_light", "studio_dark"):
            raise ValueError(f"Unsupported palette_mood: {self.palette_mood!r}.")
        _check_float(self.default_sfx_duration_seconds, "default_sfx_duration_seconds", 0.5, 5.0)
        _check_float(
            self.default_broll_duration_seconds, "default_broll_duration_seconds", 1.0, 10.0
        )

    @property
    def has_active_modalities(self) -> bool:
        """Return `True` when enrichment is enabled with at least one modality active."""
        return self.enabled and (self.enable_keyframes or self.enable_broll or self.enable_sfx)


# Planned visual overlay job paired with its typed image or video worker request.
@dataclass(frozen=True)
class PlannedVisualJob:
    """Deterministic keyframe or B-roll job bound to a single beat window."""

    beat_id: str
    kind: Literal["keyframe", "broll"]
    mode: OverlayMode
    ken_burns: bool
    opacity: float
    start_seconds: float
    end_seconds: float
    visual_request: VisualAssetRequest | None = None
    video_request: VideoClipRequest | None = None


# Immutable enrichment plan produced before any network or disk I/O occurs.
@dataclass(frozen=True)
class MediaEnrichmentPlan:
    """Pure deterministic batch of visual and SFX jobs for one scene run."""

    brief_id: str
    scene_id: str
    worker_profile_id: str
    visual_jobs: tuple[PlannedVisualJob, ...]
    sfx_requests: tuple[SfxAssetRequest, ...]


# Strip quoted titles, numeric ratios, UI chrome, and layout jargon so FLUX avoids baked-in text.
def _sanitize_diffusion_prompt(base_text: str) -> str:
    """Abstract UI-chrome triggers and strip text/ratio/layout tokens before diffusion."""
    cleaned = _DOUBLE_QUOTED_RE.sub(" ", base_text)
    cleaned = _SINGLE_QUOTED_RE.sub(" ", cleaned)
    cleaned = _NUMERIC_RATIO_RE.sub(" ", cleaned)
    # Strip sub-chrome phrases first, then abstract container chrome into optical glass metaphors.
    cleaned = _UI_CHROME_ELEMENT_RE.sub(" ", cleaned)
    replaced_container = False

    def _abstract_container(_match: re.Match[str]) -> str:
        nonlocal replaced_container
        if replaced_container:
            return " "
        replaced_container = True
        return " layered optical glass prism "

    cleaned = _UI_CHROME_CONTAINER_RE.sub(_abstract_container, cleaned)
    cleaned = _UI_LAYOUT_WORD_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s*[,;:/-]+\s*(?=[,.;:/-]|$)", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ,;:/-.")
    return cleaned or "isometric technical architecture mechanism"


# Collapse multiline text and append grounded mood/mode/aspect/anti-chrome framing rules.
def _compose_prompt(
    base_text: str,
    config: MediaEnrichmentConfig,
    aspect: AspectProfile,
    mode: OverlayMode = "pip_card",
    *,
    broll_preset_id: str | None = None,
) -> str:
    """Combine sanitized cue/intent text and optional Bucket B optical template for diffusion."""
    cleaned = _sanitize_diffusion_prompt(base_text)
    # Apply optional PR #47 Bucket B camera template and re-sanitize before FLUX diffusion.
    if broll_preset_id:
        resolved_broll = resolve_palette_broll_preset(broll_preset_id, config.palette_mood)
        templated = render_broll_preset_prompt(resolved_broll, cleaned)
        if templated:
            cleaned = _sanitize_diffusion_prompt(templated)
    return (
        f"{cleaned}. {_MOOD_SUFFIX[config.palette_mood]}, "
        f"{_MODE_SUFFIX[mode]}, {_ASPECT_SUFFIX[aspect]}, "
        f"{_ANTI_CHROME_SUFFIX}"
    )


# Resolve `(start_seconds, end_seconds)` per beat, falling back to even slices.
def _resolve_beat_spans(
    beats: Sequence[SceneBeatSpec], alignment: AlignmentTrack
) -> dict[str, tuple[float, float]]:
    """Resolve timing windows per `beat_id`, falling back to equal duration slices."""
    if alignment.beat_spans:
        return {
            s.beat_id: (float(s.start_seconds), float(s.end_seconds)) for s in alignment.beat_spans
        }
    # Distribute total narration duration evenly when explicit beat_spans are absent.
    total = float(alignment.total_duration_seconds)
    count = len(beats)
    if count == 0 or total <= 0.0:
        return {}
    slice_s = total / count
    return {
        beat.beat_id: (round(idx * slice_s, 3), round((idx + 1) * slice_s, 3))
        for idx, beat in enumerate(beats)
    }


# Select visual modality, overlay mode, and prompt source for one storyboard beat.
def _select_visual_job(
    idx: int,
    beat: SceneBeatSpec,
    blueprint: SceneBlueprint,
    config: MediaEnrichmentConfig,
    span: tuple[float, float],
    kf_size: tuple[int, int],
    br_size: tuple[int, int],
    output_dir: str | None,
) -> PlannedVisualJob | None:
    """Build a `PlannedVisualJob` for one beat when eligible and enabled."""
    start_s, end_s = span
    cue = beat.media_cue
    kind: Literal["keyframe", "broll"] | None = None
    mode: OverlayMode = "pip_card"
    ken_burns = False
    opacity = 1.0
    prompt_src = beat.visual_intent

    # Explicit Stage A `media_cue` overrides automatic archetype selection.
    if cue is not None and cue.kind in ("keyframe", "broll"):
        allowed = (cue.kind == "keyframe" and config.enable_keyframes) or (
            cue.kind == "broll" and config.enable_broll
        )
        if allowed:
            kind, mode, ken_burns, opacity = cue.kind, cue.mode, cue.ken_burns, cue.opacity
            prompt_src = cue.prompt
            # Promote Remotion backdrop cues capped at 0.5 by BeatMediaCue validation to 0.92.
            if (
                blueprint.visual_style == VisualStyle.REMOTION_MOTION
                and mode == "backdrop"
                and opacity >= 0.45
            ):
                opacity = _REMOTION_BACKDROP_OPACITY
    elif idx == 0 or beat.visual_archetype == "callout":
        # Hook/callout beats prefer backdrop keyframes for Remotion, PiP cards for Manim.
        if config.enable_keyframes:
            kind = "keyframe"
            if blueprint.visual_style == VisualStyle.REMOTION_MOTION:
                mode, ken_burns, opacity = "backdrop", True, _REMOTION_BACKDROP_OPACITY
        elif (
            config.enable_broll
            and blueprint.visual_style == VisualStyle.REMOTION_MOTION
            and not beat.code_snippet
            and not beat.math_tex
        ):
            # Remotion BackdropMediaLayer supports muted B-roll when keyframes are off.
            kind = "broll"
            mode, ken_burns, opacity = "backdrop", True, _REMOTION_BACKDROP_OPACITY
    elif (
        not beat.code_snippet
        and not beat.math_tex
        and beat.visual_archetype in _ELIGIBLE_ARCHETYPES
    ):
        # Narrative non-code beats prefer animated B-roll when enabled, else keyframe.
        if config.enable_broll:
            kind = "broll"
        elif config.enable_keyframes:
            kind = "keyframe"
        if kind is not None and blueprint.visual_style == VisualStyle.REMOTION_MOTION:
            mode, ken_burns, opacity = "pip_card", True, 1.0

    if kind is None:
        return None
    seed = derive_media_seed(blueprint.brief_id, blueprint.scene_id, beat.beat_id)
    broll_preset = cue.broll_preset_id if cue is not None else None
    prompt = _compose_prompt(
        prompt_src, config, blueprint.aspect_profile, mode, broll_preset_id=broll_preset
    )
    if kind == "keyframe":
        # Match pip_card generation aspect ratio to its split-pane slot to avoid cropping.
        req_kf_size = (
            _PIP_KEYFRAME_DIMS[blueprint.aspect_profile] if mode == "pip_card" else kf_size
        )
        req_v = VisualAssetRequest(
            beat_id=beat.beat_id,
            prompt=prompt,
            aspect_profile=blueprint.aspect_profile,
            width=req_kf_size[0],
            height=req_kf_size[1],
            seed=seed,
            negative_prompt=DEFAULT_NEGATIVE_PROMPT,
            output_dir=output_dir,
        )
        return PlannedVisualJob(
            beat.beat_id, "keyframe", mode, ken_burns, opacity, start_s, end_s, req_v, None
        )
    # Clamp B-roll duration inside VideoClipRequest's valid `[1.0, 12.0]` interval.
    dur = round(min(config.default_broll_duration_seconds, max(1.0, end_s - start_s)), 2)
    dur = max(1.0, min(12.0, dur))
    req_b = VideoClipRequest(
        beat_id=beat.beat_id,
        prompt=prompt,
        aspect_profile=blueprint.aspect_profile,
        width=br_size[0],
        height=br_size[1],
        duration_seconds=dur,
        seed=seed,
        fps=24,
        negative_prompt=DEFAULT_NEGATIVE_PROMPT,
        output_dir=output_dir,
    )
    return PlannedVisualJob(
        beat.beat_id, "broll", mode, ken_burns, opacity, start_s, end_s, None, req_b
    )


# Pure deterministic planner implementing Approved Option 1 prompt derivation.
def plan_media_enrichment(
    blueprint: SceneBlueprint,
    alignment: AlignmentTrack,
    config: MediaEnrichmentConfig,
    *,
    output_dir: str | None = None,
) -> MediaEnrichmentPlan:
    """Build a deterministic, text-free `MediaEnrichmentPlan` without I/O.

    Args:
        blueprint: Language-neutral `SceneBlueprint` supplying beat intents and cues.
        alignment: Locale-specific `AlignmentTrack` supplying beat timing spans.
        config: Active `MediaEnrichmentConfig` controlling modalities and caps.
        output_dir: Optional directory propagated into worker request DTOs.

    Returns:
        Frozen `MediaEnrichmentPlan` (empty when no modalities are active).
    """
    if not config.has_active_modalities:
        return MediaEnrichmentPlan(
            blueprint.brief_id, blueprint.scene_id, config.worker_profile_id, (), ()
        )
    spans = _resolve_beat_spans(blueprint.beats, alignment)
    kf_size, br_size = _DIMS_BY_ASPECT[blueprint.aspect_profile]
    eligible_beats: list[tuple[int, SceneBeatSpec, tuple[float, float]]] = []
    for idx, beat in enumerate(blueprint.beats):
        span = spans.get(beat.beat_id)
        if span is not None and (span[1] - span[0]) >= _MIN_SPAN_SECONDS:
            eligible_beats.append((idx, beat, span))

    # Two-pass visual selection: reserve explicit Stage A cues before heuristic backfill.
    selected_visual: dict[int, PlannedVisualJob] = {}
    for idx, beat, span in eligible_beats:
        if len(selected_visual) >= config.max_visual_overlays:
            break
        if beat.media_cue is not None and beat.media_cue.kind in ("keyframe", "broll"):
            job = _select_visual_job(
                idx, beat, blueprint, config, span, kf_size, br_size, output_dir
            )
            if job is not None:
                selected_visual[idx] = job
    for idx, beat, span in eligible_beats:
        if len(selected_visual) >= config.max_visual_overlays:
            break
        if idx in selected_visual:
            continue
        job = _select_visual_job(idx, beat, blueprint, config, span, kf_size, br_size, output_dir)
        if job is not None:
            selected_visual[idx] = job
    visual_jobs = [selected_visual[i] for i in sorted(selected_visual)]

    # Two-pass SFX selection: reserve explicit Stage A SFX cues before transition defaults.
    selected_sfx: dict[int, SfxAssetRequest] = {}
    if config.enable_sfx:
        for idx, beat, span in eligible_beats:
            if len(selected_sfx) >= _MAX_SFX_CUES:
                break
            cue = beat.media_cue
            if cue is not None and cue.kind == "sfx":
                sfx_seed = derive_media_seed(
                    blueprint.brief_id, blueprint.scene_id, beat.beat_id, variant=1
                )
                selected_sfx[idx] = SfxAssetRequest(
                    beat_id=beat.beat_id,
                    prompt=cue.prompt,
                    duration_seconds=config.default_sfx_duration_seconds,
                    seed=sfx_seed,
                    cue_time_seconds=span[0],
                    output_dir=output_dir,
                )
        for idx, beat, span in eligible_beats:
            if len(selected_sfx) >= _MAX_SFX_CUES:
                break
            if idx in selected_sfx:
                continue
            sfx_prompt = (
                "subtle soft minimalist intro chime transition"
                if idx == 0
                else "subtle clean airy slide transition whoosh"
                if idx <= 2
                else None
            )
            if sfx_prompt is not None:
                # Use variant=1 so SFX seed never collides with visual seed for same beat.
                sfx_seed = derive_media_seed(
                    blueprint.brief_id, blueprint.scene_id, beat.beat_id, variant=1
                )
                selected_sfx[idx] = SfxAssetRequest(
                    beat_id=beat.beat_id,
                    prompt=sfx_prompt,
                    duration_seconds=config.default_sfx_duration_seconds,
                    seed=sfx_seed,
                    cue_time_seconds=span[0],
                    output_dir=output_dir,
                )
    sfx_reqs = [selected_sfx[i] for i in sorted(selected_sfx)]

    return MediaEnrichmentPlan(
        brief_id=blueprint.brief_id,
        scene_id=blueprint.scene_id,
        worker_profile_id=config.worker_profile_id,
        visual_jobs=tuple(visual_jobs),
        sfx_requests=tuple(sfx_reqs),
    )


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "MediaEnrichmentConfig",
    "MediaEnrichmentPlan",
    "PlannedVisualJob",
    "plan_media_enrichment",
]
