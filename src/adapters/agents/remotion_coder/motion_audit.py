"""Deterministic TSX motion-prop extractor, spread resolver, and audit receipt builder.

Houses the shared O(n) quote-aware TSX lexical primitives deduplicated from
`motion_lint.py`, resolves shared `const <ident> = { ... }` spread objects
with exact left-to-right JSX override precedence, canonicalizes Motion Grammar v2
aliases, and builds structured `motion_audit.json` telemetry payloads.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.studio.models import SceneBlueprint

# Canonical Motion Grammar v2 prop sets enforced against blueprint enum leakage.
_VALID_MOTION_PROPS: dict[str, frozenset[str]] = {
    "cameraMove": frozenset(
        {
            "spatial_pan_left",
            "spatial_pan_right",
            "depth_zoom_push",
            "isometric_tilt_3d",
            "isometric_hud_tilt",
            "parallax_drift",
            "whip_slide_transition",
            "directional_curtain_wipe",
        }
    ),
    "energyTier": frozenset({"calm_editorial", "cinematic_dramatic", "punchy_explainer"}),
    "atmosphere": frozenset(
        {
            "glass_bokeh_particles",
            "drifting_bokeh_particles",
            "circuit_grid_parallax",
            "architectural_parallax_grid",
            "editorial_paper_grain",
            "radial_spotlight_sweep",
        }
    ),
    "spotlightStyle": frozenset({"glow", "bracket_lock_on", "luminous_bracket_lock_on"}),
    "choreography": frozenset(
        {
            "spring_cascade",
            "staggered_spring_cascade",
            "bracket_lock_on",
            "luminous_bracket_lock_on",
            "clip_mask_wipe",
            "clip_path_mask_reveal",
            "metric_roll_up",
            "numeric_counter_rollup",
            "focus_dimming_spotlight",
            "packet_pulse_flow",
        }
    ),
}

# Canonicalize v1/v2 alias names so alias-swapping cannot spoof anti-monotony checks.
_ALIAS_CANONICAL: dict[str, dict[str, str]] = {
    "cameraMove": {"isometric_hud_tilt": "isometric_tilt_3d"},
    "atmosphere": {
        "drifting_bokeh_particles": "glass_bokeh_particles",
        "architectural_parallax_grid": "circuit_grid_parallax",
    },
    "spotlightStyle": {"luminous_bracket_lock_on": "bracket_lock_on"},
    "choreography": {
        "staggered_spring_cascade": "spring_cascade",
        "luminous_bracket_lock_on": "bracket_lock_on",
        "clip_path_mask_reveal": "clip_mask_wipe",
        "numeric_counter_rollup": "metric_roll_up",
    },
}

_CONST_DECL_RE = re.compile(r"\b(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\b")
_STAGE_OPEN_RE = re.compile(r"<StageFrame\b")
_STAGE_CLOSE_RE = re.compile(r"</StageFrame\s*>")
_CHILD_TAG_OPEN_RE = re.compile(r"<[A-Z][A-Za-z0-9_]*\b")
_BEAT_MEDIA_KEY_RE = re.compile(r"""mediaAssets\s*\??\.\s*\[\s*['"](?P<id>[^'"]+)['"]\s*\]""")
_IS_OPENING_RE = re.compile(r"\bisOpeningBeat\b(?:\s*=\s*\{\s*true\s*\})?")
_CHILD_PROP_RE = re.compile(
    r"\b(?P<prop>spotlightStyle|choreography)"
    r"""\s*=\s*(?:\{\s*)?['"](?P<val>[^'"\r\n]+)['"](?:\s*\})?"""
)
_OBJ_KEY_STR_RE = re.compile(
    r"""^(?P<key>[A-Za-z_$][\w$]*)\s*:\s*['"](?P<val>[^'"\r\n]+)['"]\s*$"""
)
_OBJ_SPREAD_RE = re.compile(r"^\.\.\.(?P<ident>[A-Za-z_$][\w$]*)\s*$")
_JSX_ATTR_OR_SPREAD_RE = re.compile(
    r"""\{\s*\.\.\.(?P<spread>[A-Za-z_$][\w$]*)\s*\}|"""
    r"""\b(?P<prop>cameraMove|energyTier|atmosphere|spotlightStyle|choreography)"""
    r"""\s*=\s*(?:\{\s*)?['"](?P<val>[^'"\r\n]+)['"](?:\s*\})?"""
)


# Immutable per-beat extracted motion telemetry entry.
@dataclass(frozen=True)
class BeatMotionAudit:
    """Resolved motion props recorded for one `<StageFrame>` beat."""

    beat_id: str
    line: int
    energyTier: str | None
    cameraMove: str | None
    atmosphere: str | None
    spotlightStyle: str | None
    choreography: str | None
    broll_preset_id: str | None


# Immutable scene-level motion audit receipt serialized to `motion_audit.json`.
@dataclass(frozen=True)
class MotionAuditReport:
    """Structured Motion Grammar v2 audit receipt for one Remotion scene."""

    beats: tuple[BeatMotionAudit, ...]
    beat_count: int
    distinct_camera_moves: int
    distinct_atmospheres: int
    distinct_choreographies: int
    v2_preset_coverage_pct: float
    invalid_spread_props: tuple[tuple[int, str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dict matching PR #49 schema."""
        return {
            "beats": [asdict(b) for b in self.beats],
            "summary": {
                "beat_count": self.beat_count,
                "distinct_camera_moves": self.distinct_camera_moves,
                "distinct_atmospheres": self.distinct_atmospheres,
                "distinct_choreographies": self.distinct_choreographies,
                "v2_preset_coverage_pct": self.v2_preset_coverage_pct,
            },
        }


