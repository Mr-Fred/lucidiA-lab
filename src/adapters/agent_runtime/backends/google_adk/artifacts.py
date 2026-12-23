"""Quarantined ADK `ArtifactStorePort` adapter (`backends.google_adk.artifacts`).

Wraps Google ADK `BaseArtifactService` implementations (`InMemoryArtifactService`,
`FileArtifactService`, and lazy `GcsArtifactService`) behind the pure
`ArtifactStorePort` contract with strict path-traversal, MIME-type, byte-cap,
and SHA-256 integrity enforcement.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from pathlib import Path

from google.adk.artifacts import BaseArtifactService, FileArtifactService, InMemoryArtifactService
from google.genai import types

from src.ports.studio_port import ArtifactRef
from src.studio.exceptions import StudioError

logger = logging.getLogger(__name__)
# Hard cap per stored artifact blob (250 MiB) matching high-bitrate 1080p60 shorts/dives.
_MAX_ARTIFACT_BYTES = 250 * 1024 * 1024
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_MIME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9.+-]{0,63}$")
_GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
_MAX_PATH_SEGMENTS = 4


# Validate session identifier against separators, traversal, and control chars.
def validate_artifact_session_id(session_id: str) -> str:
    """Validate and return a safe artifact `session_id`.

    Args:
        session_id: Raw Studio workflow session identifier.

    Returns:
        Validated `session_id` string.

    Raises:
        StudioError: If `session_id` is blank, contains traversal/separators, or fails regex.
    """
    if (
        not session_id
        or not session_id.strip()
        or ".." in session_id
        or "/" in session_id
        or "\\" in session_id
        or "\x00" in session_id
        or _SESSION_ID_RE.fullmatch(session_id) is None
    ):
        raise StudioError(f"Unsafe or invalid artifact session_id: {session_id!r}")
    return session_id


# Validate logical POSIX artifact key (e.g., `fr-FR/scene.py`) against traversal.
def validate_artifact_filename(filename: str) -> str:
    """Validate and return a traversal-safe logical artifact key.

    Args:
        filename: Relative POSIX-style artifact key (`<= 4` safe segments).

    Returns:
        Validated `filename` string.

    Raises:
        StudioError: If `filename` is blank, absolute, traverses upward, or has bad segments.
    """
    if (
        not filename
        or not filename.strip()
        or filename.startswith("/")
        or filename.endswith("/")
        or "\\" in filename
        or "\x00" in filename
    ):
        raise StudioError(f"Unsafe or invalid artifact filename: {filename!r}")
    parts = filename.split("/")
    # Cap path depth and verify every segment independently.
    if len(parts) > _MAX_PATH_SEGMENTS:
        raise StudioError(f"Artifact filename exceeds {_MAX_PATH_SEGMENTS} segments: {filename!r}")
    for seg in parts:
        if not seg or seg in {".", ".."} or _SEGMENT_RE.fullmatch(seg) is None:
            raise StudioError(f"Unsafe segment {seg!r} in artifact filename: {filename!r}")
    return filename


# Validate MIME type token format without parameters or control characters.
def _validate_mime_type(mime_type: str) -> str:
    """Validate `mime_type` against strict `type/subtype` syntax."""
    cleaned = mime_type.strip().lower()
    if _MIME_RE.fullmatch(cleaned) is None:
        raise StudioError(f"Invalid artifact MIME type: {mime_type!r}")
    return cleaned


# Validate optional non-bool non-negative version selector.
def _validate_version(version: int | None) -> int | None:
    """Reject boolean or negative artifact version integers."""
    if version is None:
        return None
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise StudioError(f"Artifact version must be a non-negative integer, got {version!r}.")
    return version


# Convert optional flat string metadata mapping into dict + deterministic sorted tuple.
def _normalize_metadata(
    metadata: Mapping[str, str] | None,
) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    """Validate and copy flat string metadata into dict and sorted tuple forms."""
    if not metadata:
        return {}, ()
    # Store flat string metadata as sorted tuples for deterministic equality/hashing.
    cleaned = {str(k).strip(): str(v) for k, v in metadata.items() if str(k).strip()}
    return cleaned, tuple(sorted(cleaned.items()))


# Hexagonal adapter backing `ArtifactStorePort` with any ADK `BaseArtifactService`.
class AdkArtifactStoreAdapter:
    """Quarantined `ArtifactStorePort` adapter wrapping ADK `BaseArtifactService`."""

    def __init__(
        self,
        service: BaseArtifactService,
        *,
        app_name: str = "lucidia_studio",
        user_id: str = "studio",
    ) -> None:
        """Bind an ADK artifact service and tenant identifiers.

        Args:
            service: Concrete ADK `BaseArtifactService` instance.
            app_name: ADK application namespace owning stored artifacts.
            user_id: ADK user namespace owning stored artifacts.
        """
        self._service = service
        self._app_name = app_name
        self._user_id = user_id

    @property
    def adk_service(self) -> BaseArtifactService:
        """Expose underlying ADK `BaseArtifactService` for `Runner` wiring."""
        return self._service

    async def save_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        data: bytes,
        mime_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> ArtifactRef:
        """Persist `data` as the next immutable version and return its `ArtifactRef`.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Traversal-safe POSIX artifact key.
            data: Raw payload bytes (`<= 250 MiB`).
            mime_type: Validated `type/subtype` MIME string.
            metadata: Optional flat string metadata tags.

        Returns:
            Immutable `ArtifactRef` recording version, byte length, and SHA-256 hex.

        Raises:
            StudioError: If validation fails, payload exceeds cap, or ADK persistence fails.
        """
        sid = validate_artifact_session_id(session_id)
        fname = validate_artifact_filename(filename)
        mime = _validate_mime_type(mime_type)
        # Enforce payload ceiling before buffering inside ADK Part or remote object stores.
        if len(data) > _MAX_ARTIFACT_BYTES:
            raise StudioError(
                f"Artifact {fname!r} ({len(data)} bytes) exceeds {_MAX_ARTIFACT_BYTES}-byte limit."
            )
        # Persist validated bytes with SHA-256 digest and optional flat metadata tags.
        meta_dict, meta_tuple = _normalize_metadata(metadata)
        digest = hashlib.sha256(data).hexdigest()
        part = types.Part.from_bytes(data=data, mime_type=mime)
        try:
            ver = await self._service.save_artifact(
                app_name=self._app_name,
                user_id=self._user_id,
                session_id=sid,
                filename=fname,
                artifact=part,
                custom_metadata=meta_dict or None,
            )
        except Exception as err:
            logger.warning("ADK save_artifact failed for %s/%s: %s", sid, fname, err)
            raise StudioError(f"Failed saving artifact {fname!r}: {err}") from err
        return ArtifactRef(
            session_id=sid,
            filename=fname,
            version=int(ver),
            mime_type=mime,
            size_bytes=len(data),
            sha256=digest,
            metadata=meta_tuple,
        )

    async def load_bytes(
        self,
        *,
        session_id: str,
        filename: str,
        version: int | None = None,
    ) -> tuple[bytes, str] | None:
        """Load stored bytes and MIME type for a specific or latest artifact version.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Traversal-safe POSIX artifact key.
            version: Optional 0-based version integer; `None` fetches latest.

        Returns:
            `(data, mime_type)` tuple when found, else `None`.

        Raises:
            StudioError: If validation fails or the stored ADK `Part` is unreadable.
        """
        sid = validate_artifact_session_id(session_id)
        fname = validate_artifact_filename(filename)
        ver = _validate_version(version)
        # Chain ADK storage errors into StudioError so callers never see raw SDK failures.
        try:
            part = await self._service.load_artifact(
                app_name=self._app_name,
                user_id=self._user_id,
                session_id=sid,
                filename=fname,
                version=ver,
            )
        except Exception as err:
            logger.warning("ADK load_artifact failed for %s/%s: %s", sid, fname, err)
            raise StudioError(f"Failed loading artifact {fname!r}: {err}") from err
        if part is None:
            return None
        # Prefer binary inline_data; gracefully handle UTF-8 text parts if saved externally.
        if part.inline_data is not None and part.inline_data.data is not None:
            mime = part.inline_data.mime_type or "application/octet-stream"
            return bytes(part.inline_data.data), mime
        if part.text is not None:
            return part.text.encode("utf-8"), "text/plain"
        raise StudioError(f"Stored ADK artifact {fname!r} contains neither inline_data nor text.")

    async def list_artifacts(self, *, session_id: str) -> tuple[str, ...]:
        """List sorted logical artifact keys persisted under `session_id`.

        Args:
            session_id: Owning Studio workflow session identifier.

        Returns:
            Sorted tuple of logical artifact filenames.

        Raises:
            StudioError: If `session_id` is invalid or ADK listing fails.
        """
        sid = validate_artifact_session_id(session_id)
        try:
            keys = await self._service.list_artifact_keys(
                app_name=self._app_name, user_id=self._user_id, session_id=sid
            )
        except Exception as err:
            logger.warning("ADK list_artifact_keys failed for %s: %s", sid, err)
            raise StudioError(f"Failed listing artifacts for {sid!r}: {err}") from err
        return tuple(sorted(keys))

    async def list_versions(self, *, session_id: str, filename: str) -> tuple[int, ...]:
        """List sorted 0-based version integers saved for `(session_id, filename)`.

        Args:
            session_id: Owning Studio workflow session identifier.
            filename: Traversal-safe POSIX artifact key.

        Returns:
            Sorted tuple of available version integers.

        Raises:
            StudioError: If identifiers are invalid or ADK version lookup fails.
        """
        sid = validate_artifact_session_id(session_id)
        fname = validate_artifact_filename(filename)
        # Return sorted version indices for deterministic retry-history inspection.
        try:
            vers = await self._service.list_versions(
                app_name=self._app_name,
                user_id=self._user_id,
                session_id=sid,
                filename=fname,
            )
        except Exception as err:
            logger.warning("ADK list_versions failed for %s/%s: %s", sid, fname, err)
            raise StudioError(f"Failed listing versions for {fname!r}: {err}") from err
        return tuple(sorted(int(v) for v in vers))


# Factory selecting in-memory, GCS bucket, or local-disk ADK artifact storage.
def open_adk_artifact_store(
    location: str | Path,
    *,
    app_name: str = "lucidia_studio",
    user_id: str = "studio",
) -> AdkArtifactStoreAdapter:
    """Instantiate an `AdkArtifactStoreAdapter` from `memory://`, `gs://`, or local path.

    Args:
        location: Storage URI (`"memory://"`, `"gs://<bucket>"`) or local directory path.
        app_name: ADK application namespace.
        user_id: ADK user namespace.

    Returns:
        Configured `AdkArtifactStoreAdapter`.

    Raises:
        StudioError: If `location` is blank, targets `/content/drive`, has an invalid
            `gs://` bucket name, or lacks optional `google-cloud-storage` dependency.
    """
    raw = str(location).strip()
    if not raw:
        raise StudioError("Artifact store location must not be blank.")
    # Explicit ephemeral in-memory backend for tests and stateless sandboxes.
    if raw.lower() == "memory://":
        return AdkArtifactStoreAdapter(
            InMemoryArtifactService(), app_name=app_name, user_id=user_id
        )
    # Lazy GCS backend requiring only bucket name (no subpaths, queries, or fragments).
    if raw.lower().startswith("gs://"):
        bucket = raw[5:]
        if _GCS_BUCKET_RE.fullmatch(bucket) is None:
            raise StudioError(f"Invalid GCS bucket URI for artifact store: {raw!r}")
        # Validate URI structure and wrap optional GCS client setup failures cleanly.
        try:
            from google.adk.artifacts import GcsArtifactService

            svc: BaseArtifactService = GcsArtifactService(bucket_name=bucket)
        except (ImportError, OSError, RuntimeError, ValueError) as err:
            raise StudioError(
                f"Failed to initialize GcsArtifactService for {raw!r}; "
                f"ensure `google-cloud-storage` is installed and configured: {err}"
            ) from err
        return AdkArtifactStoreAdapter(svc, app_name=app_name, user_id=user_id)
    # Reject Google Drive FUSE mounts to match local-disk durability policy.
    raw_path = Path(raw)
    resolved = raw_path.resolve()
    if raw_path.as_posix().startswith("/content/drive") or resolved.as_posix().startswith(
        "/content/drive"
    ):
        raise StudioError("Local ADK artifact store must live on local disk, never /content/drive.")
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        file_svc = FileArtifactService(root_dir=resolved)
    except OSError as err:
        raise StudioError(f"Failed initializing FileArtifactService at {resolved}: {err}") from err
    return AdkArtifactStoreAdapter(file_svc, app_name=app_name, user_id=user_id)


# Explicit alphabetically sorted exports required by Ruff RUF022.
__all__ = [
    "AdkArtifactStoreAdapter",
    "open_adk_artifact_store",
    "validate_artifact_filename",
    "validate_artifact_session_id",
]
