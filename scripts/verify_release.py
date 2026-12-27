"""Run all tests with an isolated local legacy backend and no service credentials."""

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    url = "http://127.0.0.1:" + port
    env = dict(
        os.environ,
        HOST="127.0.0.1",
        PORT=port,
        ABLATE_DATA_DIR=directory,
        USE_GEMINI_CACHE="1",
        ABLATE_API_URL=url,
        ABLATE_MCP_URL=url + "/mcp",
        ABLATE_ALLOW_FALLBACK="0",
    )
    for name in (
        "STRIPE_TEST_KEY",
        "STRIPE_SECRET_KEY",
        "POSTGRES_URL",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ABLATE_RECEIPT_SECRET",
    ):
        env.pop(name, None)
    proc = subprocess.Popen(
        [sys.executable, "run_all.py"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(60):
            if proc.poll() is not None:
                sys.exit("Backend exited")
            try:
                with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(0.3)
        else:
            sys.exit("Backend did not start")
        sys.exit(
            subprocess.call([sys.executable, "-m", "pytest", "-q", "-rs", "--tb=short"], env=env)
        )
    finally:
        proc.terminate()
        proc.wait()
