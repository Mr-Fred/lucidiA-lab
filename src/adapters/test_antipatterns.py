"""Static AST and runtime anti-pattern boundary suite for Layers 2 & 3 (`test_antipatterns.py`).

Enforces zero cross-agent imports, zero framework/DB leakage in agent slices and
`StudioLlmAdapter`, zero inline system prompts, zero manual repair loops in the
facade, mandatory Graceful Tool Failure JSON contracts, and Zero-History Gate B
plus Gemma 4+ hygiene invariants.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from src.adapters.agent_runtime import build_default_shared_tool_registry, load_agent_bundle
from src.adapters.agents.blueprint_architect.tools import build_submit_blueprint_tool
from src.adapters.agents.episode_planner.tools import build_submit_episode_plan_tool
from src.adapters.agents.locale_translator.tools import build_translator_tools
from src.adapters.agents.manim_coder.tools import check_scene_source
from src.adapters.agents.remotion_coder.tools import check_remotion_source
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.locale_policy import resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.studio import AspectProfile, VisualStyle
from src.studio.episode_models import EpisodeConfig
from src.studio.models import SceneBeatSpec, SceneBlueprint

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENTS_DIR = _REPO_ROOT / "src" / "adapters" / "agents"
_FACADE_PATH = _REPO_ROOT / "src" / "adapters" / "studio_llm_adapter.py"


# Extract canonical imported module and bare identifier names from a Python source file.
def _imported_names(path: Path) -> set[str]:
    """Return every imported module path and alias target declared inside `path`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                found.add(mod)
            for alias in node.names:
                found.add(f"{mod}.{alias.name}" if mod else alias.name)
                found.add(alias.name)
    return found


def _collect_docstring_constants(tree: ast.AST) -> set[int]:
    """Return `id()` of every docstring `ast.Constant` node across modules/classes/functions."""
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            doc_ids.add(id(node.body[0].value))
    return doc_ids


def _agent_dirs() -> list[Path]:
    """Return all Layer 2 specialist agent slice directories containing `config.toml`."""
    return sorted(p.parent for p in _AGENTS_DIR.glob("*/config.toml"))


def _make_sample_fixtures() -> tuple[SynthesisBrief, SceneBlueprint]:
    """Create minimal brief and blueprint fixtures for runtime tool handler tests."""
    item = ContentItem(
        item_id="item-ap-1",
        source_id="src-ap",
        canonical_url="https://example.org/ap",
        source_locale="en-US",
        title="Sample Topic",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="c" * 64,
        simhash_64="0" * 16,
        attribution_text="Sample Org (CC-BY-4.0)",
        discovered_at="2026-12-14T00:00:00Z",
        updated_at="2026-12-14T00:00:00Z",
    )
    ev = TriageEvaluation(
        eval_id="eval-ap-1",
        item_id="item-ap-1",
        revision_id="rev-ap-1",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=85,
            visual_explainability=85,
            learner_relevance=85,
            language_gap=85,
            hook_strength=85,
        ),
        weighted_score=85.0,
        recommended_format=VideoFormat.DUAL_FUNNEL,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={"fr-FR": "Guide KV-Cache"},
        rationale="Clear visual candidate.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-14T00:00:00Z",
    )
    brief = build_synthesis_brief(
        brief_id="brief-ap-1",
        primary_item=item,
        evaluation=ev,
        clustered_items=(),
        target_locales=("fr-FR",),
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown="KV-Cache optimization note.",
        preserved_tech_terms=("KV-Cache",),
    )
    bp = SceneBlueprint(
        brief_id="brief-ap-1",
        scene_id="ap-scene-1",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(
                beat_id="b1_intro_hook",
                string_keys=("beat.1",),
                visual_intent="Show KV-Cache hit rate",
                visual_archetype="cards",
                camera_action="focus_zoom",
            ),
        ),
        target_duration_seconds=10.0,
    )
    return brief, bp


# Test 1: Strict isolation between sibling agent slice packages.
def test_zero_cross_agent_imports() -> None:
    """Verify no agent folder under `src/adapters/agents/` imports any sibling slice."""
    dirs = _agent_dirs()
    names = [d.name for d in dirs]
    assert len(names) == 6
    # Scan every non-test Python file inside each slice against every sibling package name.
    for slice_dir in dirs:
        siblings = [n for n in names if n != slice_dir.name]
        for py_file in sorted(slice_dir.rglob("*.py")):
            if py_file.name.startswith("test_"):
                continue
            imported = _imported_names(py_file)
            for sib in siblings:
                prefix = f"src.adapters.agents.{sib}"
                leaked = [n for n in imported if n == prefix or n.startswith(f"{prefix}.")]
                assert not leaked, f"{py_file} imports sibling agent {sib}: {leaked}"


