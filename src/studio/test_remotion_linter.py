"""Co-located hermetic unit tests for `src.studio.remotion_linter` and kit parity."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path

from lucidia_manim_kit.palettes import EDITORIAL_LIGHT, STUDIO_DARK, SUPPORTED_LUCIDE_ICONS
from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.synthesis_brief import build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.studio import graph_artifacts
from src.studio import graph_state as gs
from src.studio.models import AspectProfile, VisualStyle
from src.studio.remotion_linter import REMOTION_KIT_EXPORTS, lint_remotion_source
from src.studio.scene_linter import lint_scene_candidate
from src.studio.static_guard import validate_js_scene_source

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REMOTION_KIT_DIR = _REPO_ROOT / "lucidia_remotion_kit" / "src" / "kit"
_DEFAULT_SCENE_PATH = _REPO_ROOT / "lucidia_remotion_kit" / "src" / "GeneratedScene.tsx"


# Parse runtime value exports (excluding `export type`) from `kit/index.ts`.
def _parse_kit_value_exports(index_ts: str) -> frozenset[str]:
    """Extract all non-type runtime export identifiers from a TS barrel file.

    Args:
        index_ts: Raw source contents of `lucidia_remotion_kit/src/kit/index.ts`.

    Returns:
        Frozenset of runtime exported symbol names.
    """
    names: set[str] = set()
    for match in re.finditer(r"^\s*export\s+(?!type\b)\{([^}]+)\}", index_ts, re.MULTILINE):
        for item in match.group(1).split(","):
            sym = item.strip()
            if sym:
                names.add(sym.split(" as ")[-1].strip())
    return frozenset(names)


# Parse a palette object literal from `tokens.ts` into a `{field: value}` mapping.
def _parse_ts_palette(tokens_ts: str, const_name: str) -> dict[str, str]:
    """Extract string field assignments for a named `LucidiaPalette` constant.

    Args:
        tokens_ts: Raw source contents of `lucidia_remotion_kit/src/kit/tokens.ts`.
        const_name: Exported palette constant name (`EDITORIAL_LIGHT` or `STUDIO_DARK`).

    Returns:
        Dictionary mapping each palette field name to its string value.
    """
    block = re.search(
        rf"export const {const_name}:\s*LucidiaPalette\s*=\s*\{{([^}}]+)\}};",
        tokens_ts,
    )
    assert block is not None, f"Missing palette {const_name} in tokens.ts"
    pairs = re.findall(r"""(\w+)\s*:\s*['"]([^'"]+)['"]""", block.group(1))
    return dict(pairs)


# Confirm valid multi-beat Remotion TSX and default kit scene both pass lint + guard.
def test_remotion_linter_accepts_valid_and_default_generated_scene() -> None:
    """Accept a valid TSX scene and real `GeneratedScene.tsx` through unified lint."""
    valid_tsx = (
        "// header='ignored inside comment'\n"
        "/* title='ignored block comment' */\n"
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { StageFrame, HeroCallout, createBeatClock, createStringLookup, "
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
        "direction={props.direction} fontFamily={props.fontFamily} "
        "header={t('b1_hdr')} progress={clock.progressAtFrame(frame)} "
        "attributionFooter={props.attributionFooter}>\n"
        "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
        "icon='cpu' title={t('b1_title')} subtitle={t('b1_sub')} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    report = lint_scene_candidate(
        valid_tsx,
        VisualStyle.REMOTION_MOTION,
        allowed_string_keys=("b1_hdr", "b1_title", "b1_sub"),
    )
    assert report.passed, f"Unexpected issues: {report.issues}"

    # Verify the checked-in kit entrypoint scene passes static guard and linter cleanly.
    default_src = _DEFAULT_SCENE_PATH.read_text(encoding="utf-8")
    validate_js_scene_source(default_src)
    default_keys = (
        "b1_badge",
        "b1_title",
        "b1_subtitle",
        "b2_header",
        "b2_c1_title",
        "b2_c1_body",
        "b2_c2_title",
        "b2_c2_body",
    )
    default_rep = lint_scene_candidate(
        default_src, VisualStyle.REMOTION_MOTION, allowed_string_keys=default_keys
    )
    assert default_rep.passed, f"Default GeneratedScene failed lint: {default_rep.issues}"


# Confirm live parity between Python constants and `lucidia_remotion_kit/` TS sources.
def test_remotion_kit_live_parity_exports_icons_and_palettes() -> None:
    """Keep `REMOTION_KIT_EXPORTS`, `SUPPORTED_LUCIDE_ICONS`, and palettes in sync."""
    # 1. Exact runtime export parity with `src/kit/index.ts` (16 symbols; BeatMediaAsset type-only).
    index_ts = (_REMOTION_KIT_DIR / "index.ts").read_text(encoding="utf-8")
    assert _parse_kit_value_exports(index_ts) == REMOTION_KIT_EXPORTS
    assert len(REMOTION_KIT_EXPORTS) == 16
    assert "MockupFrame" in REMOTION_KIT_EXPORTS
    assert "BeatMediaAsset" not in REMOTION_KIT_EXPORTS
    assert "BeatMediaAsset" in index_ts

    # 2. Exact Lucide icon union parity with `src/kit/icons.tsx`.
    icons_ts = (_REMOTION_KIT_DIR / "icons.tsx").read_text(encoding="utf-8")
    union_match = re.search(r"export type LucideIconName\s*=([^;]+);", icons_ts)
    assert union_match is not None
    ts_icons = frozenset(re.findall(r"""['"]([a-z_]+)['"]""", union_match.group(1)))
    assert ts_icons == SUPPORTED_LUCIDE_ICONS

    # 3. Exact 14-field palette parity with `lucidia_manim_kit/palettes.py`.
    tokens_ts = (_REMOTION_KIT_DIR / "tokens.ts").read_text(encoding="utf-8")
    for const_name, py_pal in (
        ("EDITORIAL_LIGHT", EDITORIAL_LIGHT),
        ("STUDIO_DARK", STUDIO_DARK),
    ):
        ts_pal = _parse_ts_palette(tokens_ts, const_name)
        py_dict = dataclasses.asdict(py_pal)
        assert ts_pal == py_dict, f"Palette drift on {const_name}: {ts_pal} != {py_dict}"