# Convert a 0-based character offset to a 1-based line number.
def _line_no(text: str, pos: int) -> int:
    """Return 1-based line index for character offset `pos` in `text`."""
    return text.count("\n", 0, pos) + 1


# Strip JS/TS comments outside strings while preserving newlines for exact line numbers.
def _strip_ts_comments(source: str) -> str:
    """Replace `//` and `/* ... */` comments outside string literals with spaces."""
    out: list[str] = []
    idx, length = 0, len(source)
    quote: str | None = None
    while idx < length:
        ch = source[idx]
        nxt = source[idx + 1] if idx + 1 < length else ""
        if quote is not None:
            out.append(ch)
            # Preserve escaped quotes inside string and template literals.
            if ch == "\\" and idx + 1 < length:
                out.append(nxt)
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            idx += 1
            continue
        # Blank out single-line comments while preserving newline offsets.
        if ch == "/" and nxt == "/":
            while idx < length and source[idx] != "\n":
                out.append(" ")
                idx += 1
            continue
        # Blank out block comments while preserving line numbering.
        if ch == "/" and nxt == "*":
            out.append("  ")
            idx += 2
            while idx < length:
                if source[idx] == "*" and idx + 1 < length and source[idx + 1] == "/":
                    out.append("  ")
                    idx += 2
                    break
                out.append("\n" if source[idx] == "\n" else " ")
                idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


# Mark every byte index lying inside a quoted or template string literal.
def _string_mask(cleaned: str) -> bytearray:
    """Build a bytearray marking offsets inside quoted/template literals with `1`."""
    mask = bytearray(len(cleaned))
    quote: str | None = None
    idx, length = 0, len(cleaned)
    while idx < length:
        ch = cleaned[idx]
        if quote is not None:
            mask[idx] = 1
            if ch == "\\" and idx + 1 < length:
                mask[idx + 1] = 1
                idx += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
            mask[idx] = 1
        idx += 1
    return mask


# Find matching closing delimiter (`}` or `]`) outside string literals, or -1 if unmatched.
def _find_matching(text: str, open_idx: int, opener: str, closer: str) -> int:
    """Return index of `closer` matching `text[open_idx] == opener`, else `-1`."""
    depth = 0
    quote: str | None = None
    idx, length = open_idx, len(text)
    while idx < length:
        ch = text[idx]
        if quote is not None:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        # Track nested delimiters outside string literals in O(n) time.
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return -1


# Scan from `<Tag` to its top-level closing `>` while respecting strings and `{...}` braces.
def _scan_jsx_open_tag(text: str, start: int) -> tuple[str, int]:
    """Extract a JSX opening (or self-closing) tag starting at `start`."""
    cursor, depth, quote = start, 0, None
    length = len(text)
    while cursor < length:
        ch = text[cursor]
        if quote is not None:
            if ch == "\\" and cursor + 1 < length:
                cursor += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == ">" and depth == 0:
            return text[start : cursor + 1], cursor
        cursor += 1
    return "", -1


