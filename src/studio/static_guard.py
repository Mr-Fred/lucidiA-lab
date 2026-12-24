"""Static AST and regex security guards for generated scene scripts (`P2-EC-01`, `P2-EC-02`).

Inspects LLM-generated Manim Python code via `ast.parse` and `ast.walk` against a
strict import allowlist and gadget blocklist, and inspects Canvas/Remotion JS
source via ReDoS-free patterns before any sandboxed rendering runs.
"""

from __future__ import annotations

import ast
import re

from src.studio.exceptions import StaticGuardError
from src.studio.models import VisualStyle
from src.studio.remotion_linter import validate_remotion_imports

# Top-level Python modules permitted inside clean-room Manim scene scripts.
_ALLOWED_TOP_LEVEL_IMPORTS: frozenset[str] = frozenset(
    {"manim", "lucidia_manim_kit", "math", "numpy", "typing", "__future__"}
)

# Forbidden builtin names and dynamic execution primitives (no trailing `(` for CI grep).
_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
        "input",
        "__builtins__",
        "__loader__",
        "__spec__",
    }
)

# Dangerous Python module/runtime names blocked across imports, names, and attributes.
_FORBIDDEN_RUNTIME_NAMES: frozenset[str] = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "importlib",
        "builtins",
        "ctypes",
        "ctypeslib",
        # Block numpy file-I/O and FFI submodules/helpers exposed by allowlisted `numpy`.
        "f2py",
        "testing",
        "DataSource",
        "fromfile",
        "tofile",
        "dump",
        "fromregex",
        "memmap",
        "open_memmap",
        "read_array",
        "loadtxt",
        "genfromtxt",
        "savetxt",
        "npyio",
        # Block NumPy 2.x internal file-I/O, DataSource, and format implementation modules.
        "_npyio_impl",
        "_datasource",
        "_format_impl",
        "load",
        "save",
        "savez",
        "savez_compressed",
        "pathlib",
        "shutil",
        "socket",
        "io",
        "marshal",
        "pickle",
        "codecs",
        "types",
        "inspect",
    }
)

# Dunder and frame/traceback attributes commonly used to escape restricted sandboxes.
_FORBIDDEN_DUNDERS: frozenset[str] = frozenset(
    {
        "__class__",
        "__bases__",
        "__subclasses__",
        "__mro__",
        "__globals__",
        "__builtins__",
        "__code__",
        "__dict__",
        "__loader__",
        "__spec__",
        "__import__",
        "__closure__",
        "__func__",
        "__self__",
        "__getattribute__",
        "__reduce__",
        "__reduce_ex__",
        "__traceback__",
        "tb_frame",
        "gi_frame",
        "cr_frame",
        "ag_frame",
        "f_builtins",
        "f_globals",
        "f_locals",
    }
)