# Confirm every Remotion linter rule catches invalid scenes with `[L<n>]` diagnostics.
def test_remotion_linter_rejects_imports_exports_keys_prose_icons_motion_and_r3() -> None:
    """Verify deterministic rejection across all 8 Remotion lint check categories."""
    bad_tsx = (
        "import React from 'react';\n"
        "import axios from 'axios';\n"
        "import '../secret';\n"
        "import { FakeWidget } from './kit';\n"
        "export const OtherName = () => {\n"
        "  const a = props.strings['missing.key'];\n"
        "  const b = strings.get('bad.get');\n"
        "  const c = t('bad.t');\n"
        "  return (\n"
        "    <StageFrame header={t('dup_k')}>\n"
        "      <HeroCallout title='Hardcoded Hero' icon='banana' subtitle={t('dup_k')} />\n"
        "      <span>Raw JSX Prose</span>\n"
        "    </StageFrame>\n"
        "  ;\n"
        "};\n"
    )
    # Confirm all 8 Remotion lint categories emit deterministic `[L<n>]` errors.
    issues = lint_remotion_source(bad_tsx, allowed_string_keys=("dup_k",))
    joined = "\n".join(issues)
    assert "Disallowed import 'axios'" in joined
    assert "Disallowed side-effect import '../secret'" in joined
    assert "Unknown kit export 'FakeWidget'" in joined
    assert "must export `GeneratedScene`" in joined
    assert "Unmatched closing delimiter" in joined or "Unclosed delimiter" in joined
    assert "Bad key 'missing.key'" in joined
    assert "Bad key 'bad.get'" in joined
    assert "Bad key 'bad.t'" in joined
    assert "Hardcoded UI string 'Hardcoded Hero'" in joined
    assert "Hardcoded JSX text 'Raw JSX Prose'" in joined
    assert "Unknown Lucide icon 'banana'" in joined
    assert "Duplicate header-vs-body text (strings['dup_k'])" in joined

    # Separate static scene lacking any motion token must fail motion presence check.
    static_tsx = (
        "import React from 'react';\nexport const GeneratedScene = () => { return <div />; };\n"
    )
    static_issues = lint_remotion_source(static_tsx, allowed_string_keys=())
    assert any("Static Remotion scene detected" in msg for msg in static_issues)

    # Disallowed JS security construct fails via static_guard before Remotion linter runs.
    unsafe_tsx = "import { useCurrentFrame } from 'remotion';\nfetch('https://evil.example');\n"
    unsafe_rep = lint_scene_candidate(unsafe_tsx, VisualStyle.REMOTION_MOTION)
    assert not unsafe_rep.passed
    assert any("fetch API call" in msg for msg in unsafe_rep.issues)


