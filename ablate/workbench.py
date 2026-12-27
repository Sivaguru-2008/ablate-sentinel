"""Loopback-only workbench for the local refund inbox and order sandbox."""

import argparse
import os
from pathlib import Path

import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, RedirectResponse

from ablate.refund_desk import create_app


def build_workbench(path):
    from ablate_tx.proxy_server import _UI_DIST
    from ablate_tx.proxy_server import app as orders

    index = _UI_DIST / "index.html"
    if not index.is_file():
        raise RuntimeError("Build the workbench first with npm --prefix ui run build")
    app = create_app(path, home_path="/refunds")

    async def local_only(request, call_next):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "Local requests only."}, 403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        return response

    async def home(request):
        return RedirectResponse("/workbench")

    async def dashboard(request):
        return FileResponse(index, headers={"Cache-Control": "no-store"})

    app.add_middleware(BaseHTTPMiddleware, dispatch=local_only)
    app.add_route("/", home)
    app.add_route("/workbench", dashboard)
    app.mount("/", orders)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18856)
    parser.add_argument("--db", default="workbench-refunds.db")
    parser.add_argument("--orders", default=".workbench-orders")
    args = parser.parse_args()
    # Configure the demo before importing the order engine. Preserve the standalone DBs.
    folder = Path(args.orders).resolve()
    folder.mkdir(exist_ok=True, parents=True)
    os.environ.update(
        ABLATE_DATA_DIR=str(folder),
        ABLATE_AGENT_MODE="scripted",
        USE_GEMINI_CACHE="1",
        ABLATE_AGENT_TRANSPORT="http",
        ABLATE_MCP_URL=f"http://127.0.0.1:{args.port}/mcp",
    )
    uvicorn.run(build_workbench(args.db), host="127.0.0.1", port=args.port, access_log=False)
