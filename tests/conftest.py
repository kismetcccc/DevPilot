from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator

import pytest


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port  # socket released; daemon can bind to this port


@pytest.fixture
async def running_daemon(free_port: int) -> AsyncGenerator[subprocess.Popen[bytes], None]:
    env = os.environ.copy()
    env["DEVPILOT_PORT"] = str(free_port)
    env["DEVPILOT_LOG_FILE"] = ""
    env["DEVPILOT_LOG_LEVEL"] = "WARNING"

    proc = subprocess.Popen([sys.executable, "-m", "devpilot.core"], env=env)

    startup_timeout = float(os.environ.get("DEVPILOT_TEST_STARTUP_TIMEOUT", "10"))
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
            writer.close()
            await writer.wait_closed()
            break
        except (ConnectionRefusedError, OSError):
            pass
    else:
        proc.terminate()
        proc.wait()
        pytest.fail(f"Daemon did not start within {startup_timeout:g} seconds")

    yield proc

    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
