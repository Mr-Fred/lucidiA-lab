"""Harness static_guard, Remotion TSX linter, and fenced-code extractors."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from lucidia_manim_kit.palettes import SUPPORTED_LUCIDE_ICONS
from src.adapters.agent_runtime import graceful_tool_error
from src.adapters.agents.remotion_coder.motion_lint import lint_remotion_motion
from src.studio import models as sm
from src.studio.exceptions import StaticGuardError
from src.studio.remotion_linter import REMOTION_KIT_EXPORTS
from src.studio.scene_linter import lint_scene_candidate
from src.studio.static_guard import validate_scene_source

# Extract fenced ```tsx / ```ts / ```typescript / ```jsx / ``` blocks (including unclosed EOF).
_FENCE_RE = re.compile(
    r"```(?:tsx|ts|typescript|jsx|javascript|js)?[ \t]*\r?\n(.*?)(?:```|$)",
    re.DOTALL | re.IGNORECASE,
)
_LINE_REF_RE = re.compile(r"\[L(\d+)\]")


# Extract a Remotion TSX module from Markdown fences, preferring `GeneratedScene` exports.
def extract_tsx_block(text: str) -> str | None:
    """Extract Remotion TSX source code from Markdown fences or raw import/export text.

    When multiple fenced blocks appear, prefer the longest block containing both
    `GeneratedScene` and `export `, then the longest mentioning `GeneratedScene`,
    then the longest non-empty fence.

    Args:
        text: Raw model response text emitted by `remotion_coder`.

    Returns:
        Stripped TSX source string when extractable and non-empty, else `None`.
    """
    candidates = [m.group(1).strip() for m in _FENCE_RE.finditer(text) if m.group(1).strip()]
    if candidates:
        # Rank complete exported GeneratedScene blocks ahead of short snippets.
        def _rank(block: str) -> tuple[int, int]:
            """Rank fenced TSX blocks by export completeness tier and length."""
            has_scene = "GeneratedScene" in block
            has_export = "export " in block
            tier = 2 if (has_scene and has_export) else (1 if has_scene else 0)
            return (tier, len(block))

        return max(candidates, key=_rank)
    stripped = text.strip()
    # Accept raw un-fenced TSX only when the reply starts with ESM import/export.
    if stripped.startswith(("import ", "export ")):
        return stripped
    return None


# Build targeted remediation hints matching deterministic Remotion lint diagnostics.
def _build_remotion_fix_hints(source_code: str, issues: Sequence[str]) -> list[str]:
    """Assemble offending line snippets and category-specific Remotion fix hints.

    Args:
        source_code: Candidate TSX source string checked by the linter.
        issues: Diagnostic strings emitted by `lint_scene_candidate`.

    Returns:
        Actionable list of compact repair hints for `graceful_tool_error`.
    """
    src_lines = source_code.splitlines()
    line_nums = sorted({int(m) for issue in issues for m in _LINE_REF_RE.findall(issue)})
    snippets = [
        f"L{n}: {src_lines[n - 1].strip()}" for n in line_nums[:12] if 1 <= n <= len(src_lines)
    ]
    hints = [
        "Offending lines: " + " | ".join(snippets)
        if snippets
        else "Fix every listed lint issue and return one complete ```tsx block."
    ]
    joined = "\n".join(issues)
    # Match each diagnostic category to concrete Remotion kit repair guidance.
    if any(
        tok in joined
        for tok in ("Disallowed ", "Namespace import", "Forbidden Remotion media import")
    ):
        hints.append(
            "Import ONLY from 'react', explicit non-media named imports from 'remotion' "
            "(never Audio/IFrame/Img/OffthreadVideo/Video or `import * as`), and './kit'."
        )
    if "Unknown kit export" in joined:
        exports_csv = ", ".join(sorted(REMOTION_KIT_EXPORTS))
        hints.append(f"Use only valid runtime exports from './kit': {exports_csv}.")
    if "must export `GeneratedScene`" in joined:
        hints.append(
            "Export `export const GeneratedScene: React.FC<SceneInputProps> = (props) => { ... };`."
        )
    if "Bad key " in joined:
        hints.append(
            "Every `t('<key>')` / `strings['<key>']` call MUST use an exact key from "
            "`string_keys`, NEVER a `beat_id` and NEVER an invented key."
        )
    if "Hardcoded UI string" in joined or "Hardcoded JSX text" in joined:
        hints.append(
            "Remove all hardcoded UI prose in JSX text, props, and object literals; "
            "render visible copy via `{t('<key>')}`."
        )
    if "Duplicate header-vs-body" in joined:
        hints.append(
            "Use a dedicated unused key from that beat's `string_keys` for "
            "`<StageFrame header={t('<k1>')}>`, or OMIT the optional `header` prop on "
            "`<StageFrame>` when every key in that beat is already rendered in the body "
            "(NEVER repeat a body key in `header`)."
        )
    if "expects a plain LucideIconName string" in joined:
        hints.append(
            "Pass plain string icon names (e.g. icon='cpu', leftIcon='alert', rightIcon='check', "
            "or { title: t('k'), body: t('b'), icon: 'layers' }) — NEVER pass <LucideGlyph ... /> "
            "JSX elements into icon/leftIcon/rightIcon props."
        )
    if "Unknown Lucide icon" in joined:
        icons_csv = ", ".join(sorted(SUPPORTED_LUCIDE_ICONS))
        hints.append(f"Use only supported Lucide icon names: {icons_csv}.")
    if "Static Remotion scene" in joined:
        hints.append(
            "Wrap beats in `<Sequence>` + `<StageFrame>` and render kit motion components "
            "with `cueFrames` (`clock.wordFrameInBeat(...)`) or `spring`/`interpolate`."
        )
    if "Unclosed delimiter" in joined or "Unmatched closing delimiter" in joined:
        hints.append("Balance every `{}`, `()`, `[]`, and JSX tag across the entire TSX module.")
    return hints


# Validate Remotion TSX source against static security guards and deterministic TSX lint.
def check_remotion_source(
    source_code: str,
    allowed_string_keys: Sequence[str],
) -> dict[str, Any]:
    """Run `validate_scene_source` and `lint_scene_candidate` for `REMOTION_MOTION`.

    Args:
        source_code: Extracted candidate Remotion TSX scene source code.
        allowed_string_keys: Permitted `t('<key>')` keys from `LocalizedScriptPack`.

    Returns:
        `{"ok": True}` when all static checks pass, else Graceful Tool Failure JSON
        carrying `error_type`, `issues`, and actionable `fix_hints`.
    """
    if not source_code.strip():
        return graceful_tool_error(
            "STATIC_GUARD_FAILED",
            ["source_code must not be empty."],
            ["Generate a complete Remotion TSX module exporting `GeneratedScene`."],
        )
    # Enforce hard JS/TS security and import allowlist before running TSX lint.
    try:
        validate_scene_source(source_code, sm.VisualStyle.REMOTION_MOTION)
    except StaticGuardError as err:
        return graceful_tool_error(
            "STATIC_GUARD_FAILED",
            [str(err)],
            [
                "Remove forbidden APIs, remote URLs, dynamic `require()`, and disallowed imports; "
                "use only 'react', explicit non-media 'remotion' named imports, and './kit'."
            ],
        )
    # Run pure deterministic Remotion TSX checks plus adapter-scoped motion-quality lint.
    rpt = lint_scene_candidate(
        source_code,
        sm.VisualStyle.REMOTION_MOTION,
        allowed_string_keys=tuple(allowed_string_keys),
    )
    motion_rpt = lint_remotion_motion(source_code)
    all_issues = list(dict.fromkeys((*rpt.issues, *motion_rpt.issues)))
    if all_issues:
        hints = _build_remotion_fix_hints(source_code, all_issues)
        for hint in motion_rpt.fix_hints:
            if hint not in hints:
                hints.append(hint)
        return graceful_tool_error("LINT_FAILED", all_issues, hints)
    return {"ok": True}


# Explicit sorted exports required by Ruff RUF022.
__all__ = ["check_remotion_source", "extract_tsx_block"]
