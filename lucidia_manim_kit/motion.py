"""Kit-owned continuous cue-synced motion primitives (`lucidia_manim_kit.motion`).

Provides deterministic timing resolution (`resolve_cue_times`) and cue-paced
animations (`animate_flow`, `highlight_code_lines`, `spotlight_sequence`,
`morph_beat`) with zero top-level `manim` imports and safe `_elapsed` tracking.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from lucidia_manim_kit.components import _lbl, _load_manim
from lucidia_manim_kit.stage import _mob_dim
from lucidia_manim_kit.telemetry import record_scene_snapshot
from src.studio.exceptions import RenderError

# Composite container and outer frame class names guarded during morph/spotlight ops.
_COMPOSITE_NAMES = frozenset({"Group", "VGroup", "VDict", "_GeoGroup", "_VGroup", "_VDict"})
_FRAME_NAMES = frozenset({"RoundedRectangle", "Rectangle"})


# Validate non-bool finite float inputs.
def _num(value: Any, name: str) -> float:
    """Validate and coerce `value` to a finite `float`, rejecting bools."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    return float(value)


# Read `(cx, cy)` world center across Manim mobjects and test doubles.
def _xy(mob: Any) -> tuple[float, float]:
    """Return `(cx, cy)` center coordinates for `mob`."""
    fn = getattr(mob, "get_center", None)
    pos = fn() if callable(fn) else getattr(mob, "pos", [0.0, 0.0, 0.0])
    return (float(pos[0]), float(pos[1]))


# Return immediate children from Manim `submobjects` or stub `children`.
def _kids(mob: Any) -> list[Any]:
    """Return immediate child mobjects from `submobjects` or `children`."""
    raw = getattr(mob, "submobjects", None)
    raw = getattr(mob, "children", None) if raw is None else raw
    return list(raw) if raw else []


# Play animation(s) or wait on `stage._scene`, advancing `stage._elapsed` once.
def _step_play(stage: Any, anims: Sequence[Any], dt: float) -> None:
    """Run `scene.play(*anims)` or `scene.wait(dt)` and advance `stage._elapsed`."""
    sc = stage._scene
    if anims and callable(pf := getattr(sc, "play", None)):
        pf(*anims, run_time=dt)
        stage._elapsed += dt
    elif callable(wf := getattr(sc, "wait", None)):
        wf(dt)
        stage._elapsed += dt


# Look up multiple optional attributes on a Manim module or scene object concisely.
def _attrs(obj: Any, *names: str) -> tuple[Any, ...]:
    """Return a tuple of `getattr(obj, name, None)` values."""
    return tuple(getattr(obj, name, None) for name in names)


# Forward cue resolution concisely across motion primitives.
def _cues(
    n: int,
    cues: Sequence[float] | None,
    span: tuple[float, float] | None,
    t0: float,
    end: float | None,
    step: float,
) -> tuple[float, ...]:
    """Compact forwarding helper to `resolve_cue_times`."""
    return resolve_cue_times(
        n, cue_times=cues, beat_span=span, start_time=t0, end_time=end, min_step=step
    )


# Extract numeric word start timestamp from Mapping, object, or float entry.
def _word_start(entry: Any) -> float:
    """Extract a non-negative finite start timestamp from a `word_timings` entry."""
    if isinstance(entry, Mapping) and "start" in entry:
        val = _num(entry["start"], "word_timings.start")
    elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
        val = _num(entry, "word_timings")
    elif hasattr(entry, "start"):
        val = _num(entry.start, "word_timings.start")
    else:
        raise ValueError(f"Invalid word_timings entry: {entry!r}.")
    if val < 0.0:
        raise ValueError(f"word_timings start must be >= 0.0, got {val!r}.")
    return val


# Evenly distribute missing tail timestamps after sparse anchor cues.
def _pad_tail(anchors: list[float], count: int, win_end: float, step: float) -> None:
    """Append evenly spaced timestamps after `anchors[-1]` up to `count` items."""
    if (missing := count - len(anchors)) <= 0:
        return
    ts, te = anchors[-1], max(win_end, anchors[-1] + missing * step)
    anchors.extend(round(ts + (te - ts) * (k / missing), 6) for k in range(1, missing + 1))


