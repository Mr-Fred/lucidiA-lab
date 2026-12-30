"""Hermetic unit tests for pure long-form episode contracts (`src.studio.episode_models`)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from pydantic import ValidationError

from src.curation.content_models import VideoFormat
from src.curation.synthesis_brief import SynthesisBrief, verify_brief_integrity
from src.studio.episode_models import (
    ChapterArtifact,
    ChapterBrief,
    EpisodeConfig,
    EpisodeManifest,
    EpisodePlan,
    EpisodeStyleSheet,
    build_chapter_synthesis_brief,
)
from src.studio.models import AspectProfile, VisualStyle


# Construct a SHA-256-verified SynthesisBrief fixture representing a Context A handoff.
def _make_source_brief() -> SynthesisBrief:
    """Build a checksum-verified sample `SynthesisBrief` for episode tests."""
    unsigned: dict[str, Any] = {
        "audience_profile_id": "developers_global_v1",
        "brief_id": "brief-moe-serving",
        "cc_by_attribution_lines": ["Source: Google Developers Blog (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "learner_angles_by_locale": {"en-US": "Explain disaggregated MoE inference."},
        "merged_source_markdown": "# Disaggregated Serving\n\nPrefill and decode scale separately.",
        "preserved_tech_terms": ["MoE", "KV-Cache"],
        "primary_url": "https://developers.googleblog.com/en/disaggregated-moe",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": VideoFormat.DUAL_FUNNEL.value,
        "target_locales": ["en-US"],
    }
    canon = json.dumps(unsigned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    unsigned["brief_sha256"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return SynthesisBrief.model_validate(unsigned)


# Build a shared EpisodeStyleSheet fixture with deliberate duplicate term for dedupe testing.
def _make_style_sheet() -> EpisodeStyleSheet:
    """Build a valid locked `EpisodeStyleSheet`."""
    return EpisodeStyleSheet(
        palette_name="editorial_light",
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        locale="en-US",
        voice_id="af_heart",
        attribution_footer="Source: Google Developers Blog (CC-BY-4.0)",
        preserved_tech_terms=("MoE", "KV-Cache", "MoE"),
        art_direction_seed="Clean ceramic architectural hardware blocks with cobalt optical lines",
    )


# Generate four distinct chapter briefs with configurable durations and mixed engines.
def _make_chapters(
    durations: tuple[float, ...] = (55.0, 60.0, 60.0, 55.0),
) -> tuple[ChapterBrief, ...]:
    """Build four distinct chapter briefs with configurable durations."""
    titles = (
        "Why Prefill and Decode Collide on Shared GPUs",
        "Separating Prefill Compute From Decode Memory",
        "Streaming KV-Cache Across High-Speed Interconnects",
        "Production Throughput Gains and Latency Tradeoffs",
    )
    return tuple(
        ChapterBrief(
            chapter_id=f"ch{idx:02d}_topic",
            chapter_index=idx,
            title=titles[idx - 1],
            target_duration_seconds=dur,
            source_excerpt=f"Detailed technical excerpt for chapter {idx}.",
            key_points=(f"Point A for chapter {idx}", f"Point B for chapter {idx}"),
            transition_from_prev="" if idx == 1 else f"Building on chapter {idx - 1}.",
            transition_to_next=(
                "" if idx == len(durations) else f"Next we explore chapter {idx + 1}."
            ),
            recommended_visual_style=(
                VisualStyle.MANIM_TECHNICAL if idx == 3 else VisualStyle.REMOTION_MOTION
            ),
        )
        for idx, dur in enumerate(durations, start=1)
    )


# Verify valid EpisodePlan construction and deterministic chapter SynthesisBrief materialization.
def test_episode_plan_valid_and_chapter_brief_materialization() -> None:
    """Valid 4-chapter EpisodePlan builds checksum-verified chapter SynthesisBriefs."""
    style = _make_style_sheet()
    # Deduplicated technical terms preserve first-seen ordering.
    assert style.preserved_tech_terms == ("MoE", "KV-Cache")
    plan = EpisodePlan(
        episode_id="moe-serving-ep01",
        title="Disaggregated Serving for Hybrid MoE Models",
        target_total_seconds=240.0,
        style_sheet=style,
        chapters=_make_chapters((55.0, 60.0, 60.0, 55.0)),
    )
    assert len(plan.chapters) == 4
    assert plan.chapters[2].recommended_visual_style == VisualStyle.MANIM_TECHNICAL

    # Materialize Chapter 2 as a standalone checksum-verified SynthesisBrief.
    source = _make_source_brief()
    ch2_brief = build_chapter_synthesis_brief(source, plan, plan.chapters[1])
    assert verify_brief_integrity(ch2_brief) is True
    assert ch2_brief.brief_id == "moe-serving-ep01-ch02_topic"
    assert ch2_brief.target_locales == ("en-US",)
    assert "Opening handoff from previous chapter" in ch2_brief.merged_source_markdown
    assert "Closing handoff to next chapter" in ch2_brief.merged_source_markdown
    assert plan.style_sheet.art_direction_seed in ch2_brief.merged_source_markdown


# Verify deterministic rejection of +/-15% duration drift, duplicate topics, and extra fields.
def test_episode_plan_enforces_duration_sum_tolerance_and_uniqueness() -> None:
    """Reject plans exceeding +/-15% duration sum, duplicate topics, or extra fields."""
    style = _make_style_sheet()
    # Sum = 160s is below 240s * 0.85 = 204s.
    with pytest.raises(ValidationError, match=r"\+/-15%"):
        EpisodePlan(
            episode_id="too-short-ep",
            title="Too Short Episode",
            target_total_seconds=240.0,
            style_sheet=style,
            chapters=_make_chapters((40.0, 40.0, 40.0, 40.0)),
        )

    # Sum = 290s exceeds 240s * 1.15 = 276s.
    with pytest.raises(ValidationError, match=r"\+/-15%"):
        EpisodePlan(
            episode_id="too-long-ep",
            title="Too Long Episode",
            target_total_seconds=240.0,
            style_sheet=style,
            chapters=_make_chapters((75.0, 75.0, 70.0, 70.0)),
        )

    # Duplicate core topics across chapters must be rejected.
    chs = list(_make_chapters((60.0, 60.0, 60.0, 60.0)))
    chs[2] = chs[2].model_copy(
        update={"title": "Separating Prefill Compute From Decode Memory Pools"}
    )
    with pytest.raises(ValidationError, match="duplicate the same core topic"):
        EpisodePlan(
            episode_id="dup-topic-ep",
            title="Duplicate Topic Episode",
            target_total_seconds=240.0,
            style_sheet=style,
            chapters=tuple(chs),
        )

    # Extra unknown fields are rejected via ConfigDict(extra="forbid").
    with pytest.raises(ValidationError):
        EpisodeConfig.model_validate({"target_total_seconds": 240.0, "ollama_hint": "forbidden"})

    # Non-sequential chapter_index is rejected.
    bad_idx = list(_make_chapters((60.0, 60.0, 60.0, 60.0)))
    bad_idx[1] = bad_idx[1].model_copy(update={"chapter_index": 5})
    with pytest.raises(ValidationError, match="expected sequential index 2"):
        EpisodePlan(
            episode_id="bad-idx-ep",
            title="Bad Index Episode",
            target_total_seconds=240.0,
            style_sheet=style,
            chapters=tuple(bad_idx),
        )


# Verify strict immutable contracts for ChapterArtifact and EpisodeManifest outputs.
def test_chapter_artifact_and_episode_manifest_contracts() -> None:
    """Validate ChapterArtifact and EpisodeManifest strict immutable schemas."""
    # Construct two approved chapter artifacts for manifest assembly.
    art1 = ChapterArtifact(
        chapter_id="ch01_intro",
        chapter_index=1,
        raw_video_path="/tmp/ch1.mp4",
        raw_audio_path="/tmp/ch1.wav",
        subtitle_path="/tmp/ch1.srt",
        duration_seconds=52.5,
        gate_a_passed=True,
        gate_b_verdict="APPROVE",
        cost_usd=0.0,
    )
    art2 = ChapterArtifact(
        chapter_id="ch02_arch",
        chapter_index=2,
        raw_video_path="/tmp/ch2.mp4",
        raw_audio_path="/tmp/ch2.wav",
        subtitle_path="/tmp/ch2.srt",
        duration_seconds=58.0,
        gate_a_passed=True,
        gate_b_verdict="APPROVE",
        cost_usd=0.0,
    )
    # Bundle approved chapters into a final QA-passing EpisodeManifest.
    manifest = EpisodeManifest(
        episode_id="ep-01",
        title="Episode One",
        final_mp4_path="/tmp/ep01.mp4",
        subtitle_path="/tmp/ep01.srt",
        duration_seconds=110.15,
        chapters=(art1, art2),
        blackdetect_count=0,
        silencedetect_count=0,
        total_cost_usd=0.0,
    )
    assert manifest.blackdetect_count == 0
    assert len(manifest.chapters) == 2


# PR #53 Slice 1a: verify chapter brief and smoke brief propagate & hash content_archetype.
def test_pr53_chapter_brief_and_smoke_brief_archetype_hashing() -> None:
    """Verify non-default archetype propagation in chapters and PR #53 hashing in smoke briefs."""
    from src.adapters.studio_cli_runner import build_smoke_brief
    from src.curation.content_models import ContentArchetype
    from src.curation.synthesis_brief import compute_brief_sha256

    # Build a non-default HOW_TO_TUTORIAL parent brief and propagate into a chapter brief.
    unsigned = {
        "audience_profile_id": "francophone_africa_v1",
        "brief_id": "brief-tut-ep",
        "cc_by_attribution_lines": ["Source: Chrome Developers (CC-BY-4.0)"],
        "clustered_source_urls": [],
        "content_archetype": ContentArchetype.HOW_TO_TUTORIAL.value,
        "learner_angles_by_locale": {"en-US": "Step-by-step recipe"},
        "merged_source_markdown": "# View Transitions\n\nStep 1: install mock.",
        "preserved_tech_terms": ["View Transitions"],
        "primary_url": "https://developer.chrome.com/blog/view-transitions-mock",
        "schema_version": "1.0",
        "source_locale": "en-US",
        "target_format": "DUAL_FUNNEL",
        "target_locales": ["en-US"],
    }
    parent = SynthesisBrief.model_validate(
        {**unsigned, "brief_sha256": compute_brief_sha256(unsigned)}
    )
    plan = EpisodePlan(
        episode_id="ep-tut",
        title="Tutorial Episode",
        target_total_seconds=240.0,
        style_sheet=_make_style_sheet(),
        chapters=_make_chapters((60.0, 60.0, 60.0, 60.0)),
    )
    ch_brief = build_chapter_synthesis_brief(parent, plan, plan.chapters[0])
    assert ch_brief.content_archetype is ContentArchetype.HOW_TO_TUTORIAL
    assert verify_brief_integrity(ch_brief) is True

    # build_smoke_brief emits a PR #53 brief that hashes content_archetype cleanly.
    smoke = build_smoke_brief(["en-US"])
    assert smoke.content_archetype is ContentArchetype.CONCEPT_EXPLAINER
    assert verify_brief_integrity(smoke) is True
    assert smoke.brief_sha256 == compute_brief_sha256(
        smoke.model_dump(mode="json", exclude={"brief_sha256"})
    )