# Confirm `graph_artifacts.snapshot_scene_coder` picks style-aware filename and MIME type.
def test_graph_artifacts_snapshot_scene_coder_uses_style_extension() -> None:
    """Persist `scene.tsx` for Remotion, `scene.js` for Canvas, and `scene.py` for Manim."""
    cases = (
        (VisualStyle.REMOTION_MOTION, "fr-FR/scene.tsx", "text/tsx", "export default () => null;"),
        (VisualStyle.CANVAS_THEATER, "fr-FR/scene.js", "text/javascript", "export const x = 1;"),
        (VisualStyle.MANIM_TECHNICAL, "fr-FR/scene.py", "text/x-python", "class S: pass\n"),
    )

    async def _run() -> None:
        """Persist one snapshot per `VisualStyle` and verify ref metadata."""
        # Build a minimal checksum-verified brief satisfying StudioRunState invariants.
        item = ContentItem(
            item_id="item-rem-1",
            source_id="src-rem",
            canonical_url="https://example.org/rem",
            source_locale="en-US",
            title="Remotion Demo",
            lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
            latest_content_sha256="a" * 64,
            simhash_64="0" * 16,
            attribution_text="Lucidia Lab (CC-BY-4.0)",
            discovered_at="2026-12-23T00:00:00Z",
            updated_at="2026-12-23T00:00:00Z",
        )
        ev = TriageEvaluation(
            eval_id="eval-rem-1",
            item_id="item-rem-1",
            revision_id="rev-rem-1",
            audience_profile_id="francophone_africa_v1",
            scores=TriageScores(
                conceptual_depth=85,
                visual_explainability=90,
                learner_relevance=85,
                language_gap=80,
                hook_strength=85,
            ),
            weighted_score=85.5,
            recommended_format=VideoFormat.SHORT_ONLY,
            next_state=ContentState.APPROVED_FOR_SYNTHESIS,
            learner_angles_by_locale={"fr-FR": "Demo Remotion"},
            rationale="Clear motion graphics topic.",
            model_name="gemini-3.8-flash",
            evaluated_at="2026-12-23T00:00:00Z",
        )
        brief = build_synthesis_brief(
            brief_id="brief-art",
            primary_item=item,
            evaluation=ev,
            clustered_items=(),
            target_locales=("fr-FR",),
            target_format=VideoFormat.SHORT_ONLY,
            merged_source_markdown="Remotion motion graphics sample.",
            preserved_tech_terms=("Remotion",),
        )
        # Assert each VisualStyle writes its matching filename and MIME type.
        for style, expected_name, expected_mime, src in cases:
            store = FakeArtifactStorePort()
            run = gs.StudioRunState(
                session_id=f"sess-{style.value.lower()}",
                brief=brief,
                reviews_dir="data/studio/reviews",
                visual_style=style,
                aspect_profile=AspectProfile.LANDSCAPE_16X9,
                profile_id="local_l4_v2",
            )
            buf = gs.LocaleBuffer(locale="fr-FR")
            await graph_artifacts.snapshot_scene_coder(
                store, run, buf, source=src, attempt=1, status="generated"
            )
            assert len(buf.artifact_refs) == 1
            ref = buf.artifact_refs[0]
            assert ref.filename == expected_name
            assert ref.mime_type == expected_mime
            loaded = await store.load_bytes(session_id=run.session_id, filename=expected_name)
            assert loaded == (src.encode("utf-8"), expected_mime)

    asyncio.run(_run())


