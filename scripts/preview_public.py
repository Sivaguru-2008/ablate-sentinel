"""Local preview of the public files only. No payment runtime is mounted."""

import argparse
import mimetypes
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from scripts.build_public import compile_site


def create_app(root: Path):
    mimetypes.add_type("image/webp", ".webp")
    mimetypes.add_type("video/mp4", ".mp4")
    files = compile_site()
    rules = {}
    for line in files.pop("_headers").decode().splitlines():
        if not line:
            continue
        if line.startswith("/"):
            current = rules[line] = {}
        else:
            key, value = line.strip().split(": ", 1)
            current[key] = value
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    async def missing(request, exc):
        return FileResponse(root / "404.html", status_code=404)

    app = Starlette(
        routes=[Mount("/", app=StaticFiles(directory=root, html=True))],
        exception_handlers={404: missing},
    )

    async def with_headers(scope, receive, send):
        async def respond(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(rules["/*"])
                if message["status"] in (200, 206, 304):
                    key = "/assets/*" if scope["path"].startswith("/assets/") else "/"
                    headers.update(rules[key])
            await send(message)

        await app(scope, receive, respond)

    return with_headers


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18852)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        uvicorn.run(create_app(Path(tmp)), host="127.0.0.1", port=args.port, access_log=False)