def resolve_cue_times(
    item_count: int,
    *,
    cue_times: Sequence[float] | None = None,
    word_timings: Sequence[Any] | None = None,
    beat_span: tuple[float, float] | None = None,
    start_time: float = 0.0,
    end_time: float | None = None,
    min_step: float = 0.35,
) -> tuple[float, ...]:
    """Deterministically resolve `item_count` monotonic cue timestamps in `[win_start, win_end]`.

    Args:
        item_count: Number of timestamps to generate (`>= 0`).
        cue_times: Optional explicit or sparse anchor timestamps.
        word_timings: Optional sequence of word timing dicts, objects, or floats.
        beat_span: Optional `(start, end)` beat window bounds (`end >= start >= 0`).
        start_time: Fallback window start time in seconds.
        end_time: Optional window end time in seconds.
        min_step: Minimum spacing step in seconds (`> 0.0`).

    Returns:
        Tuple of `item_count` monotonically non-decreasing `float` timestamps.

    Raises:
        ValueError: If `item_count` is bool/negative, `min_step <= 0`, bounds are
            non-finite/invalid, or `word_timings` contains invalid entries.
    """
    if isinstance(item_count, bool) or not isinstance(item_count, int) or item_count < 0:
        raise ValueError(f"item_count must be a non-negative integer, got {item_count!r}.")
    if (step := _num(min_step, "min_step")) <= 0.0:
        raise ValueError(f"min_step must be > 0.0, got {min_step!r}.")
    st = _num(start_time, "start_time")
    # Resolve active [win_start, win_end] window from beat_span or start/end bounds.
    if beat_span is not None:
        if len(beat_span) != 2:
            raise ValueError(f"beat_span must be a 2-tuple, got {beat_span!r}.")
        s_t, e_t = _num(beat_span[0], "beat_span[0]"), _num(beat_span[1], "beat_span[1]")
        if s_t < 0.0 or e_t < s_t:
            raise ValueError(f"beat_span must satisfy 0 <= start <= end, got {beat_span!r}.")
        win_start, win_end = max(st, s_t), max(st, e_t)
    else:
        win_start = max(0.0, st)
        raw_e = _num(end_time, "end_time") if end_time is not None else 0.0
        win_end = (
            max(win_start, raw_e)
            if end_time is not None
            else win_start + item_count * max(0.1, step)
        )
    if item_count == 0:
        return ()
    # Case A: explicit or sparse cue_times anchors.
    if cue_times:
        cues, prev = [], win_start
        for raw_t in cue_times:
            cues.append(round(prev := max(prev, _num(raw_t, "cue_times")), 6))
        if len(cues) >= item_count:
            return tuple(cues[:item_count])
        _pad_tail(cues, item_count, win_end, step)
        return tuple(cues)
    # Case B: sample or tail-pad timestamps derived from word_timings.
    if word_timings:
        starts = [_word_start(e) for e in word_timings]
        has_end = beat_span is not None or end_time is not None
        pool = [t for t in starts if t >= win_start and (not has_end or t <= win_end + 1e-9)]
        pool = pool or starts
        n_p = len(pool)
        # Pick evenly spaced word timestamps across the active window.
        src = (
            [
                pool[0 if item_count == 1 else round(i * (n_p - 1) / (item_count - 1))]
                for i in range(item_count)
            ]
            if n_p >= item_count
            else pool
        )
        sampled, prev = [], win_start
        for t in src:
            sampled.append(round(prev := max(prev, t), 6))
        _pad_tail(sampled, item_count, win_end, step)
        return tuple(sampled)
    # Case C: uniform spread across [win_start, win_end].
    if win_end > win_start:
        span = win_end - win_start
        return tuple(round(win_start + span * i / item_count, 6) for i in range(item_count))
    return tuple(round(win_start + i * step, 6) for i in range(item_count))


# Resolve edge endpoints and nearest DAG nodes when _lucidia_dag_edge_pairs is absent.
def _resolve_dag_edges(
    dag: Any, edges: Sequence[tuple[int, int]] | None
) -> list[tuple[Any | None, Any | None, Any | None, list[float], list[float]]]:
    """Return `(edge_mob, src_node, dst_node, start_pt, end_pt)` entries to animate."""
    nodes = tuple(getattr(dag, "_lucidia_dag_nodes", ()) or ())
    edge_mobs = tuple(getattr(dag, "_lucidia_dag_edges", ()) or ())
    pairs = tuple(getattr(dag, "_lucidia_dag_edge_pairs", ()) or ())
    out: list[tuple[Any | None, Any | None, Any | None, list[float], list[float]]] = []
    if edges is not None:
        by_pair = dict(zip(pairs, edge_mobs, strict=False))
        for si, di in edges:
            bad = isinstance(si, bool) or isinstance(di, bool)
            if bad or not (0 <= si < len(nodes)) or not (0 <= di < len(nodes)):
                raise RenderError(f"animate_flow edge {(si, di)!r} out of range.")
            sn, dn = nodes[si], nodes[di]
            out.append((by_pair.get((si, di)), sn, dn, [*_xy(sn), 0.0], [*_xy(dn), 0.0]))
        return out
    if pairs and len(pairs) == len(edge_mobs):
        for em, (si, di) in zip(edge_mobs, pairs, strict=True):
            sn = nodes[si] if 0 <= si < len(nodes) else None
            dn = nodes[di] if 0 <= di < len(nodes) else None
            sp = [*_xy(sn if sn is not None else em), 0.0]
            ep = [*_xy(dn if dn is not None else em), 0.0]
            out.append((em, sn, dn, sp, ep))
        return out

    # Fallback for hand-built DAGs lacking _lucidia_dag_edge_pairs metadata.
    def _near(pt: list[float]) -> Any:
        """Return the DAG node closest to `pt`, or `None` when `nodes` is empty."""
        if not nodes:
            return None
        return min(nodes, key=lambda n: (_xy(n)[0] - pt[0]) ** 2 + (_xy(n)[1] - pt[1]) ** 2)

    for em in edge_mobs:
        if callable(ep_fn := getattr(em, "get_start_and_end", None)):
            sr, er = ep_fn()
            sp, ep = [float(sr[0]), float(sr[1]), 0.0], [float(er[0]), float(er[1]), 0.0]
        elif hasattr(em, "start") and hasattr(em, "end"):
            sp, ep = (
                [float(em.start[0]), float(em.start[1]), 0.0],
                [float(em.end[0]), float(em.end[1]), 0.0],
            )
        else:
            sp = ep = [*_xy(em), 0.0]
        out.append((em, _near(sp), _near(ep), sp, ep))
    return out


