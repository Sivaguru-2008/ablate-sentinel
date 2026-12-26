"""Public site contract. No payment service or operator database is involved."""

import hashlib
import re
from zipfile import ZipFile

import httpx
import pytest

from scripts import build_public
from scripts.preview_public import create_app


def test_archive_is_scoped_and_versioned(tmp_path):
    (tmp_path / ".env").write_text("excluded")
    with ZipFile(build_public.build(tmp_path)) as archive:
        files = set(archive.namelist())
        page = archive.read("index.html").decode()
        assert not archive.testzip()
        assert "{{" not in page and "}}" not in page
        assert "/api/" not in page and "/operator" not in page
        assert len(re.findall(r'<template id="case-[A-F]">', page)) == 6
        root = {"index.html", "404.html", "_headers"}
        assert root <= files and len(files - root) == 7
        css = ""
        initial = len(page.encode())
        for path in files - root:
            assert path.startswith("assets/")
            data = archive.read(path)
            assert hashlib.sha256(data).hexdigest()[:16] in path
            if not path.endswith((".mp4", ".vtt")):
                initial += len(data)
            if path.endswith(".css"):
                css = data.decode()
        assert initial < 600_000
        for path in files - root:
            assert "/" + path in page + css


def test_inconsistent_recording_blocks_publication(monkeypatch):
    data = build_public.recorded_evidence(build_public.EVIDENCE)
    data["cases"]["C"]["retry"] = 1502
    monkeypatch.setattr(build_public, "recorded_evidence", lambda root: data)
    with pytest.raises(ValueError, match="Unexpected approval"):
        build_public.compile_site()


@pytest.mark.asyncio
async def test_static_boundary_and_media(tmp_path):
    transport = httpx.ASGITransport(app=create_app(tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        page = await client.get("/")
        assert page.status_code == 200
        assert "must-revalidate" in page.headers["cache-control"]
        assert "default-src 'none'" in page.headers["content-security-policy"]
        for path in ("/operator", "/api/state", "/api/evidence", "/.env", "/_headers"):
            assert (await client.get(path)).status_code == 404
        assert (await client.post("/api/demo/run")).status_code in (404, 405)
        for path in set(re.findall(r'"/(assets/[^"]+)"', page.text)):
            response = await client.get("/" + path, headers={"Range": "bytes=0-31"})
            assert response.status_code == 206 and len(response.content) == 32
            assert "immutable" in response.headers["cache-control"]
            if path.endswith(".vtt"):
                assert response.content.startswith(b"WEBVTT")