# Test 2: Zero ADK, google.genai, or SqliteRepository leakage in Layer 2 & Layer 3.
def test_zero_framework_or_db_leakage_in_layers_2_and_3() -> None:
    """Verify Layer 2 agent slices and `StudioLlmAdapter` omit ADK, GenAI, and SQLite."""
    targets = [p for p in _AGENTS_DIR.rglob("*.py") if not p.name.startswith("test_")]
    targets.append(_FACADE_PATH)
    for py_file in sorted(targets):
        imported = _imported_names(py_file)
        for forbidden in ("google.adk", "google.genai"):
            assert not any(n == forbidden or n.startswith(f"{forbidden}.") for n in imported), (
                f"Framework import {forbidden} leaked into {py_file}"
            )
        assert "SqliteRepository" not in imported
        assert not any(n.endswith(".sqlite_repository") for n in imported)


# Test 3: Prompts live strictly in prompt.md — zero inline multi-line prompt literals.
def test_zero_inline_system_prompts_in_agents_and_facade() -> None:
    """Verify agent entrypoints and `StudioLlmAdapter` carry no inline multi-line prompts."""
    targets = [*sorted(_AGENTS_DIR.glob("*/agent.py")), _FACADE_PATH]
    for py_file in targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        doc_ids = _collect_docstring_constants(tree)
        # Reject any non-docstring string >120 chars containing a newline character.
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in doc_ids
            ):
                assert not (len(node.value) > 120 and "\n" in node.value), (
                    f"Inline multi-line prompt literal found in {py_file}: line {node.lineno}"
                )


# Test 4: Zero manual retry loops inside the thin Layer 3 facade.
def test_zero_manual_repair_loops_in_facade() -> None:
    """Verify `StudioLlmAdapter` contains zero `for`/`while` retry loops."""
    tree = ast.parse(_FACADE_PATH.read_text(encoding="utf-8"), filename=str(_FACADE_PATH))
    cls_nodes = [
        n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "StudioLlmAdapter"
    ]
    assert len(cls_nodes) == 1
    for node in ast.walk(cls_nodes[0]):
        assert not isinstance(node, (ast.For, ast.AsyncFor, ast.While)), (
            f"Manual retry loop found inside StudioLlmAdapter at line {node.lineno}"
        )


