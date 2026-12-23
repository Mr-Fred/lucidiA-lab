"""Hermetic tests for `AdkArtifactStoreAdapter` and `FakeArtifactStorePort`."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import types
from pathlib import Path

import pytest
from google.adk.artifacts import FileArtifactService, InMemoryArtifactService

from src.adapters.agent_runtime.backends.google_adk.artifacts import (
    AdkArtifactStoreAdapter,
    open_adk_artifact_store,
    validate_artifact_filename,
    validate_artifact_session_id,
)
from src.adapters.fakes.fake_studio_ports import FakeArtifactStorePort
from src.ports.studio_port import ArtifactRef, ArtifactStorePort
from src.studio.exceptions import StudioError


# Verify structural protocol conformance for both real ADK adapter and fake double.
def test_artifact_store_protocol_conformance(tmp_path: Path) -> None:
    """Confirm `AdkArtifactStoreAdapter` and `FakeArtifactStorePort` satisfy `ArtifactStorePort`."""
    mem_store = AdkArtifactStoreAdapter(InMemoryArtifactService())
    file_store = AdkArtifactStoreAdapter(FileArtifactService(root_dir=tmp_path))
    fake_store = FakeArtifactStorePort()
    # Check @runtime_checkable protocol match across all three implementations.
    assert isinstance(mem_store, ArtifactStorePort)
    assert isinstance(file_store, ArtifactStorePort)
    assert isinstance(fake_store, ArtifactStorePort)


# Verify multi-version save/load/list parity across InMemory, File, and Fake backends.
@pytest.mark.parametrize("backend", ["memory", "file", "fake"])
def test_artifact_store_multiversion_round_trip(tmp_path: Path, backend: str) -> None:
    """Save `v0`/`v1`/`v2`, verify SHA-256 integrity, version listing, and missing keys."""

    async def _run() -> None:
        # Select backend under test with isolated tmp_path storage for FileArtifactService.
        store: ArtifactStorePort
        if backend == "memory":
            store = AdkArtifactStoreAdapter(InMemoryArtifactService())
        elif backend == "file":
            store = AdkArtifactStoreAdapter(FileArtifactService(root_dir=tmp_path / "art"))
        else:
            store = FakeArtifactStorePort()

        drafts = [b"class S0: pass\n", b"class S1: pass\n", b"class S2: pass\n"]
        refs: list[ArtifactRef] = []
        # Save three sequential revisions of the same logical key under one session.
        for idx, blob in enumerate(drafts):
            ref = await store.save_bytes(
                session_id="sess_01",
                filename="fr-FR/scene.py",
                data=blob,
                mime_type="text/x-python",
                metadata={"attempt": str(idx + 1), "stage": "scene_coder"},
            )
            assert ref.version == idx
            assert ref.size_bytes == len(blob)
            assert ref.sha256 == hashlib.sha256(blob).hexdigest()
            assert ref.metadata == (("attempt", str(idx + 1)), ("stage", "scene_coder"))
            refs.append(ref)

        # Save a second key so list_artifacts sorting is exercised deterministically.
        await store.save_bytes(
            session_id="sess_01",
            filename="blueprint.json",
            data=b'{"ok": true}',
            mime_type="application/json",
        )
        assert await store.list_artifacts(session_id="sess_01") == (
            "blueprint.json",
            "fr-FR/scene.py",
        )
        assert await store.list_versions(session_id="sess_01", filename="fr-FR/scene.py") == (
            0,
            1,
            2,
        )
        # Verify version=0 retrieves draft 0 and version=None retrieves latest draft 2.
        assert await store.load_bytes(
            session_id="sess_01", filename="fr-FR/scene.py", version=0
        ) == (drafts[0], "text/x-python")
        assert await store.load_bytes(session_id="sess_01", filename="fr-FR/scene.py") == (
            drafts[2],
            "text/x-python",
        )
        assert await store.load_bytes(session_id="sess_01", filename="missing/key.txt") is None
        assert (
            await store.load_bytes(session_id="sess_01", filename="fr-FR/scene.py", version=99)
            is None
        )
        assert len(refs) == 3

        # Re-open FileArtifactService on disk to confirm durability across instances.
        if backend == "file":
            reopened = AdkArtifactStoreAdapter(FileArtifactService(root_dir=tmp_path / "art"))
            assert await reopened.list_versions(
                session_id="sess_01", filename="fr-FR/scene.py"
            ) == (0, 1, 2)
            assert await reopened.load_bytes(
                session_id="sess_01", filename="fr-FR/scene.py", version=1
            ) == (drafts[1], "text/x-python")

    asyncio.run(_run())


# Verify traversal, separator, MIME, bool-version, and URI guards fail closed.
def test_artifact_store_security_and_factory_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject unsafe session IDs, filenames, MIME types, `/content/drive`, and bad `gs://`."""
    # Reject traversal, separators, NUL bytes, and empty session IDs.
    for bad_sid in ("", "  ", "../evil", "a/b", "a\\b", "a\x00b", "a..b"):
        with pytest.raises(StudioError):
            validate_artifact_session_id(bad_sid)

    # Reject absolute paths, trailing slashes, dot segments, backslashes, and deep nesting.
    for bad_fn in (
        "",
        "  ",
        "/etc/passwd",
        "dir/",
        "../secret.py",
        "a/../b.py",
        "a/./b.py",
        "a\\b.py",
        "a\x00b.py",
        "a/b/c/d/e.py",
    ):
        with pytest.raises(StudioError):
            validate_artifact_filename(bad_fn)

    # Confirm valid nested key and session pass cleanly.
    assert validate_artifact_session_id("studio_brief-1_abcd1234") == "studio_brief-1_abcd1234"
    assert validate_artifact_filename("fr-FR/scene.py") == "fr-FR/scene.py"

    # Reject invalid MIME types and bool/negative versions at runtime.
    store = open_adk_artifact_store("memory://")
    assert isinstance(store.adk_service, InMemoryArtifactService)
    with pytest.raises(StudioError):
        asyncio.run(
            store.save_bytes(
                session_id="s1", filename="a.txt", data=b"x", mime_type="text/plain; charset=utf-8"
            )
        )
    with pytest.raises(StudioError):
        asyncio.run(store.load_bytes(session_id="s1", filename="a.txt", version=True))
    with pytest.raises(StudioError):
        asyncio.run(store.load_bytes(session_id="s1", filename="a.txt", version=-1))

    # Reject blank location, /content/drive local disk paths, and malformed gs:// URIs.
    for bad_loc in (
        "",
        "   ",
        "/content/drive/MyDrive/artifacts",
        "gs://",
        "gs://UPPERCASE-BUCKET",
        "gs://valid-bucket/subpath",
    ):
        with pytest.raises(StudioError):
            open_adk_artifact_store(bad_loc)

    # Verify local directory creation yields a FileArtifactService wrapper.
    local = open_adk_artifact_store(tmp_path / "local_artifacts")
    assert isinstance(local.adk_service, FileArtifactService)

    # Verify gs://<bucket> lazily constructs GcsArtifactService with exact bucket_name.
    class _FakeGcs:
        """Minimal stub capturing GcsArtifactService bucket_name initialization."""

        def __init__(self, bucket_name: str) -> None:
            self.bucket_name = bucket_name

    fake_mod = types.ModuleType("google.adk.artifacts")
    fake_mod.GcsArtifactService = _FakeGcs  # type: ignore[attr-defined]
    fake_mod.BaseArtifactService = object  # type: ignore[attr-defined]
    fake_mod.FileArtifactService = FileArtifactService  # type: ignore[attr-defined]
    fake_mod.InMemoryArtifactService = InMemoryArtifactService  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google.adk.artifacts", fake_mod)
    gcs_store = open_adk_artifact_store("gs://lucidia-artifacts-prod")
    assert isinstance(gcs_store.adk_service, _FakeGcs)
    assert gcs_store.adk_service.bucket_name == "lucidia-artifacts-prod"

    # Also confirm ArtifactRef enforces non-bool ints and 64-char hex digest.
    with pytest.raises(ValueError, match=r"SHA-256|sha256"):
        ArtifactRef("s1", "a.py", 0, "text/x-python", 1, "not-a-sha")
    with pytest.raises(ValueError, match="version"):
        ArtifactRef("s1", "a.py", True, "text/x-python", 1, "a" * 64)