# Split a JS object literal body at depth-1 commas (ignoring nested braces/brackets/strings).
def _split_depth1_entries(body: str) -> list[str]:
    """Split top-level comma-separated entries inside `{ ... }` in O(n) time."""
    parts: list[str] = []
    start, depth_b, depth_k, depth_p = 0, 0, 0, 0
    quote: str | None = None
    idx, length = 0, len(body)
    while idx < length:
        ch = body[idx]
        if quote is not None:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            depth_b = max(0, depth_b - 1)
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            depth_k = max(0, depth_k - 1)
        elif ch == "(":
            depth_p += 1
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
        # Split only on top-level commas so nested objects/arrays stay intact.
        elif ch == "," and depth_b == 0 and depth_k == 0 and depth_p == 0:
            entry = body[start:idx].strip()
            if entry:
                parts.append(entry)
            start = idx + 1
        idx += 1
    tail = body[start:].strip()
    if tail:
        parts.append(tail)
    return parts


# Parse top-level `const shell[: T] = ({ ... }) as const` object literals for spread resolution.
def _extract_object_bindings(cleaned: str, mask: bytearray) -> dict[str, dict[str, str]]:
    """Collect depth-1 motion string props from `const <ident> = { ... }` declarations."""
    bindings: dict[str, dict[str, str]] = {}
    length = len(cleaned)
    for m in _CONST_DECL_RE.finditer(cleaned):
        if mask[m.start()]:
            continue
        name = m.group("name")
        # Scan past optional TS type annotation up to assignment `=` outside angle/brace nesting.
        pos = m.end()
        angle, brace = 0, 0
        eq_idx = -1
        while pos < length and cleaned[pos] not in (";", "\n"):
            ch = cleaned[pos]
            if ch == "<":
                angle += 1
            elif ch == ">":
                angle = max(0, angle - 1)
            elif ch == "{":
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif ch == "=" and angle == 0 and brace == 0:
                if pos + 1 < length and cleaned[pos + 1] in ("=", ">"):
                    pos += 2
                    continue
                eq_idx = pos
                break
            pos += 1
        if eq_idx < 0:
            continue
        # Skip whitespace and optional opening `(` wrapper before `{`.
        cur = eq_idx + 1
        while cur < length and cleaned[cur] in " \t\r\n(":
            cur += 1
        if cur >= length or cleaned[cur] != "{":
            continue
        close_idx = _find_matching(cleaned, cur, "{", "}")
        if close_idx < 0:
            continue
        resolved: dict[str, str] = {}
        # Merge spread chains left-to-right and record depth-1 motion string values.
        for item in _split_depth1_entries(cleaned[cur + 1 : close_idx]):
            sp = _OBJ_SPREAD_RE.match(item)
            if sp is not None:
                resolved.update(bindings.get(sp.group("ident"), {}))
                continue
            kv = _OBJ_KEY_STR_RE.match(item)
            if kv is not None and kv.group("key") in _VALID_MOTION_PROPS:
                resolved[kv.group("key")] = kv.group("val").strip()
        if resolved:
            bindings[name] = resolved
    return bindings