# Test 5: Every tool module enforces Graceful Tool Failure JSON contracts at runtime.
def test_graceful_tool_failure_json_contracts() -> None:
    """Verify AST usage of graceful wrappers and structured ok=True/False tool outputs."""
    tool_files = sorted(_AGENTS_DIR.glob("*/tools.py"))
    assert len(tool_files) == 5
    for tf in tool_files:
        text = tf.read_text(encoding="utf-8")
        assert "graceful_tool_error" in text
        if tf.parent.name in {"blueprint_architect", "episode_planner", "locale_translator"}:
            assert "wrap_graceful_tool" in text

    brief, bp = _make_sample_fixtures()
    fp = resolve_locale_font_profile("fr-FR")

    # Exercise shared HITL control tools for both bad and good inputs.
    shared = build_default_shared_tool_registry()
    req_clar, esc_human = shared.resolve(
        ("request_clarification", "escalate_to_human"), agent_name="locale_translator"
    )
    bad_clar = req_clar.handler([], "")
    assert bad_clar["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_clar)
    assert req_clar.handler(["Which GPU?"], "Missing HW")["ok"] is True
    bad_esc = esc_human.handler("", [])
    assert bad_esc["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_esc)
    assert esc_human.handler("Blocked", ["step1"])["ok"] is True

    # Exercise blueprint_architect submit_blueprint tool.
    bp_tool = build_submit_blueprint_tool(
        brief, VisualStyle.MANIM_TECHNICAL, AspectProfile.LANDSCAPE_16X9
    )
    bad_bp = bp_tool.handler("scene-1", -1.0, [])
    assert bad_bp["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_bp)
    good_bp = bp_tool.handler(
        "scene-1",
        10.0,
        [
            {
                "beat_id": "b1_intro_hook",
                "string_keys": ["beat.1"],
                "visual_intent": "KV-Cache",
                "visual_archetype": "cards",
                "camera_action": "focus_zoom",
            }
        ],
    )
    assert good_bp["ok"] is True


    # Exercise episode_planner submit_episode_plan tool with invalid and valid payloads.
    ep_tool = build_submit_episode_plan_tool(brief, EpisodeConfig(target_total_seconds=180.0))
    bad_ep = ep_tool.handler("ep-1", "", "Ceramic blocks", [])
    assert bad_ep["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_ep)
    good_ep = ep_tool.handler(
        "ep-1",
        "KV-Cache Deep Dive",
        "Ceramic optical memory blocks on slate",
        [
            {
                "chapter_id": "ch01_problem",
                "chapter_index": 1,
                "title": "Why Memory Bandwidth Limits LLM Throughput",
                "target_duration_seconds": 60.0,
                "source_excerpt": "KV-Cache grows linearly with sequence length.",
                "key_points": ["Memory footprint scales fast", "Batching hits VRAM walls"],
                "transition_from_prev": "",
                "transition_to_next": "Next, paged blocks eliminate fragmentation.",
                "recommended_visual_style": "REMOTION_MOTION",
            },
            {
                "chapter_id": "ch02_paging",
                "chapter_index": 2,
                "title": "Paged Attention Block Allocation",
                "target_duration_seconds": 60.0,
                "source_excerpt": "PagedAttention partitions KV-Cache into non-contiguous blocks.",
                "key_points": ["Virtual memory tables map blocks", "Zero internal fragmentation"],
                "transition_from_prev": "Building on memory limits, paging unlocks density.",
                "transition_to_next": "Finally, we examine multi-request prefix sharing.",
                "recommended_visual_style": "REMOTION_MOTION",
            },
            {
                "chapter_id": "ch03_sharing",
                "chapter_index": 3,
                "title": "Zero-Copy Prefix Sharing in Production",
                "target_duration_seconds": 60.0,
                "source_excerpt": "Shared system prompts reuse physical KV blocks safely.",
                "key_points": ["Copy-on-write forks cleanly", "Higher concurrent batch sizes"],
                "transition_from_prev": "Once paged, blocks can be shared across prompts.",
                "transition_to_next": "",
                "recommended_visual_style": "REMOTION_MOTION",
            },
        ],
    )
    assert good_ep["ok"] is True

    # Exercise locale_translator tools.
    v_loc, s_loc = build_translator_tools(brief, bp, fp, {"X1000X": "KV-Cache"})
    for fn in (v_loc.handler, s_loc.handler):
        bad = fn({}, {}, "", "")
        assert bad["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad)
        good = fn({"beat.1": "X1000X"}, {"b1_intro_hook": "X1000X"}, "Titre", "Desc")
        assert good["ok"] is True

    # Exercise manim_coder harness checker with bad and clean Manim code.
    clean_src = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class CleanScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text('ok'))\n"
    )
    bad_sc: dict[str, Any] = check_scene_source(
        "import os\n", VisualStyle.MANIM_TECHNICAL, ("beat.1",)
    )
    assert bad_sc["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_sc)
    # Confirm extracted lint-hint helper still emits string_keys guidance on bad keys.
    bad_key_src = (
        "from __future__ import annotations\n"
        "from manim import Scene, Text\n\n"
        "class BadScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.add(Text(strings.get('invented.key')))\n"
    )
    bad_key_res: dict[str, Any] = check_scene_source(
        bad_key_src, VisualStyle.MANIM_TECHNICAL, ("beat.1",)
    )
    assert bad_key_res["ok"] is False
    assert bad_key_res["error_type"] == "LINT_FAILED"
    assert any("string_keys" in h for h in bad_key_res["fix_hints"])
    assert check_scene_source(clean_src, VisualStyle.MANIM_TECHNICAL, ("beat.1",))["ok"] is True

    # Exercise remotion_coder harness checker with forbidden import and clean TSX.
    # Keep imports strictly inside react, remotion, and ./kit with externalized t().
    clean_tsx = (
        "import React from 'react';\n"
        "import { Sequence, useCurrentFrame } from 'remotion';\n"
        "import { HeroCallout, StageFrame, createBeatClock, createStringLookup, "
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
        "direction={props.direction} fontFamily={props.fontFamily} "
        "progress={clock.progressAtFrame(frame)} attributionFooter={props.attributionFooter} "
        "beatDurationInFrames={b1.durationInFrames}>\n"
        "        <HeroCallout palette={palette} aspectProfile={props.aspectProfile} "
        "icon='cpu' title={t('beat.1')} />\n"
        "      </StageFrame>\n"
        "    </Sequence>\n"
        "  );\n"
        "};\n"
    )
    # Disallowed @remotion/renderer import must fail closed with structured JSON hints.
    bad_rc: dict[str, Any] = check_remotion_source(
        "import { renderMedia } from '@remotion/renderer';\n", ("beat.1",)
    )
    assert bad_rc["ok"] is False and {"error_type", "issues", "fix_hints"} <= set(bad_rc)
    # Valid GeneratedScene fixture must return ok=True with zero violations.
    assert check_remotion_source(clean_tsx, ("beat.1",))["ok"] is True


# Test 6: Zero-History Gate B strictness and zero Gemma 3 mixin regression.
def test_zero_history_gate_b_and_gemma4_hygiene() -> None:
    """Verify `vision_critic` Zero-History isolation and absence of Gemma3 mixin hacks."""
    vc_bundle = load_agent_bundle(_AGENTS_DIR / "vision_critic")
    assert vc_bundle.config.execution_pattern == "single_pass_json"
    assert vc_bundle.config.include_contents == "none"
    assert vc_bundle.config.max_llm_calls == 1
    assert vc_bundle.config.shared_tools == ()
    assert vc_bundle.config.local_tools == ()
    assert vc_bundle.skills_dir is None

    forbidden = "Gemma" + "FunctionCallingMixin"
    for root in (_REPO_ROOT / "src", _REPO_ROOT / "docs", _REPO_ROOT / "lucidia_manim_kit"):
        for path in sorted(root.rglob("*")):
            if path.suffix in {".py", ".md"} and path.is_file():
                assert forbidden not in path.read_text(encoding="utf-8"), f"Found in {path}"
    assert forbidden not in (_REPO_ROOT / "lucidia_tool.py").read_text(encoding="utf-8")