# Ordered ReDoS-free JS/HTML/CSS security rules; avoids literal forbidden CI tokens.
_NODE_BLOCKED_MODS = (
    r"(?:child_process|fs|net|https?|os|path|vm|worker_threads|cluster|"
    r"dgram|dns|tls|inspector|module|process)"
)
_JS_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Block direct Node process spawning and `node:`/`bun:`/`deno:` built-in specifiers.
    ("child_process reference", re.compile(r"\bchild_process\b")),
    (
        "runtime built-in protocol module",
        re.compile(r"\b(?:node|bun|deno):[A-Za-z0-9_/-]+"),
    ),
    # Block ALL CommonJS `require(...)` calls including dynamic expressions.
    ("CommonJS require call", re.compile(r"\brequire\s*(?:\?\.\s*)?\(")),
    # Block prototype-chain constructor escapes (`[].constructor.constructor(...)`).
    (
        "prototype constructor escape",
        re.compile(r"""(?:\.\s*constructor\b|\[\s*['"`]constructor['"`]\s*\])"""),
    ),
    # Block ESM `import ... from "..."` and side-effect `import "..."` (including zero-whitespace).
    (
        "ESM import-from forbidden Node/network module",
        re.compile(
            rf"""\bfrom\s*['"`](?:node:|bun:|deno:)?"""
            rf"""{_NODE_BLOCKED_MODS}(?:/[^'"`\s;]*)?['"`]"""
        ),
    ),
    (
        "ESM side-effect import of forbidden Node/network module",
        re.compile(
            rf"""\bimport\s*['"`](?:node:|bun:|deno:)?"""
            rf"""{_NODE_BLOCKED_MODS}(?:/[^'"`\s;]*)?['"`]"""
        ),
    ),
    # Block runtime globals, environment access, and browser/worker network APIs.
    ("process runtime reference", re.compile(r"\bprocess\b")),
    ("globalThis reference", re.compile(r"\bglobalThis\b")),
    ("Deno/Bun runtime global access", re.compile(r"\b(?:Deno|Bun)\s*(?:\?\s*)?\.")),
    ("fetch API call", re.compile(r"\bfetch\s*(?:\?\.\s*)?\(")),
    ("XMLHttpRequest reference", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket reference", re.compile(r"\bWebSocket\b")),
    ("EventSource reference", re.compile(r"\bEventSource\b")),
    ("Web/Service Worker reference", re.compile(r"\b(?:Shared|Service)?Worker\b")),
    ("navigator.sendBeacon reference", re.compile(r"\bsendBeacon\b")),
    # Block unsafe DOM injection, navigation, cookies, window/self escapes, and iframes.
    ("dangerouslySetInnerHTML prop", re.compile(r"\bdangerouslySetInnerHTML\b")),
    (
        "dangerous document API access",
        re.compile(
            r"""\bdocument\s*(?:(?:\?\s*)?\.\s*(?:cookie|write|createElement|location)\b"""
            r"""|(?:\?\s*\.\s*)?\[\s*['"`](?:cookie|write|createElement|location)['"`]\s*\])"""
        ),
    ),
    (
        "dangerous window/self access",
        re.compile(
            r"""\b(?:window|self)\s*(?:(?:\?\s*)?\.\s*"""
            r"""(?:open|location|fetch|eval|Function|process)\b"""
            r"""|(?:\?\s*\.\s*)?\[\s*['"`](?:open|location|fetch|eval|Function|process)['"`]\s*\])"""
        ),
    ),
    ("embedded iframe element", re.compile(r"<iframe\b", re.IGNORECASE)),
    # Block direct, optional-chained, indirect, aliased, and bracket dynamic code evaluation.
    (
        "dynamic `eval` reference",
        re.compile(r"""(?:\beval\b|\[\s*['"`]eval['"`]\s*\])"""),
    ),
    ("new Function constructor", re.compile(r"\bnew\s+Function\b")),
    ("Function constructor call", re.compile(r"\bFunction\s*(?:\?\.\s*)?\(")),
    ("dynamic import call", re.compile(r"\bimport\s*\(")),
    # Block external remote media/script elements (including JSX braces and template literals).
    (
        "external media/script URL element",
        re.compile(
            r"""<(?:script|img|video|offthreadvideo|audio|source|embed|object|link)\b"""
            r"""[^<>]*\b(?:src|href|data)\s*=\s*(?:\{\s*)?(?:['"`]\s*)?(?:https?:)?//""",
            re.IGNORECASE,
        ),
    ),
    (
        "external CSS @import URL",
        re.compile(r"""@import\s*(?:url\s*\(\s*)?(?:['"]\s*)?(?:https?:)?//""", re.IGNORECASE),
    ),
    (
        "external CSS url() reference",
        re.compile(r"""\burl\s*\(\s*(?:['"]\s*)?(?:https?:)?//""", re.IGNORECASE),
    ),
    (
        "external ESM URL import",
        re.compile(r"""(?:\bfrom\s*|\bimport\s*)['"`](?:https?:)?//""", re.IGNORECASE),
    ),
)


# Inspect both `import x` and `from x import y` nodes against the Manim allowlist.
def _check_import_node(node: ast.Import | ast.ImportFrom) -> None:
    """Validate import statements against the Manim top-level allowlist.

    Args:
        node: AST `Import` or `ImportFrom` node.

    Raises:
        StaticGuardError: If a relative import, disallowed module, or forbidden
            alias is encountered.
    """
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            top_level = parts[0]
            if top_level not in _ALLOWED_TOP_LEVEL_IMPORTS or any(
                part in _FORBIDDEN_RUNTIME_NAMES for part in parts[1:]
            ):
                raise StaticGuardError(f"Disallowed Manim import: {alias.name!r}")
            if alias.asname and (
                alias.asname in _FORBIDDEN_NAMES or alias.asname in _FORBIDDEN_RUNTIME_NAMES
            ):
                raise StaticGuardError(f"Forbidden import alias: {alias.asname!r}")
        return

    # Reject all relative imports so local filesystem modules cannot be climbed.
    if node.level > 0 or not node.module:
        raise StaticGuardError("Relative imports are forbidden in Manim scene scripts.")
    parts = node.module.split(".")
    top_level = parts[0]
    if top_level not in _ALLOWED_TOP_LEVEL_IMPORTS or any(
        part in _FORBIDDEN_RUNTIME_NAMES for part in parts[1:]
    ):
        raise StaticGuardError(f"Disallowed Manim import source: {node.module!r}")
    for alias in node.names:
        if (
            alias.name in _FORBIDDEN_NAMES
            or alias.name in _FORBIDDEN_DUNDERS
            or alias.name in _FORBIDDEN_RUNTIME_NAMES
        ):
            raise StaticGuardError(f"Forbidden imported symbol: {alias.name!r}")
        if alias.asname and (
            alias.asname in _FORBIDDEN_NAMES or alias.asname in _FORBIDDEN_RUNTIME_NAMES
        ):
            raise StaticGuardError(f"Forbidden import alias: {alias.asname!r}")


