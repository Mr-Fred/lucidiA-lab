"""Loopback-only HTTP sidecar server for Phase 3 Track B local GPU workers.

Implements the `local_http` contract consumed by `MediaWorkerHttpClient`
(`GET /health`, `POST /generate/image`, `POST /generate/video`,
`POST /generate/sfx`) with pure synchronous `dispatch_worker_request(...)` for
zero-socket testing, strict loopback-only host binding, `64 KB` request caps,
and lazy `diffusers`/`torch` pipeline loading with VRAM cache flushing.
"""

from __future__ import annotations

import argparse
import gc
import importlib
import inspect
import io
import json
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from src.adapters.gpu_resource_lock import GpuResourceLock
from src.ports.media_worker_profiles import MediaWorkerProfile, get_media_worker_profile

_logger = logging.getLogger(__name__)
# Restrict binding strictly to loopback addresses so local GPU workers never expose externally.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
# Cap JSON request bodies to prevent unbounded memory allocation on local sidecar.
_MAX_REQUEST_BYTES = 65_536
_ROUTES: dict[str, tuple[str, str]] = {
    "/generate/image": ("image", "image/png"),
    "/generate/video": ("video", "video/mp4"),
    "/generate/sfx": ("sfx", "audio/wav"),
}

type WorkerGeneratorFn = Callable[[dict[str, Any]], bytes]


# Reject wildcard or non-loopback bind hosts fail-closed.
def _validate_loopback_host(host: str) -> str:
    """Validate that `host` is a loopback address (`127.0.0.1`, `::1`, `localhost`).

    Args:
        host: Requested bind address string.

    Returns:
        Stripped validated loopback host.

    Raises:
        ValueError: If `host` is blank, `0.0.0.0`, or non-loopback.
    """
    cleaned = host.strip()
    if cleaned not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Colab media worker must bind strictly to loopback ({sorted(_LOOPBACK_HOSTS)}), "
            f"got {host!r}."
        )
    return cleaned