# Normalize a motion preset alias to its canonical v2/v1 stem for distinct-value counting.
def canonicalize_motion_prop(prop: str, value: str | None) -> str | None:
    """Map alias names (e.g. `isometric_hud_tilt`) to canonical IDs."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return _ALIAS_CANONICAL.get(prop, {}).get(cleaned, cleaned)


# Extract structured per-beat motion telemetry and summary metrics from Remotion TSX source.
def extract_motion_audit(
    source_code: str,
    *,
    blueprint: SceneBlueprint | None = None,
) -> MotionAuditReport:
    """Parse `<StageFrame>` and child kit props (resolving `{...shell}` spreads) into an audit.

    Args:
        source_code: Remotion TSX scene source code.
        blueprint: Optional `SceneBlueprint` supplying `broll_preset_id` per beat.

    Returns:
        `MotionAuditReport` with per-beat props, distinct counts, coverage %, and invalid spreads.
    """
    cleaned = _strip_ts_comments(source_code)
    mask = _string_mask(cleaned)
    bindings = _extract_object_bindings(cleaned, mask)

    bp_beats = list(blueprint.beats) if blueprint is not None else []
    broll_by_id: dict[str, str | None] = {
        b.beat_id: (b.media_cue.broll_preset_id if b.media_cue is not None else None)
        for b in bp_beats
    }

    beats: list[BeatMotionAudit] = []
    invalid_spreads: list[tuple[int, str, str]] = []
    explicit_covered = 0

    for idx, match in enumerate(_STAGE_OPEN_RE.finditer(cleaned)):
        if mask[match.start()]:
            continue
        open_tag, end_idx = _scan_jsx_open_tag(cleaned, match.start())
        if not open_tag:
            continue
        ln = _line_no(cleaned, match.start())
        # Resolve props strictly left-to-right so explicit attrs after {...shell} win cleanly.
        resolved: dict[str, str] = {}
        had_spread = False
        for attr in _JSX_ATTR_OR_SPREAD_RE.finditer(open_tag):
            sp_name = attr.group("spread")
            if sp_name:
                had_spread = True
                for k, v in bindings.get(sp_name, {}).items():
                    resolved[k] = v
            else:
                resolved[attr.group("prop")] = attr.group("val").strip()

        # Check invalid values introduced via spread objects (closing static bypass).
        if had_spread:
            for prop, val in resolved.items():
                if val not in _VALID_MOTION_PROPS[prop]:
                    invalid_spreads.append((ln, prop, val))

        # Inspect child JSX inside <StageFrame>...</StageFrame> for choreography / spotlightStyle.
        child_spot: str | None = resolved.get("spotlightStyle")
        child_choreo: str | None = resolved.get("choreography")
        if not open_tag.endswith("/>"):
            close_m = _STAGE_CLOSE_RE.search(cleaned, end_idx + 1)
            body_start = end_idx + 1
            body_end = close_m.start() if close_m is not None else body_start
            # Scan only child component JSX opening tags so bare JSX text cannot spoof props.
            for tag_m in _CHILD_TAG_OPEN_RE.finditer(cleaned, body_start, body_end):
                if mask[tag_m.start()]:
                    continue
                child_tag, _ = _scan_jsx_open_tag(cleaned, tag_m.start())
                tag_start = tag_m.start()
                for cm in _CHILD_PROP_RE.finditer(child_tag):
                    if mask[tag_start + cm.start()]:
                        continue
                    cp, cv = cm.group("prop"), cm.group("val").strip()
                    if cv not in _VALID_MOTION_PROPS[cp]:
                        continue
                    if cp == "spotlightStyle" and child_spot is None:
                        child_spot = cv
                    elif cp == "choreography" and child_choreo is None:
                        child_choreo = cv

        # Identify beat_id from beatMedia prop or fall back to blueprint beat index.
        bm = _BEAT_MEDIA_KEY_RE.search(open_tag)
        if bm is not None:
            beat_id = bm.group("id")
        elif idx < len(bp_beats):
            beat_id = bp_beats[idx].beat_id
        else:
            beat_id = f"beat_{idx + 1}"

        # Resolve effective cameraMove (StageFrame defaults Beat 1 to depth_zoom_push, 2+ to pan).
        is_opening = _IS_OPENING_RE.search(open_tag) is not None or idx == 0
        raw_cam = resolved.get("cameraMove")
        eff_cam = raw_cam or ("depth_zoom_push" if is_opening else "spatial_pan_left")
        raw_atmo = resolved.get("atmosphere")
        raw_tier = resolved.get("energyTier")
        if any(x is not None for x in (raw_cam, raw_atmo, raw_tier, child_spot, child_choreo)):
            explicit_covered += 1

        beats.append(
            BeatMotionAudit(
                beat_id=beat_id,
                line=ln,
                energyTier=raw_tier,
                cameraMove=canonicalize_motion_prop("cameraMove", eff_cam),
                atmosphere=canonicalize_motion_prop("atmosphere", raw_atmo),
                spotlightStyle=canonicalize_motion_prop("spotlightStyle", child_spot),
                choreography=canonicalize_motion_prop("choreography", child_choreo),
                broll_preset_id=broll_by_id.get(beat_id),
            )
        )

    count = len(beats)
    distinct_cams = len({b.cameraMove for b in beats if b.cameraMove})
    # Omitted atmosphere defaults identically across all beats -> counts as 1 ("__default__").
    distinct_atmos = len({b.atmosphere or "__default__" for b in beats}) if count > 0 else 0
    distinct_choreos = len({b.choreography for b in beats if b.choreography})
    coverage = round((explicit_covered / count) * 100.0, 1) if count > 0 else 0.0

    return MotionAuditReport(
        beats=tuple(beats),
        beat_count=count,
        distinct_camera_moves=distinct_cams,
        distinct_atmospheres=distinct_atmos,
        distinct_choreographies=distinct_choreos,
        v2_preset_coverage_pct=coverage,
        invalid_spread_props=tuple(invalid_spreads),
    )


__all__ = [
    "_VALID_MOTION_PROPS",
    "BeatMotionAudit",
    "MotionAuditReport",
    "_find_matching",
    "_line_no",
    "_scan_jsx_open_tag",
    "_string_mask",
    "_strip_ts_comments",
    "canonicalize_motion_prop",
    "extract_motion_audit",
]