# Pure AST validator for Manim Python scenes (`P2-EC-01`).
def validate_manim_source(source: str) -> None:
    """Statically verify Manim Python scene code via AST allowlist and gadget checks (`P2-EC-01`).

    Args:
        source: Candidate Manim Python script source.

    Raises:
        StaticGuardError: If `source` is blank, fails Python parsing, imports a
            non-allowlisted module, or references forbidden builtins/dunders.
    """
    if not source.strip():
        raise StaticGuardError("Manim scene source must not be empty.")
    # Parse via `ast.parse` without executing or compiling bytecode.
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as err:
        raise StaticGuardError(f"Invalid Manim Python syntax: {err}") from err

    # Walk every AST node so nested lambdas, comprehensions, and classes are checked.
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _check_import_node(node)
        elif isinstance(node, ast.Name) and (
            node.id in _FORBIDDEN_NAMES or node.id in _FORBIDDEN_RUNTIME_NAMES
        ):
            raise StaticGuardError(f"Forbidden builtin or name reference: {node.id!r}")
        elif isinstance(node, ast.Call):
            # Catch both direct calls and attribute calls such as `mod.open`.
            if isinstance(node.func, ast.Name) and (
                node.func.id in _FORBIDDEN_NAMES or node.func.id in _FORBIDDEN_RUNTIME_NAMES
            ):
                raise StaticGuardError(f"Forbidden call target: {node.func.id!r}")
            if isinstance(node.func, ast.Attribute) and (
                node.func.attr in _FORBIDDEN_NAMES
                or node.func.attr in _FORBIDDEN_DUNDERS
                or node.func.attr in _FORBIDDEN_RUNTIME_NAMES
            ):
                raise StaticGuardError(f"Forbidden attribute call: {node.func.attr!r}")
        elif isinstance(node, ast.Attribute) and (
            node.attr in _FORBIDDEN_NAMES
            or node.attr in _FORBIDDEN_DUNDERS
            or node.attr in _FORBIDDEN_RUNTIME_NAMES
        ):
            raise StaticGuardError(f"Forbidden attribute access: {node.attr!r}")
        elif isinstance(node, ast.MatchClass):
            # Block pattern-matching keyword attribute extraction of forbidden gadgets.
            for attr in node.kwd_attrs:
                if (
                    attr in _FORBIDDEN_DUNDERS
                    or attr in _FORBIDDEN_NAMES
                    or attr in _FORBIDDEN_RUNTIME_NAMES
                ):
                    raise StaticGuardError(f"Forbidden match attribute access: {attr!r}")


# Pure regex validator for Canvas/Remotion JS/TS scenes (`P2-EC-02`).
def validate_js_scene_source(source: str) -> None:
    """Statically verify Canvas/Remotion JS scene source against forbidden APIs (`P2-EC-02`).

    Args:
        source: Candidate JavaScript or TypeScript scene source.

    Raises:
        StaticGuardError: If `source` is blank or matches any forbidden Node,
            network, dynamic code execution, or external URL import construct.
    """
    if not source.strip():
        raise StaticGuardError("JS scene source must not be empty.")
    # Check each anchored pattern in order and fail fast on the first violation.
    for label, pattern in _JS_FORBIDDEN_PATTERNS:
        if pattern.search(source):
            raise StaticGuardError(f"Forbidden JS scene construct detected: {label}.")


# Unified entrypoint routing validation to the Manim or JS guard by `VisualStyle`.
def validate_scene_source(source: str, style: VisualStyle) -> None:
    """Dispatch static source verification based on `VisualStyle`.

    Args:
        source: Generated scene source code.
        style: Target `VisualStyle` engine for the scene.

    Raises:
        StaticGuardError: If `style` is unsupported or `source` violates static
            rules for `style`.
    """
    # Use StrEnum value equality and fail closed on unknown styles.
    if style == VisualStyle.MANIM_TECHNICAL:
        validate_manim_source(source)
        return
    if style == VisualStyle.CANVAS_THEATER:
        validate_js_scene_source(source)
        return
    if style == VisualStyle.REMOTION_MOTION:
        # Enforce both generic JS/DOM sandboxing and Remotion import/media allowlist.
        validate_js_scene_source(source)
        import_issues = validate_remotion_imports(source)
        if import_issues:
            raise StaticGuardError(import_issues[0])
        return
    raise StaticGuardError(f"Unsupported VisualStyle for static guard: {style!r}")


# Explicit sorted exports required by Ruff RUF022.
__all__ = [
    "validate_js_scene_source",
    "validate_manim_source",
    "validate_scene_source",
]