# Queue or immediately mutate node scale for symmetric pulse highlight/restore.
def _scale_node(node: Any, factor: float, play_fn: Any, anims: list[Any]) -> None:
    """Append `node.animate.scale(factor)` or apply `node.scale(factor)` directly."""
    if node is None or factor == 1.0:
        return
    if hasattr(node, "animate") and callable(play_fn):
        anims.append(node.animate.scale(factor))
    elif callable(getattr(node, "scale", None)):
        node.scale(factor)


# Build telemetry-ignored glowing packet Dot with Circle/RoundedRectangle fallback.
def _make_packet(manim: Any, col: str, spt: list[float]) -> Any:
    """Instantiate packet mobject positioned at `spt` and excluded from Gate A telemetry."""
    dot_cls, circ_cls = _attrs(manim, "Dot", "Circle")
    if callable(dot_cls):
        pkt = dot_cls(radius=0.09, color=col)
    elif callable(circ_cls):
        pkt = circ_cls(radius=0.09, color=col, fill_opacity=1.0)
    else:
        pkt = manim.RoundedRectangle(width=0.18, height=0.18, fill_color=col, fill_opacity=1.0)
    pkt._lucidia_ignore_telemetry = True
    if callable(getattr(pkt, "move_to", None)):
        pkt.move_to(spt)
    return pkt


def animate_flow(
    stage: Any,
    dag: Any,
    edges: Sequence[tuple[int, int]] | None = None,
    *,
    cue_times: Sequence[float] | None = None,
    end_time: float | None = None,
    beat_span: tuple[float, float] | None = None,
    run_time: float = 0.65,
    packet_color: str | None = None,
    pulse_scale: float = 1.06,
) -> None:
    """Animate glowing packet dots gliding along `dag` edges with active node pulses.

    Args:
        stage: Active `BeatStage` or `CameraStage` managing the scene timeline.
        dag: Built `architecture_dag` mobject (or compatible node/edge container).
        edges: Optional sequence of `(src_idx, dst_idx)` node index pairs to animate.
        cue_times: Optional cumulative cue timestamps for each edge traversal.
        end_time: Optional end timestamp for auto-spreading edge cues.
        beat_span: Optional `(start, end)` beat window bounds for cue resolution.
        run_time: Nominal packet traversal duration per edge in seconds (`> 0.0`).
        packet_color: Optional hex color overriding `stage._accent_color`.
        pulse_scale: Node highlight scale multiplier during traversal (`> 0.0`).

    Raises:
        RenderError: If `dag` is `None` or an explicit `edges` index is out of range.
        ValueError: If `run_time <= 0.0` or `pulse_scale <= 0.0`.
    """
    if dag is None:
        raise RenderError("animate_flow requires a non-None dag mobject.")
    dt, p_sc = _num(run_time, "run_time"), _num(pulse_scale, "pulse_scale")
    if dt <= 0.0 or p_sc <= 0.0:
        raise ValueError("animate_flow requires run_time > 0.0 and pulse_scale > 0.0.")
    if not (active := _resolve_dag_edges(dag, edges)):
        return
    manim = _load_manim()
    cues = _cues(len(active), cue_times, beat_span, stage._elapsed, end_time, max(0.25, dt))
    col = str(packet_color or getattr(stage, "_accent_color", "#38BDF8"))
    move_cls = getattr(manim, "MoveAlongPath", None)
    sc, play_fn, add_fn, rem_fn = stage._scene, *_attrs(stage._scene, "play", "add", "remove")

    # Traverse each active edge synced to its resolved cue timestamp.
    for (edge_mob, src_n, dst_n, spt, ept), cue_t in zip(active, cues, strict=True):
        stage.hold_until(cue_t)
        pkt = _make_packet(manim, col, spt)
        if callable(add_fn):
            add_fn(pkt)
        src_sc = dst_sc = False
        p_dt, t_dt = max(0.06, dt * 0.2), max(0.10, dt * 0.6) if p_sc != 1.0 else dt
        try:
            # Pulse source node, glide packet along edge, then pulse destination symmetrically.
            if src_n is not None and p_sc != 1.0:
                anims: list[Any] = []
                _scale_node(src_n, p_sc, play_fn, anims)
                if anims:
                    _step_play(stage, anims, p_dt)
                src_sc = True
            if callable(move_cls) and edge_mob is not None and callable(play_fn):
                _step_play(stage, [move_cls(pkt, edge_mob)], t_dt)
            elif hasattr(pkt, "animate") and callable(getattr(pkt.animate, "move_to", None)):
                _step_play(stage, [pkt.animate.move_to(ept)], t_dt)
            else:
                if callable(getattr(pkt, "move_to", None)):
                    pkt.move_to(ept)
                _step_play(stage, [], t_dt)
            if dst_n is not None and dst_n is not src_n and p_sc != 1.0:
                step_a: list[Any] = []
                if src_sc:
                    _scale_node(src_n, 1.0 / p_sc, play_fn, step_a)
                    src_sc = False
                _scale_node(dst_n, p_sc, play_fn, step_a)
                dst_sc = True
                _step_play(stage, step_a, p_dt)
        finally:
            # Guarantee exact 1.0x scale restoration and ephemeral packet cleanup.
            rest: list[Any] = []
            if src_sc:
                _scale_node(src_n, 1.0 / p_sc, play_fn, rest)
            if dst_sc:
                _scale_node(dst_n, 1.0 / p_sc, play_fn, rest)
            if rest:
                _step_play(stage, rest, p_dt)
            if callable(rem_fn):
                rem_fn(pkt)
            record_scene_snapshot(sc, stage._layout)