# Validate generation JSON fields before invoking heavy GPU diffusion pipelines.
def _validate_payload(modality: str, payload: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate flat JSON payload fields for `image`, `video`, or `sfx` routes."""
    if not isinstance(payload, dict):
        return None, "Request body must be a JSON object."
    # Check prompt non-blankness before modality-specific numeric bounds.
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, "'prompt' must be a non-empty string."
    if modality in ("image", "video"):
        for dim_key in ("width", "height"):
            dim = payload.get(dim_key)
            # Reject booleans explicitly because bool subclasses int in Python.
            if (
                isinstance(dim, bool)
                or not isinstance(dim, int)
                or not (256 <= dim <= 1920)
                or dim % 8 != 0
            ):
                return None, f"'{dim_key}' must be an int in [256, 1920] divisible by 8."
    if modality in ("video", "sfx"):
        # Enforce finite positive bounded duration to match worker DTO limits.
        dur = payload.get("duration_seconds")
        if (
            isinstance(dur, bool)
            or not isinstance(dur, (int, float))
            or not math.isfinite(dur)
            or dur <= 0
            or dur > 15.0
        ):
            return None, "'duration_seconds' must be a finite number in (0, 15.0]."
    # Bound optional sampling parameters to prevent invalid or abusive GPU requests.
    seed = payload.get("seed")
    if seed is not None and (
        isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed <= 0x7FFFFFFF)
    ):
        return None, "'seed' must be an int in [0, 2147483647]."
    steps = payload.get("num_inference_steps")
    if steps is not None and (
        isinstance(steps, bool) or not isinstance(steps, int) or not (1 <= steps <= 50)
    ):
        return None, "'num_inference_steps' must be an int in [1, 50]."
    guidance = payload.get("guidance_scale")
    if guidance is not None and (
        isinstance(guidance, bool)
        or not isinstance(guidance, (int, float))
        or not math.isfinite(guidance)
        or not (0.0 <= float(guidance) <= 20.0)
    ):
        return None, "'guidance_scale' must be a finite number in [0.0, 20.0]."
    return payload, None


# Build compact JSON error response tuple.
def _json_resp(status: int, payload: dict[str, Any]) -> tuple[int, str, bytes]:
    """Encode a JSON HTTP response tuple `(status_code, content_type, body)`."""
    return status, "application/json", json.dumps(payload).encode("utf-8")


# Pure zero-socket request dispatcher consumed by both HTTP handler and unit tests.
def dispatch_worker_request(
    method: str,
    path: str,
    body_bytes: bytes,
    *,
    profile: MediaWorkerProfile,
    generators: dict[str, WorkerGeneratorFn],
    gpu_lock: GpuResourceLock | None = None,
) -> tuple[int, str, bytes]:
    """Dispatch one HTTP worker request without touching real network sockets.

    Args:
        method: HTTP method verb (`"GET"` or `"POST"`).
        path: Normalized request path (e.g. `"/health"` or `"/generate/image"`).
        body_bytes: Raw request payload bytes.
        profile: Active `MediaWorkerProfile` reported by `/health`.
        generators: Mapping from modality (`"image"`, `"video"`, `"sfx"`) to callable.

    Returns:
        Three-tuple `(status_code, content_type, response_bytes)`.
    """
    # Parse path without query string so routing matches canonical endpoints.
    route = path.split("?", 1)[0]
    if method == "GET" and route == "/health":
        return _json_resp(
            200,
            {
                "status": "ok",
                "profile_id": profile.profile_id,
                "loaded_modalities": sorted(generators),
                "models": {
                    "image": profile.image_endpoint.model_name,
                    "video": profile.video_endpoint.model_name,
                    "sfx": profile.sfx_endpoint.model_name,
                },
            },
        )
    # Enforce POST verb, bounded body size, and valid UTF-8 JSON object.
    if route not in _ROUTES:
        return _json_resp(404, {"error": f"Unknown route: {route}"})
    if method != "POST":
        return _json_resp(405, {"error": f"Method {method} not allowed for {route}"})
    if len(body_bytes) > _MAX_REQUEST_BYTES:
        return _json_resp(413, {"error": f"Request body exceeds {_MAX_REQUEST_BYTES} bytes."})
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        return _json_resp(400, {"error": f"Invalid JSON payload: {err}"})
    # Dispatch validated payload to the bound modality generator callable.
    modality, content_type = _ROUTES[route]
    valid_payload, err_msg = _validate_payload(modality, parsed)
    if err_msg is not None or valid_payload is None:
        return _json_resp(400, {"error": err_msg or "Invalid request payload."})
    gen_fn = generators.get(modality)
    if gen_fn is None:
        return _json_resp(501, {"error": f"Modality {modality!r} generator not loaded."})
    # Serialize GPU diffusion across processes at the single worker dispatch boundary.
    lock_ctx = gpu_lock.acquire_sync("flux_worker") if gpu_lock is not None else nullcontext()
    try:
        with lock_ctx:
            out_bytes = gen_fn(valid_payload)
    except Exception as err:
        _logger.warning("Local worker generation failed for %s: %s", modality, err)
        return _json_resp(500, {"error": f"Generation failed: {err}"})
    return 200, content_type, out_bytes


# Release CUDA allocator memory between model swaps on 16-24 GB T4/L4 GPUs.
def _flush_cuda_vram(torch_mod: Any) -> None:
    """Clear Python GC and CUDA cache between lazy diffusion pipeline loads."""
    gc.collect()
    if torch_mod.cuda.is_available():
        torch_mod.cuda.empty_cache()


# Unload any active loopback Ollama model before diffusion allocates GPU VRAM.
def _unload_local_ollama_models(
    base_url: str = "http://127.0.0.1:11434",
    *,
    wait_seconds: float = 5.0,
    poll_interval: float = 0.25,
) -> None:
    """Best-effort loopback request freeing Ollama GPU memory before diffusers run.

    Args:
        base_url: Loopback Ollama HTTP base URL.
        wait_seconds: Max seconds to poll `/api/ps` waiting for models to unload.
        poll_interval: Seconds between `/api/ps` polls while waiting for unload.
    """
    try:
        with urllib.request.urlopen(f"{base_url}/api/ps", timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        unloaded_any = False
        for entry in data.get("models", ()):
            name = str(entry.get("name", "")).strip()
            if not name:
                continue
            body = json.dumps({"model": name, "keep_alive": 0}).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/api/generate",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0) as _:
                pass
            unloaded_any = True
            _logger.info("Unloaded Ollama model before diffusion: %s", name)
        # Wait briefly until Ollama reports zero loaded models after async unload.
        if unloaded_any and wait_seconds > 0.0:
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                with urllib.request.urlopen(f"{base_url}/api/ps", timeout=2.0) as resp:
                    ps_data = json.loads(resp.read().decode("utf-8"))
                if not ps_data.get("models"):
                    break
                time.sleep(poll_interval)
    except (OSError, ValueError, urllib.error.URLError):
        pass


# Wait briefly for CUDA driver VRAM reclamation after an async Ollama child exit.
def _wait_for_cuda_free_vram(
    torch_mod: Any,
    *,
    min_free_gib: float = 6.0,
    wait_seconds: float = 5.0,
    poll_interval: float = 0.25,
) -> None:
    """Poll `torch.cuda.mem_get_info` briefly until enough CUDA VRAM is free.

    Args:
        torch_mod: Imported `torch` module (or test double).
        min_free_gib: Minimum free GPU memory in GiB required before diffusion.
        wait_seconds: Maximum wall-clock seconds to wait for OS/CUDA reclamation.
        poll_interval: Sleep interval between free-memory polls.
    """
    if not torch_mod.cuda.is_available() or not hasattr(torch_mod.cuda, "mem_get_info"):
        return
    min_bytes = int(min_free_gib * (1024**3))
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            free_bytes, _total_bytes = torch_mod.cuda.mem_get_info()
        except Exception:
            return
        if int(free_bytes) >= min_bytes or time.monotonic() >= deadline:
            return
        _flush_cuda_vram(torch_mod)
        time.sleep(poll_interval)


# Resolve the explicit diffusers pipeline class to bypass AutoPipeline kolors/jit crashes.
def _resolve_diffusers_pipeline_cls(diffusers_mod: Any, model_id: str) -> Any:
    """Pick `Flux2KleinPipeline`, `ZImagePipeline`, or `AutoPipelineForText2Image`."""
    low = model_id.lower()
    if "flux" in low and "klein" in low and hasattr(diffusers_mod, "Flux2KleinPipeline"):
        return diffusers_mod.Flux2KleinPipeline
    if "z-image" in low and hasattr(diffusers_mod, "ZImagePipeline"):
        return diffusers_mod.ZImagePipeline
    return diffusers_mod.AutoPipelineForText2Image


# Drop unsupported kwargs (such as negative_prompt) and set distilled Flux2Klein defaults.
def _filter_pipe_call_kwargs(pipe: Any, call_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter `call_kwargs` against `pipe.__call__` and apply distilled step/CFG defaults."""
    resolved = dict(call_kwargs)
    try:
        params = inspect.signature(pipe.__call__).parameters
    except (TypeError, ValueError):
        return resolved
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if bool(getattr(getattr(pipe, "config", None), "is_distilled", False)):
        if accepts_var_kw or "num_inference_steps" in params:
            resolved.setdefault("num_inference_steps", 4)
        if accepts_var_kw or "guidance_scale" in params:
            resolved.setdefault("guidance_scale", 1.0)
    if accepts_var_kw:
        return resolved
    return {k: v for k, v in resolved.items() if k in params}


# Build diffusers image kwargs tuned for Turbo distilled vs standard CFG pipelines.
def _build_image_generation_kwargs(
    model_id: str, payload: dict[str, Any], generator: Any
) -> dict[str, Any]:
    """Assemble pipeline call kwargs with Turbo 9-step/CFG=0 defaults when appropriate.

    Args:
        model_id: Target diffusion model identifier.
        payload: Validated JSON request body supplying prompt and dimensions.
        generator: Seeded `torch.Generator` instance.

    Returns:
        Keyword arguments dict ready for `pipe(**kwargs)`.
    """
    kwargs: dict[str, Any] = {
        "prompt": str(payload["prompt"]),
        "width": int(payload["width"]),
        "height": int(payload["height"]),
        "generator": generator,
    }
    if "turbo" in model_id.lower():
        # Distilled Turbo pipelines run in 9 steps with CFG disabled (negative_prompt unused).
        kwargs["num_inference_steps"] = int(payload.get("num_inference_steps", 9))
        kwargs["guidance_scale"] = float(payload.get("guidance_scale", 0.0))
        if kwargs["guidance_scale"] > 0.0:
            kwargs["negative_prompt"] = str(payload.get("negative_prompt", ""))
    else:
        kwargs["negative_prompt"] = str(payload.get("negative_prompt", ""))
    return kwargs


# Lazy-load diffusers image/video generators only when running live on a GPU host.
def _load_diffusers_generators(
    profile: MediaWorkerProfile, *, use_local_lock: bool = True
) -> dict[str, WorkerGeneratorFn]:
    """Lazily bind `diffusers`/`torch` image generator for `profile`."""
    try:
        diffusers: Any = importlib.import_module("diffusers")
        torch: Any = importlib.import_module("torch")
    except ImportError as err:
        raise RuntimeError(
            "Install optional GPU packages (`torch`, `diffusers`, `accelerate`) on Colab."
        ) from err

    # Cache only one active GPU pipeline at a time and serialize CUDA access across threads.
    active_state: dict[str, Any] = {"name": None, "pipe": None}
    local_lock: Any = threading.Lock() if use_local_lock else nullcontext()

    def _gen_image(payload: dict[str, Any]) -> bytes:
        """Synthesize a PNG keyframe safely with serialized CUDA/CPU pipeline loading."""
        model_id = profile.image_endpoint.model_name
        use_cuda = bool(torch.cuda.is_available())
        device = "cuda" if use_cuda else "cpu"
        # Pick bfloat16 on Ampere+/L4, float16 on T4, and float32 on CPU fallback.
        if use_cuda and torch.cuda.is_bf16_supported():
            dtype = torch.bfloat16
        elif use_cuda:
            dtype = torch.float16
        else:
            dtype = torch.float32
        # Resolve explicit pipeline class (Flux2Klein / ZImage) to avoid kolors/torch.jit bugs.
        pipe_cls = _resolve_diffusers_pipeline_cls(diffusers, model_id)
        with local_lock:
            # Always free lingering Ollama VRAM even when the diffusers pipeline is cached.
            if use_cuda:
                _unload_local_ollama_models()
                _flush_cuda_vram(torch)
                _wait_for_cuda_free_vram(torch)
            if active_state["name"] != model_id:
                active_state["pipe"] = None
                _flush_cuda_vram(torch)
                pipe = pipe_cls.from_pretrained(model_id, torch_dtype=dtype)
                if use_cuda:
                    if profile.max_vram_gb <= 24 and hasattr(pipe, "enable_model_cpu_offload"):
                        pipe.enable_model_cpu_offload()
                    else:
                        pipe = pipe.to("cuda")
                active_state.update({"name": model_id, "pipe": pipe})
            gen = torch.Generator(device=device).manual_seed(int(payload.get("seed", 0)))
            raw_kwargs = _build_image_generation_kwargs(model_id, payload, gen)
            call_kwargs = _filter_pipe_call_kwargs(active_state["pipe"], raw_kwargs)
            result = active_state["pipe"](**call_kwargs)
            if use_cuda:
                _flush_cuda_vram(torch)
        buf = io.BytesIO()
        result.images[0].save(buf, format="PNG")
        return buf.getvalue()

    return {"image": _gen_image}


# Construct a loopback-bound ThreadingHTTPServer wrapping `dispatch_worker_request`.
def build_worker_server(
    *,
    profile_id: str = "local_l4_v2",
    host: str = "127.0.0.1",
    port: int = 8090,
    generators: dict[str, WorkerGeneratorFn] | None = None,
    gpu_lock: GpuResourceLock | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-only `ThreadingHTTPServer` for local Track B workers.

    Args:
        profile_id: Registered `MediaWorkerProfile` identifier.
        host: Strict loopback bind address (`127.0.0.1`, `::1`, or `localhost`).
        port: TCP port number (`0..65535`).
        generators: Optional pre-bound modality generators (defaults to lazy diffusers).

    Returns:
        Configured `ThreadingHTTPServer` ready for `serve_forever()`.
    """
    # Validate loopback bind host and integer TCP port before constructing server.
    safe_host = _validate_loopback_host(host)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"port must be an integer in [0, 65535], got {port!r}.")
    profile = get_media_worker_profile(profile_id)
    active_gens = (
        generators
        if generators is not None
        else _load_diffusers_generators(profile, use_local_lock=gpu_lock is None)
    )

    class _Handler(BaseHTTPRequestHandler):
        """HTTP handler delegating requests strictly to `dispatch_worker_request`."""

        def _respond(self, method: str) -> None:
            """Read bounded request body, dispatch cleanly, and write response."""
            # Reject invalid or negative Content-Length headers fail-closed.
            raw_len = self.headers.get("Content-Length", "0")
            try:
                content_len = int(raw_len)
            except ValueError:
                status, ctype, data = _json_resp(400, {"error": "Invalid Content-Length header."})
            else:
                if content_len < 0:
                    status, ctype, data = _json_resp(400, {"error": "Negative Content-Length."})
                elif content_len > _MAX_REQUEST_BYTES:
                    status, ctype, data = _json_resp(
                        413, {"error": f"Request body exceeds {_MAX_REQUEST_BYTES} bytes."}
                    )
                else:
                    body = self.rfile.read(content_len) if content_len > 0 else b""
                    status, ctype, data = dispatch_worker_request(
                        method,
                        self.path,
                        body,
                        profile=profile,
                        generators=active_gens,
                        gpu_lock=gpu_lock,
                    )
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            """Handle `GET /health` requests."""
            self._respond("GET")

        def do_POST(self) -> None:
            """Handle `POST /generate/*` requests."""
            self._respond("POST")

        def log_message(self, format: str, *args: Any) -> None:
            """Route stdlib HTTP access logs through lazy `%`-formatted logger.

            Args:
                format: Printf-style log format string supplied by `BaseHTTPRequestHandler`.
                *args: Positional arguments interpolated into `format`.
            """
            _logger.info("media_worker: %s", format % args if args else format)

    return ThreadingHTTPServer((safe_host, port), _Handler)


# CLI entrypoint launching the loopback-only sidecar server on Colab GPU runtimes.
def main() -> None:
    """Parse CLI args and serve the loopback-only Track B media worker sidecar."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Lucidia Lab loopback media worker sidecar")
    parser.add_argument("--profile", default="local_l4_v2")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--gpu-lock-path", default=None)
    args = parser.parse_args()
    # Share cross-process GPU VRAM mutex with main-process Kokoro/Ollama/Remotion workers.
    worker_gpu_lock = GpuResourceLock.from_env(lock_path=args.gpu_lock_path)
    srv = build_worker_server(
        profile_id=args.profile,
        host=args.host,
        port=args.port,
        gpu_lock=worker_gpu_lock,
    )
    _logger.info("Serving %s on http://%s:%d", args.profile, args.host, args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        _logger.info("Shutting down media worker sidecar.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()

# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "WorkerGeneratorFn",
    "build_worker_server",
    "dispatch_worker_request",
]