# Regression tests for Zero-Trust audit findings in linter, kit, and license boundary.
def test_remotion_zero_trust_audit_regressions() -> None:
    """Block chained/re-exported/media imports, object prose, `>` prop quotes, and verify kit."""
    audit_bad_tsx = (
        "import React from 'react';\n"
        "import * as R from 'remotion';\n"
        "import { Audio, IFrame, Img, OffthreadVideo, Video } from 'remotion';\n"
        "const x = 1; import evil from 'axios';\n"
        "import bad from './kit/..\\\\secret';\n"
        "export * from '@remotion/cli';\n"
        "export const GeneratedScene = () => (\n"
        "  <StageFrame attributionFooter='A -> B' header={t('dup_k')}>\n"
        "    <FeatureGrid cards={[{ id: 'api_gateway_node', title: 'Hardcoded Title', "
        "body: 'Hardcoded Body' }]} />\n"
        "    <HeroCallout title={t('dup_k')} />\n"
        "  </StageFrame>\n"
        ");\n"
    )
    # Confirm every bypass vector from the audit emits a deterministic diagnostic.
    issues = lint_remotion_source(audit_bad_tsx, allowed_string_keys=("dup_k",))
    joined = "\n".join(issues)
    for media_sym in ("Audio", "IFrame", "Img", "OffthreadVideo", "Video"):
        assert f"Forbidden Remotion media import {media_sym!r}" in joined
    assert "Namespace import from 'remotion' is forbidden" in joined
    assert "Disallowed import 'axios'" in joined
    assert "Disallowed import './kit/.." in joined and "secret'" in joined
    assert "Disallowed re-export '@remotion/cli'" in joined
    assert "Hardcoded UI string 'Hardcoded Title' in object property title:" in joined
    assert "Hardcoded UI string 'Hardcoded Body' in object property body:" in joined
    assert "api_gateway_node" not in joined
    assert "Duplicate header-vs-body text (strings['dup_k'])" in joined

    # Verify all 15 TS/TSX kit files carry `@fileoverview` and >= 5% comment lines.
    kit_root = _REPO_ROOT / "lucidia_remotion_kit"
    ts_files = sorted(
        p
        for p in kit_root.rglob("*")
        if p.suffix in {".ts", ".tsx"} and "node_modules" not in p.parts
    )
    assert len(ts_files) == 16
    for ts_file in ts_files:
        text = ts_file.read_text(encoding="utf-8")
        assert "@fileoverview" in text, f"Missing @fileoverview in {ts_file}"
        non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
        cmt = sum(1 for ln in non_empty if ln.startswith(("//", "/*", "*", "*/", "{/*")))
        assert cmt / len(non_empty) >= 0.05, f"{ts_file.name}: {cmt}/{len(non_empty)} < 5%"

    # Keep KineticCaptions internal to Root.tsx (never re-exported from kit/index.ts).
    root_ts = (kit_root / "src" / "Root.tsx").read_text(encoding="utf-8")
    index_ts = (_REMOTION_KIT_DIR / "index.ts").read_text(encoding="utf-8")
    assert "KineticCaptions" in root_ts
    assert "KineticCaptions" not in index_ts

    # Verify NFC beat clock, LTR CodeWindow isolation, RTL FlowDiagram arrow, Shorts lift, license.
    tokens_ts = (_REMOTION_KIT_DIR / "tokens.ts").read_text(encoding="utf-8")
    assert '.normalize("NFC")' in tokens_ts
    assert "wordFrameInBeat" in tokens_ts and "toLocalFrame" in tokens_ts
    comps_ts = (
        (_REMOTION_KIT_DIR / "components.tsx").read_text(encoding="utf-8")
        + (_REMOTION_KIT_DIR / "FlowDiagram.tsx").read_text(encoding="utf-8")
        + (_REMOTION_KIT_DIR / "CodeAndMetrics.tsx").read_text(encoding="utf-8")
    )
    assert 'dir="ltr"' in comps_ts and 'unicodeBidi: "isolate"' in comps_ts
    assert "scaleX(-1)" in comps_ts
    assert "Math.sin(" not in comps_ts
    mockup_ts = (_REMOTION_KIT_DIR / "MockupFrame.tsx").read_text(encoding="utf-8")
    assert "export const MockupFrame" in mockup_ts and "Math.sin(" not in mockup_ts
    assert "leftTone?: ComparisonTone;" in comps_ts and "rightTone?: ComparisonTone;" in comps_ts
    assert "<circle" in comps_ts and "packetX" in comps_ts
    stage_ts = (_REMOTION_KIT_DIR / "StageFrame.tsx").read_text(encoding="utf-8")
    assert "bottomChromeOffset" in stage_ts
    assert "cameraMove?: CameraMovePreset;" in stage_ts
    assert "atmosphere?: AtmospherePreset;" in stage_ts
    motion_ts = (_REMOTION_KIT_DIR / "motionPresets.ts").read_text(encoding="utf-8")
    ambient_ts = (_REMOTION_KIT_DIR / "AmbientBackdrop.tsx").read_text(encoding="utf-8")
    assert "Math.sin(" not in motion_ts and "Math.sin(" not in ambient_ts
    assert "spotlightStyle?: SpotlightStyle;" in comps_ts
    assert "animateNumbers?: boolean;" in comps_ts
    assert "AmbientBackdrop" not in index_ts and "CornerBrackets" not in index_ts
    pkg_json = (kit_root / "package.json").read_text(encoding="utf-8")
    design_md = (
        _REPO_ROOT / "docs" / "designs" / "0011-phase3-remotion-motion-engine.md"
    ).read_text(encoding="utf-8")
    assert "https://remotion.dev/license" in pkg_json
    assert "https://remotion.dev/license" in design_md