# Remap logical 1-based line ranges across wrapped physical code_card lines.
def _remap_line_ranges(
    inner: Any, code_mob: Any, line_ranges: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Map logical 1-based `line_ranges` through `_lucidia_code_line_map` if present."""
    # Check both outer code_card group and inner Code mobject for stored line mapping.
    line_map = getattr(code_mob, "_lucidia_code_line_map", None) or getattr(
        inner, "_lucidia_code_line_map", None
    )
    if not line_map:
        return list(line_ranges)
    n_orig = len(line_map)
    last_phys = int(line_map[-1][1])
    mapped: list[tuple[int, int]] = []
    # Expand each original line to its full wrapped [phys_start, phys_end] span.
    for s_ln, e_ln in line_ranges:
        ms = int(line_map[s_ln - 1][0]) if s_ln <= n_orig else last_phys + (s_ln - n_orig)
        me = int(line_map[e_ln - 1][1]) if e_ln <= n_orig else last_phys + (e_ln - n_orig)
        mapped.append((ms, max(ms, me)))
    return mapped


# Compute vertical `(y_center, bar_height)` bands from `.code_lines` or line subdivision.
def _line_bands(inner: Any, ranges: Sequence[tuple[int, int]]) -> list[tuple[float, float]]:
    """Compute world-space `(y_center, bar_height)` for each 1-based code line range."""
    max_end = max(e for _, e in ranges)
    if (lines := getattr(inner, "code_lines", None)) is not None and len(lines) >= max_end:
        out: list[tuple[float, float]] = []
        for s_ln, e_ln in ranges:
            sel = lines[s_ln - 1 : e_ln]
            yt = max(_xy(ln)[1] + _mob_dim(ln, "height", 0.25) / 2.0 for ln in sel)
            yb = min(_xy(ln)[1] - _mob_dim(ln, "height", 0.25) / 2.0 for ln in sel)
            out.append(((yt + yb) / 2.0, max(0.18, yt - yb + 0.08)))
        return out
    kw = getattr(inner, "kwargs", None)
    src = getattr(inner, "code_string", None) or (
        kw.get("code_string", "") if isinstance(kw, dict) else ""
    )
    n_lines = max(len(str(src).splitlines()) if src else 0, max_end)
    _, cy = _xy(inner)
    ih = _mob_dim(inner, "height", 2.0)
    pad = min(0.18, ih * 0.08)
    top, lh = cy + ih / 2.0 - pad, max(0.08, (ih - 2.0 * pad) / max(1, n_lines))
    return [(top - ((s - 1 + e) / 2.0) * lh, max(0.16, (e - s + 1) * lh + 0.04)) for s, e in ranges]


def highlight_code_lines(
    stage: Any,
    code_mob: Any,
    line_ranges: Sequence[tuple[int, int]],
    *,
    cue_times: Sequence[float] | None = None,
    end_time: float | None = None,
    beat_span: tuple[float, float] | None = None,
    run_time: float = 0.45,
    hold_per_step: float = 0.35,
    highlight_color: str | None = None,
) -> None:
    """Glide a translucent spotlight bar across 1-based `line_ranges` of a `code_card`.

    Args:
        stage: Active `BeatStage` or `CameraStage` managing the scene timeline.
        code_mob: Built `code_card` group or `manim.Code` mobject.
        line_ranges: Sequence of 1-based `(start_line, end_line)` inclusive tuples.
        cue_times: Optional cue timestamps synced to each range step.
        end_time: Optional end timestamp for auto-spreading step cues.
        beat_span: Optional `(start, end)` beat window bounds for cue resolution.
        run_time: Glide transition duration in seconds (`> 0.0`).
        hold_per_step: Hold duration per range when explicit cues are omitted (`>= 0.0`).
        highlight_color: Optional hex color overriding `stage._accent_color`.

    Raises:
        RenderError: If `code_mob` is `None`.
        ValueError: If any line range is invalid or `run_time <= 0.0` / `hold_per_step < 0.0`.
    """
    if code_mob is None:
        raise RenderError("highlight_code_lines requires a non-None code_mob.")
    run_t, hold_t = _num(run_time, "run_time"), _num(hold_per_step, "hold_per_step")
    if run_t <= 0.0 or hold_t < 0.0:
        raise ValueError("highlight_code_lines requires run_time > 0.0 and hold_per_step >= 0.0.")
    if not line_ranges:
        return
    for s_ln, e_ln in line_ranges:
        bad = isinstance(s_ln, bool) or isinstance(e_ln, bool)
        if bad or not isinstance(s_ln, int) or not isinstance(e_ln, int) or s_ln < 1 or e_ln < s_ln:
            raise ValueError(f"Invalid 1-based code line range {(s_ln, e_ln)!r}.")
    # Unwrap code_card wrapper so bar width spans the full Code container.
    kids = _kids(code_mob)
    inner = kids[0] if getattr(code_mob, "_lucidia_label", "") == "code_card" and kids else code_mob
    cx, _ = _xy(inner)
    # Remap original line ranges onto wrapped physical lines when code_card wrapped text.
    mapped_ranges = _remap_line_ranges(inner, code_mob, line_ranges)
    bar_w = max(0.4, _mob_dim(inner, "width", 4.0) - 0.16)
    bands = _line_bands(inner, mapped_ranges)
    has_cues = cue_times is not None or beat_span is not None or end_time is not None
    step_min = max(0.2, run_t + hold_t)
    cues = (
        _cues(len(line_ranges), cue_times, beat_span, stage._elapsed, end_time, step_min)
        if has_cues
        else ()
    )

    manim = _load_manim()
    col = highlight_color or getattr(stage, "_accent_color", "#38BDF8")
    rrect, rect, fade_in, fade_out, tf_cls = _attrs(
        manim, "RoundedRectangle", "Rectangle", "FadeIn", "FadeOut", "Transform"
    )
    if not callable(r_cls := rrect or rect):
        raise RenderError("Manim Rectangle/RoundedRectangle unavailable for highlight bar.")
    sc, play_fn, add_fn, rem_fn = stage._scene, *_attrs(stage._scene, "play", "add", "remove")

    # Build a telemetry-ignored translucent highlight rectangle for one line band.
    def _bar(yp: float, bh: float) -> Any:
        """Build a telemetry-ignored highlight bar centered at vertical coordinate `yp`."""
        kw: dict[str, Any] = {
            "width": bar_w,
            "height": bh,
            "fill_color": col,
            "fill_opacity": 0.22,
            "stroke_color": col,
            "stroke_width": 1.5,
        }
        if r_cls is rrect:
            kw["corner_radius"] = 0.06
        mob = r_cls(**kw)
        mob._lucidia_ignore_telemetry = True
        if callable(getattr(mob, "move_to", None)):
            mob.move_to([cx, yp, 0.0])
        return mob

    bar: Any = None
    try:
        # Fade in highlight bar on the first range, then glide smoothly across subsequent bands.
        for idx, (by, bh) in enumerate(bands):
            if has_cues:
                stage.hold_until(cues[idx])
            if idx == 0:
                bar = _bar(by, bh)
                if callable(fade_in) and callable(play_fn):
                    _step_play(stage, [fade_in(bar)], run_t)
                else:
                    if callable(add_fn):
                        add_fn(bar)
                    _step_play(stage, [], run_t)
            elif callable(tf_cls) and callable(play_fn):
                _step_play(stage, [tf_cls(bar, _bar(by, bh))], run_t)
            elif hasattr(bar, "animate") and callable(getattr(bar.animate, "move_to", None)):
                _step_play(stage, [bar.animate.move_to([cx, by, 0.0])], run_t)
            else:
                if callable(getattr(bar, "move_to", None)):
                    bar.move_to([cx, by, 0.0])
                _step_play(stage, [], run_t)
            record_scene_snapshot(sc, stage._layout)
            if not has_cues and hold_t > 0.02:
                stage.hold(hold_t)
    finally:
        # Fade out and remove the temporary highlight bar cleanly.
        if bar is not None:
            if callable(fade_out) and callable(play_fn):
                _step_play(stage, [fade_out(bar)], min(0.22, run_t))
            if callable(rem_fn):
                rem_fn(bar)
            record_scene_snapshot(sc, stage._layout)


# Unwrap tagged DAG nodes, barrier zones, or progressive parts without divider strokes.
def _unwrap_items(items: Any) -> list[Any]:
    """Extract spotlightable children in priority order without barrier dividers."""
    if items is None:
        return []
    for attr in ("_lucidia_dag_nodes", "_lucidia_barrier_zones", "_lucidia_progressive_parts"):
        if (tagged := getattr(items, attr, None)) is not None:
            return [it for it in tagged if it is not None]
    if isinstance(items, (list, tuple)):
        return [it for it in items if it is not None]
    if kids := _kids(items):
        return [it for it in kids if it is not None]
    if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
        return [it for it in items if it is not None]
    return [items]


def _outer_frame(item: Any) -> Any | None:
    """Return outer frame `RoundedRectangle`/`Rectangle` child safely."""
    kids = _kids(item)
    if type(item).__name__ in _FRAME_NAMES:
        return item
    return kids[0] if kids and type(kids[0]).__name__ in _FRAME_NAMES else None


# Inspect or update outer frame child stroke without calling stroke methods on a Group.
def _stroke_ops(item: Any, color: Any = None) -> Any:
    """Read (`color is None`) or set (`color is not None`) outer frame child stroke."""
    if (frame := _outer_frame(item)) is None:
        return None
    if color is None:
        if callable(fn := getattr(frame, "get_stroke_color", None)):
            try:
                return fn()
            except (AttributeError, TypeError):
                pass
        kw = getattr(frame, "kwargs", None)
        return getattr(frame, "stroke_color", None) or (
            kw.get("stroke_color") if isinstance(kw, dict) else None
        )
    if callable(sfn := getattr(frame, "set_stroke", None)):
        try:
            sfn(color=color)
        except TypeError:
            sfn(color)
    return None


# Gather `[mob]` if `mob.set_opacity` is callable, else recursive child opacity targets.
def _opacity_targets(mob: Any) -> list[Any]:
    """Return mobjects exposing `set_opacity` (`[mob]` or recursive children)."""
    if callable(getattr(mob, "set_opacity", None)):
        return [mob]
    targets: list[Any] = []
    for child in _kids(mob):
        targets.extend(_opacity_targets(child))
    return targets


# Apply or queue opacity and scale animations safely across Manim and test doubles.
def _queue_op_scale(
    mob: Any, op: float | None, mult: float, play_fn: Any, anims: list[Any]
) -> None:
    """Apply or queue opacity and scale transitions safely across real/stub mobjects."""
    anim = getattr(mob, "animate", None)
    can_sc = anim is not None and callable(getattr(anim, "scale", None))
    if op is None:
        if mult != 1.0:
            if anim is not None and can_sc and callable(play_fn):
                anims.append(anim.scale(mult))
            elif callable(getattr(mob, "scale", None)):
                mob.scale(mult)
        return
    # Direct path when mob itself exposes set_opacity (VMobject, VGroup, or stub).
    if callable(getattr(mob, "set_opacity", None)):
        can_op = anim is not None and callable(getattr(anim, "set_opacity", None))
        if anim is not None and can_op and callable(play_fn):
            ch = anim.set_opacity(op)
            if mult != 1.0 and can_sc:
                ch = ch.scale(mult)
            elif mult != 1.0 and callable(getattr(mob, "scale", None)):
                mob.scale(mult)
            anims.append(ch)
            return
        mob.set_opacity(op)
        if mult != 1.0:
            if anim is not None and can_sc and callable(play_fn):
                anims.append(anim.scale(mult))
            elif callable(getattr(mob, "scale", None)):
                mob.scale(mult)
        return

    # Group lacks set_opacity: update descendants directly before Group.animate.scale.
    targets = _opacity_targets(mob)
    if mult != 1.0:
        for t in targets:
            t.set_opacity(op)
        if anim is not None and can_sc and callable(play_fn):
            anims.append(anim.scale(mult))
        elif callable(getattr(mob, "scale", None)):
            mob.scale(mult)
        return
    for t in targets:
        t_anim = getattr(t, "animate", None)
        if (
            t_anim is not None
            and callable(getattr(t_anim, "set_opacity", None))
            and callable(play_fn)
        ):
            anims.append(t_anim.set_opacity(op))
        else:
            t.set_opacity(op)


def spotlight_sequence(
    stage: Any,
    items: Any,
    cue_times: Sequence[float] | None = None,
    *,
    end_time: float | None = None,
    beat_span: tuple[float, float] | None = None,
    dim_opacity: float = 0.28,
    active_scale: float = 1.04,
    step_duration: float = 0.55,
    accent_color: str | None = None,
    restore: bool = True,
) -> None:
    """Sequentially spotlight each item while gently dimming inactive siblings.

    Args:
        stage: Active `BeatStage` or `CameraStage` managing the scene timeline.
        items: Sequence of mobjects or composite kit Group (`feature_cards`,
            `architecture_dag`, `barrier_split`, `mini_bar_chart`).
        cue_times: Optional cue timestamps synced to each item highlight.
        end_time: Optional end timestamp for auto-spreading step cues.
        beat_span: Optional `(start, end)` beat window bounds for cue resolution.
        dim_opacity: Opacity applied to inactive siblings in `[0.05, 1.0]`.
        active_scale: Scale multiplier applied to the active item (`> 0.0`).
        step_duration: Nominal step duration in seconds (`> 0.0`).
        accent_color: Optional hex stroke highlight applied to active card frame.
        restore: When True, restores all items to `opacity=1.0`, `1.0x` scale, and
            original frame stroke color after the sequence finishes.

    Raises:
        ValueError: If `dim_opacity` is outside `[0.05, 1.0]`, `active_scale <= 0.0`,
            or `step_duration <= 0.0`.
    """
    dim_op = _num(dim_opacity, "dim_opacity")
    act_sc, step_dt = _num(active_scale, "active_scale"), _num(step_duration, "step_duration")
    if not (0.05 <= dim_op <= 1.0) or act_sc <= 0.0 or step_dt <= 0.0:
        raise ValueError("Invalid spotlight_sequence dim_opacity, active_scale, or step_duration.")
    if not (item_list := _unwrap_items(items)):
        return
    cues = _cues(len(item_list), cue_times, beat_span, stage._elapsed, end_time, step_dt)
    orig_strokes = []
    for it in item_list:
        fr = _outer_frame(it)
        orig_c = getattr(fr, "_lucidia_orig_stroke", None) if fr is not None else None
        if orig_c is None and fr is not None:
            orig_c = _stroke_ops(it)
            if orig_c is not None and accent_color is not None:
                fr._lucidia_orig_stroke = orig_c
        orig_strokes.append(orig_c)
    sc, play_fn = stage._scene, getattr(stage._scene, "play", None)
    trans_dt, scaled_idx = min(0.28, max(0.10, step_dt * 0.45)), None
    try:
        # Dim inactive siblings and pop the active item across each resolved cue.
        for idx, cue_t in enumerate(cues):
            stage.hold_until(cue_t)
            anims: list[Any] = []
            for j, mob in enumerate(item_list):
                unscale = scaled_idx == j and act_sc != 1.0
                upscale = j == idx and act_sc != 1.0 and scaled_idx != j
                mult = (1.0 / act_sc) if unscale else (act_sc if upscale else 1.0)
                _queue_op_scale(mob, 1.0 if j == idx else dim_op, mult, play_fn, anims)
                if j == idx and accent_color is not None:
                    _stroke_ops(mob, accent_color)
                elif scaled_idx == j and orig_strokes[j] is not None:
                    _stroke_ops(mob, orig_strokes[j])
            scaled_idx = idx if act_sc != 1.0 else None
            _step_play(stage, anims, trans_dt)
            record_scene_snapshot(sc, stage._layout)
    finally:
        # Always restore active item scale symmetrically; reset opacity/strokes when restore=True.
        rest: list[Any] = []
        if restore:
            for j, mob in enumerate(item_list):
                m_r = (1.0 / act_sc) if (scaled_idx == j and act_sc != 1.0) else 1.0
                _queue_op_scale(mob, 1.0, m_r, play_fn, rest)
                if orig_strokes[j] is not None:
                    _stroke_ops(mob, orig_strokes[j])
                if (fr := _outer_frame(mob)) is not None and hasattr(fr, "_lucidia_orig_stroke"):
                    delattr(fr, "_lucidia_orig_stroke")
        elif scaled_idx is not None and act_sc != 1.0:
            _queue_op_scale(item_list[scaled_idx], None, 1.0 / act_sc, play_fn, rest)
        if rest or (scaled_idx is not None and act_sc != 1.0):
            _step_play(stage, rest, min(0.25, step_dt * 0.4))
            record_scene_snapshot(sc, stage._layout)


# Return True when a mobject is a Group, VDict, or tagged multi-part kit composite.
def _is_composite(mob: Any) -> bool:
    """Return True when `mob` is a Group, VDict, or multi-part kit composite."""
    attrs = (
        "_lucidia_progressive_parts",
        "_lucidia_dag_nodes",
        "_lucidia_barrier_zones",
        "_lucidia_bar_chart",
    )
    return type(mob).__name__ in _COMPOSITE_NAMES or any(bool(getattr(mob, a, None)) for a in attrs)


def morph_beat(
    stage: Any,
    outgoing: Any,
    incoming: Any,
    *,
    header: str | None = None,
    run_time: float = 0.6,
) -> Any:
    """Smoothly morph `outgoing` beat content into `incoming` on `BeatStage` or `CameraStage`.

    Args:
        stage: Active `BeatStage` or `CameraStage` managing the scene timeline.
        outgoing: Existing beat mobject to morph out (or `None` to fade in `incoming`).
        incoming: New beat mobject to fit and transition onto the stage.
        header: Optional short section headline placed above `incoming`.
        run_time: Morph transition duration in seconds (`> 0.0`).

    Returns:
        Positioned `incoming` mobject registered in `stage._active_beat`.

    Raises:
        RenderError: If `incoming` is `None`.
        ValueError: If `run_time <= 0.0`.
    """
    if incoming is None:
        raise RenderError("morph_beat requires a non-None incoming mobject.")
    if (dt := _num(run_time, "run_time")) <= 0.0:
        raise ValueError(f"morph_beat requires run_time > 0.0, got {run_time!r}.")

    manim = _load_manim()
    sc, play_fn, add_fn, rem_fn = stage._scene, *_attrs(stage._scene, "play", "add", "remove")
    fade_in, fade_out, repl_cls = _attrs(manim, "FadeIn", "FadeOut", "ReplacementTransform")
    # Clear stale beat mobjects (e.g. previous header) while keeping `outgoing` for morphing.
    seen, stale = set(stage._persistent_ids), []
    for m in (*getattr(sc, "mobjects", ()), *stage._active_beat):
        if m is not None and id(m) not in seen and m is not outgoing and m is not incoming:
            seen.add(id(m))
            stale.append(m)
    if stale:
        if callable(fade_out) and callable(play_fn):
            _step_play(stage, [fade_out(m) for m in stale], min(0.22, max(0.10, dt * 0.35)))
        if callable(rem_fn):
            rem_fn(*stale)
    stage._active_beat = [m for m in stage._active_beat if m is outgoing]

    # Reset zoomed/panned CameraStage framing before transitioning to the incoming beat.
    if callable(reset_cam := getattr(stage, "_reset_camera_if_moved", None)):
        reset_cam(min(0.22, max(0.10, dt * 0.35)))

    # Build optional header and fit `incoming` inside safe content bounds.
    top_limit, bot_limit = stage._layout.y_max_safe - 0.26, stage._content_y_min + 0.18
    if callable(build_hdr := getattr(stage, "_build_header_mob", None)):
        hdr, top_limit = build_hdr(header, top_limit)
    elif header is not None and header.strip():
        hdr = _lbl(header, stage._layout, stage._font_profile, 30.0, 0.92, 52, stage._accent_color)
        hdr_h = _mob_dim(hdr, "height", 0.45)
        hdr.move_to([0.0, top_limit - hdr_h / 2.0, 0.0])
        top_limit -= hdr_h + 0.18
    else:
        hdr = None
    stage._fit_content(incoming, top_limit, bot_limit)

    # Use ReplacementTransform for compatible single VMobjects; Group fallback uses FadeOut+FadeIn.
    can_morph = (
        outgoing is not None
        and callable(repl_cls)
        and not (_is_composite(outgoing) or _is_composite(incoming))
    )
    anims: list[Any] = []
    if can_morph:
        anims = [
            repl_cls(outgoing, incoming),
            *([fade_in(hdr)] if hdr and callable(fade_in) else []),
        ]
    elif callable(fade_in):
        anims = [
            *([fade_out(outgoing)] if outgoing is not None and callable(fade_out) else []),
            *([fade_in(hdr)] if hdr is not None else []),
            fade_in(incoming),
        ]
    if anims and callable(play_fn):
        _step_play(stage, anims, dt)
    else:
        if outgoing is not None and outgoing is not incoming and callable(rem_fn):
            rem_fn(outgoing)
        if callable(add_fn):
            add_fn(*([hdr, incoming] if hdr is not None else [incoming]))
        _step_play(stage, [], dt)

    # Retire outgoing and register incoming (+ header) in scene and active_beat.
    if outgoing is not None and outgoing is not incoming:
        if callable(rem_fn) and outgoing in getattr(sc, "mobjects", ()):
            rem_fn(outgoing)
        stage._active_beat = [m for m in stage._active_beat if m is not outgoing]
    for mob in (hdr, incoming):
        if mob is not None:
            if mob not in getattr(sc, "mobjects", ()) and callable(add_fn):
                add_fn(mob)
            if mob not in stage._active_beat and id(mob) not in stage._persistent_ids:
                stage._active_beat.append(mob)
    record_scene_snapshot(sc, stage._layout)
    return incoming


__all__ = [
    "animate_flow",
    "highlight_code_lines",
    "morph_beat",
    "resolve_cue_times",
    "spotlight_sequence",
]