# Confirm _check_icons rejects JSX elements and invalid object-literal icon names.
def test_remotion_linter_rejects_jsx_icon_props_and_bad_object_icons() -> None:
    """Reject `<LucideGlyph />` inside icon props and invalid object-literal icon strings."""
    bad_jsx_icons_tsx = (
        "import React from 'react';\n"
        "import { ComparisonSplit, FeatureGrid, FlowDiagram, HeroCallout, LucideGlyph, "
        "StageFrame, createStringLookup } from './kit';\n"
        "export const GeneratedScene = (props: any) => {\n"
        "  const t = createStringLookup(props.strings);\n"
        "  return (\n"
        "    <StageFrame palette={props.palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} fontFamily={props.fontFamily} progress={0.5} "
        "attributionFooter={props.attributionFooter}>\n"
        "      <HeroCallout icon={<LucideGlyph name='cpu' />} title={t('k1')} />\n"
        "      <ComparisonSplit leftIcon={<LucideGlyph name='alert' />} "
        "rightIcon={<LucideGlyph name='check' />} leftTitle={t('k1')} rightTitle={t('k2')} />\n"
        "      <FeatureGrid cards={[{ title: t('k1'), body: t('k2'), "
        "icon: <LucideGlyph name='layers' /> }]} />\n"
        "      <FlowDiagram nodes={[{ id: 'n1', label: t('k1'), "
        "icon: <LucideGlyph name='database' /> }]} edges={[]} />\n"
        "      <FeatureGrid cards={[{ title: t('k1'), body: t('k2'), icon: 'rocket' }]} />\n"
        "    </StageFrame>\n"
        "  );\n"
        "};\n"
    )
    # Every JSX element icon prop and unknown object-literal icon must emit a diagnostic.
    issues = lint_remotion_source(bad_jsx_icons_tsx, allowed_string_keys=("k1", "k2"))
    joined = "\n".join(issues)
    assert "Icon prop 'icon' expects a plain LucideIconName string" in joined
    assert "Icon prop 'leftIcon' expects a plain LucideIconName string" in joined
    assert "Icon prop 'rightIcon' expects a plain LucideIconName string" in joined
    assert "Unknown Lucide icon 'rocket'" in joined
    assert len([m for m in issues if "expects a plain LucideIconName string" in m]) == 5

    # Valid string literal icon forms (attribute, JSX braced string, object property) still pass.
    valid_tsx = (
        "import React from 'react';\n"
        "import { FeatureGrid, HeroCallout, StageFrame, createStringLookup } from './kit';\n"
        "export const GeneratedScene = (props: any) => {\n"
        "  const t = createStringLookup(props.strings);\n"
        "  return (\n"
        "    <StageFrame palette={props.palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} fontFamily={props.fontFamily} progress={0.5} "
        "attributionFooter={props.attributionFooter}>\n"
        "      <HeroCallout icon='cpu' title={t('k1')} />\n"
        "      <HeroCallout icon={'clock'} title={t('k2')} />\n"
        "      <FeatureGrid cards={[{ title: t('k1'), body: t('k2'), icon: 'layers' }]} />\n"
        "    </StageFrame>\n"
        "  );\n"
        "};\n"
    )
    # Zero diagnostics on valid string-typed icon props.
    assert lint_remotion_source(valid_tsx, allowed_string_keys=("k1", "k2")) == []


# Confirm generated TSX can pass beatMedia on StageFrame while Remotion media tags stay blocked.
def test_remotion_beat_media_prop_allowed_while_media_imports_stay_blocked() -> None:
    """Allow `beatMedia={props.mediaAssets?.["beat_1"]}` + type import; block Remotion media."""
    import pytest

    from src.studio.exceptions import StaticGuardError
    from src.studio.static_guard import validate_scene_source

    media_prop_tsx = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { StageFrame, HeroCallout, createBeatClock, createStringLookup, "
        "resolvePalette } from './kit';\n"
        'import type { BeatMediaAsset, SceneInputProps } from "./kit";\n'
        "export const GeneratedScene: React.FC<SceneInputProps> = (props) => {\n"
        "  const frame = useCurrentFrame();\n"
        "  const palette = resolvePalette(props.palette);\n"
        "  const clock = createBeatClock(props.alignment, props.fps);\n"
        "  const t = createStringLookup(props.strings);\n"
        "  const b1 = clock.beatWindow('beat_1');\n"
        '  const cue: BeatMediaAsset | undefined = props.mediaAssets?.["beat_1"];\n'
        "  return (\n"
        "    <Sequence from={b1.from} durationInFrames={b1.durationInFrames}>\n"
        "      <StageFrame palette={palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} fontFamily={props.fontFamily} "
        "header={t('b1_hdr')} progress={clock.progressAtFrame(frame)} "
        'attributionFooter={props.attributionFooter} beatMedia={props.mediaAssets?.["beat_1"]}>\n'
        "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
        "icon='cpu' title={cue ? t('b1_title') : t('b1_title')} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    validate_scene_source(media_prop_tsx, VisualStyle.REMOTION_MOTION)
    report = lint_scene_candidate(
        media_prop_tsx,
        VisualStyle.REMOTION_MOTION,
        allowed_string_keys=("b1_hdr", "b1_title"),
    )
    assert report.passed, f"Unexpected diagnostics: {report.issues}"

    # Verify `_FORBIDDEN_REMOTION_MEDIA` imports remain rejected in generated scenes.
    for media_sym in ("Img", "OffthreadVideo", "Video", "Audio", "IFrame"):
        bad_media_tsx = (
            "import React from 'react';\n"
            f"import {{ {media_sym}, useCurrentFrame }} from 'remotion';\n"
            "import { StageFrame } from './kit';\n"
            "export const GeneratedScene = () => {\n"
            "  const frame = useCurrentFrame();\n"
            f"  void {media_sym};\n"
            "  return <StageFrame progress={frame} />;\n"
            "};\n"
        )
        with pytest.raises(StaticGuardError, match=media_sym):
            validate_scene_source(bad_media_tsx, VisualStyle.REMOTION_MOTION)
        issues = lint_remotion_source(bad_media_tsx, allowed_string_keys=())
        assert any(f"Forbidden Remotion media import {media_sym!r}" in msg for msg in issues)
        assert not lint_scene_candidate(bad_media_tsx, VisualStyle.REMOTION_MOTION).passed


# PR #45: Catch inverted <StageFrame><Sequence> nesting and misplaced child header= props.
def test_pr45_linter_rejects_inverted_stageframe_nesting_and_child_header_prop() -> None:
    """Reject <Sequence> nested inside <StageFrame> and header= props on child kit components."""
    bad_tsx = (
        "import React from 'react';\n"
        "import { Sequence } from 'remotion';\n"
        "import { FeatureGrid, StageFrame, createStringLookup } from './kit';\n"
        "export const GeneratedScene = (props: any) => {\n"
        "  const t = createStringLookup(props.strings);\n"
        "  return (\n"
        "    <StageFrame palette={props.palette} aspectProfile={props.aspectProfile} "
        "direction={props.direction} progress={0.5} attributionFooter={props.attributionFooter}>\n"
        "      <Sequence from={0} durationInFrames={60}>\n"
        "        <FeatureGrid palette={props.palette} aspectProfile={props.aspectProfile} "
        "header={t('h1')} cards={[{ title: t('c1'), body: t('b1') }]} />\n"
        "      </Sequence>\n"
        "    </StageFrame>\n"
        "  );\n"
        "};\n"
    )
    issues = lint_remotion_source(bad_tsx, allowed_string_keys=("h1", "c1", "b1"))
    joined = "\n".join(issues)
    assert "Inverted nesting: wrap <StageFrame> INSIDE <Sequence" in joined
    assert "<FeatureGrid> does not accept a 'header' prop" in joined


# PR #47: Verify 3 calibrated spring physics tiers, 5 Bucket A presets, and all QA safety caps.
def test_pr47_motion_grammar_v2_physics_and_safety_guardrails() -> None:
    """Confirm Motion Grammar v2 physics configs, safety bounds, and 16 locked runtime exports."""
    motion_ts = (_REMOTION_KIT_DIR / "motionPresets.ts").read_text(encoding="utf-8")
    ambient_ts = (_REMOTION_KIT_DIR / "AmbientBackdrop.tsx").read_text(encoding="utf-8")
    stage_ts = (_REMOTION_KIT_DIR / "StageFrame.tsx").read_text(encoding="utf-8")
    comps_ts = (
        (_REMOTION_KIT_DIR / "components.tsx").read_text(encoding="utf-8")
        + (_REMOTION_KIT_DIR / "FlowDiagram.tsx").read_text(encoding="utf-8")
        + (_REMOTION_KIT_DIR / "CodeAndMetrics.tsx").read_text(encoding="utf-8")
    )
    index_ts = (_REMOTION_KIT_DIR / "index.ts").read_text(encoding="utf-8")

    # 1. Exact calibrated EnergyTier spring configs + 75ms staggered cascade calibration.
    for needle in (
        "calm_editorial: { stiffness: 60, damping: 14, mass: 1 }",
        "cinematic_dramatic: { stiffness: 170, damping: 26, mass: 1 }",
        "punchy_explainer: { stiffness: 300, damping: 30, mass: 1 }",
        "stiffness: 150",
        "damping: 22",
        "CASCADE_STAGGER_MS = 75",
        'aspectProfile === "PORTRAIT_9X16" ? "punchy_explainer" : "cinematic_dramatic"',
    ):
        assert needle in motion_ts, f"Missing physics calibration token: {needle}"

    # 2. All 5 net-new Bucket A preset IDs + StageFrame energyTier prop wired.
    for preset in (
        "whip_slide_transition",
        "directional_curtain_wipe",
        "focus_dimming_spotlight",
        "radial_spotlight_sweep",
        "chapter_riser_subbass",
        "isometric_hud_tilt",
    ):
        assert preset in motion_ts, f"Missing Bucket A preset: {preset}"
    assert "energyTier?: EnergyTier;" in stage_ts
    assert "clipPath: cam.clipPath" in stage_ts
    assert "radial_spotlight_sweep" in ambient_ts

    # 3. QA safety guardrails: zero trig wobble, zero -1080px, zero blur(), zero feTurbulence.
    for fname, body in (
        ("motionPresets.ts", motion_ts),
        ("AmbientBackdrop.tsx", ambient_ts),
        ("StageFrame.tsx", stage_ts),
        ("components.tsx", comps_ts),
    ):
        assert "Math.sin(" not in body and "Math.cos(" not in body, f"Trig wobble in {fname}"
        assert "feTurbulence" not in body, f"Heavy SVG feTurbulence in {fname}"
        assert "-1080px" not in body, f"Absolute -1080px whip offset in {fname}"
    assert "saturate(0.7)" in motion_ts and "0.72" in motion_ts
    assert "blur(" not in motion_ts
    assert "Math.min(1.08, Math.max(0.92" in motion_ts
    assert "[-8 * dirSign, -2 * dirSign]" in motion_ts

    # 4. Runtime kit exports remain strictly locked at 16 (EnergyTier is type-only).
    assert len(REMOTION_KIT_EXPORTS) == 16
    assert "EnergyTierContext" not in index_ts and "EnergyTierProvider" not in index_ts
    # 5. Live E2E ratchets: null-safe FeatureGrid body/icon trim + 4% safe-zone motion headroom.
    icons_ts = (_REMOTION_KIT_DIR / "icons.tsx").read_text(encoding="utf-8")
    assert 'typeof card.body === "string"' in comps_ts
    assert 'typeof name === "string"' in icons_ts
    assert "safe.paddingX + (isPortrait ? 12 : 28)" in stage_ts
    assert "scale(0.95)" in motion_ts
    assert 'overflow: "hidden"' in ambient_ts
    # 6. ZTV ratchets: EnergyTierProvider covers BOTH StageFrame branches & no double-dim.
    assert stage_ts.count("<EnergyTierProvider") == stage_ts.count("<BeatDurationProvider") == 2
    assert 'choreography === "focus_dimming_spotlight" && cascade' in comps_ts


# PR #48 R5: Verify FlowDiagram symmetric chevron fade, CodeAndMetrics extraction & LOC headroom.
def test_pr48_remotion_flow_arrow_and_components_loc_headroom() -> None:
    """Verify FlowDiagram chevron opacity fade, 16-export lock, and components.tsx < 750 LOC."""
    comp_only = (_REMOTION_KIT_DIR / "components.tsx").read_text(encoding="utf-8")
    flow_src = (_REMOTION_KIT_DIR / "FlowDiagram.tsx").read_text(encoding="utf-8")
    cm_src = (_REMOTION_KIT_DIR / "CodeAndMetrics.tsx").read_text(encoding="utf-8")
    index_ts = (_REMOTION_KIT_DIR / "index.ts").read_text(encoding="utf-8")

    # 1. Arrowhead uses symmetric opacity fade (no partial strokeDashoffset half-slash).
    assert 'd="M22 10 L31 18 L22 26"' in flow_src
    assert "opacity={Math.min(1, Math.max(0, (drawProgress - 0.5) / 0.5))}" in flow_src
    assert 'arrowTransform = stackVertical\n          ? "rotate(90deg)"' in flow_src

    # 2. CodeWindow & MetricBars extracted to internal CodeAndMetrics.tsx; exports locked at 16.
    assert "export const CodeWindow:" in cm_src and "export const MetricBars:" in cm_src
    assert 'export { CodeWindow, MetricBars } from "./CodeAndMetrics";' in comp_only
    assert "CodeAndMetrics" not in index_ts
    assert len(REMOTION_KIT_EXPORTS) == 16

    # 3. components.tsx logical/non-empty code lines stay comfortably under 750.
    non_empty = [
        ln.strip()
        for ln in comp_only.splitlines()
        if ln.strip() and not ln.strip().startswith(("//", "/*", "*"))
    ]
    assert len(non_empty) < 750, f"components.tsx exceeded 750 LOC headroom: {len(non_empty)}"


# PR #49 Slice 2a: Living motion presets, Ken Burns pan floor, clipped light atmosphere & header wipe.
def test_pr49_living_motion_core_and_ken_burns_pan_floor() -> None:
    """Verify living camera push/drift, Ken Burns 1.05->1.11 pan, and clipped editorial bead."""
    mp_ts = (_REMOTION_KIT_DIR / "motionPresets.ts").read_text(encoding="utf-8")
    ab_ts = (_REMOTION_KIT_DIR / "AmbientBackdrop.tsx").read_text(encoding="utf-8")
    sf_ts = (_REMOTION_KIT_DIR / "StageFrame.tsx").read_text(encoding="utf-8")
    ml_ts = (_REMOTION_KIT_DIR / "MediaLayer.tsx").read_text(encoding="utf-8")
    for tok in (
        "lifeScale",
        "lifeDriftX",
        "resolveSpotlightProgress",
        "resolveIconPopScale",
        "resolveProgressiveCardEntry",
        "palette?.name",
        "scale(0.91)",
    ):
        assert tok in mp_ts, f"Missing {tok!r} in motionPresets.ts"
    assert 'transform: "translateX(-50%)"' in ab_ts and "height: 4," in ab_ts
    assert "scaleY(" in sf_ts and "scaleX(" in sf_ts and "insetInline: 0" in sf_ts
    assert "[1.05, 1.11]" in ml_ts and "kenBurnsPanX" in ml_ts


# PR #49 Slice 2b: All-kit forbidden-token scan, FlowDiagram extraction, MetricBars spacing & diff sweep.
def test_pr49_kit_kinetic_v3_and_polish_contracts() -> None:
    """Verify all kit files are free of forbidden tokens and PR #49 Pillar B/D kit contracts hold."""
    for kit_file in sorted(_REMOTION_KIT_DIR.glob("*.ts*")):
        body = kit_file.read_text(encoding="utf-8")
        for forbidden in (
            "Math.sin(",
            "Math.cos(",
            "feTurbulence",
            "blur(",
            "-1080px",
            "[0.22, 1]",
            "[0.25, 1]",
        ):
            assert forbidden not in body, f"Forbidden token {forbidden!r} in {kit_file.name}"
    comp_ts = (_REMOTION_KIT_DIR / "components.tsx").read_text(encoding="utf-8")
    flow_ts = (_REMOTION_KIT_DIR / "FlowDiagram.tsx").read_text(encoding="utf-8")
    cm_ts = (_REMOTION_KIT_DIR / "CodeAndMetrics.tsx").read_text(encoding="utf-8")
    mf_ts = (_REMOTION_KIT_DIR / "MockupFrame.tsx").read_text(encoding="utf-8")
    index_ts = (_REMOTION_KIT_DIR / "index.ts").read_text(encoding="utf-8")
    assert 'from "./FlowDiagram"' not in index_ts
    assert 'export { FlowDiagram } from "./FlowDiagram";' in comp_ts
    assert '"negative"' in comp_ts and "#E11D48" in comp_ts and "#FB7185" in comp_ts
    assert "formatMetricValue" in cm_ts and "COMPACT_METRIC_UNITS" in cm_ts
    assert 'textDecoration: isDel && isRevealed ? "line-through"' in mf_ts
    assert "addSweepScale" in mf_ts
    assert "resolveProgressiveCardEntry" in flow_ts and "resolveProgressiveCardEntry" in comp_ts
    assert len(REMOTION_KIT_EXPORTS) == 16
