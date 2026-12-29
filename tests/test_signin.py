"""Sign in with the real `login` command, then use the server through the proxy, as an app would."""

import json
import os
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
LOCAL = "127.0.0.1,localhost"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def secure_server(log, *args):
    port = free_port()
    with open(log, "w") as out:
        command = [sys.executable, str(ROOT / "tests" / "fake_oauth_server.py"), str(port), *map(str, args)]
        process = subprocess.Popen(command, stdout=out, stderr=out)
        try:
            for _ in range(100):
                with socket.socket() as sock:
                    if sock.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.1)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            process.kill()
            process.wait()


@pytest.fixture
def env(tmp_path):
    """Saved sign-ins go in tmp_path, and the "browser" is a script that follows the address."""
    browser = tmp_path / "browser.py"
    browser.write_text("import sys, urllib.request\nurllib.request.urlopen(sys.argv[1], timeout=20).read()\n")
    return {
        **os.environ,
        "LEAN_MCP_HOME": str(tmp_path / "saved"),
        "BROWSER": f"{sys.executable} {browser} %s",
        "NO_PROXY": LOCAL,
        "no_proxy": LOCAL,
    }


def write_config(tmp_path, url, **extra):
    path = tmp_path / "servers.json"
    fake = {"command": sys.executable, "args": [str(ROOT / "tests" / "fake_server.py")]}
    path.write_text(json.dumps({"mcpServers": {"office": {"url": url, **extra}, "fake": fake}}))
    return path


def login(config, env):
    command = [sys.executable, str(ROOT / "lean_mcp_proxy.py"), "login", str(config), "office"]
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)


async def through_proxy(config, env):
    """What an app sees: the proxy's instructions, and the answer of the signed-in server if there is one."""
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "lean_mcp_proxy.py"), str(config)], env=env)
    async with Client(params, read_timeout_seconds=30) as client:
        result = await client.call_tool("call_tool", {"name": "office.whoami"})
        return client.instructions, result


@pytest.mark.anyio
async def test_sign_in_once_then_renew_after_restart(tmp_path, env):
    log = tmp_path / "server.log"
    with secure_server(log, 4) as url:  # tokens last 4 seconds
        config = write_config(tmp_path, url)

        instructions, result = await through_proxy(config, env)
        assert "Not signed in: office." in instructions and "login" in instructions
        assert result.is_error

        done = login(config, env)
        assert done.returncode == 0, done.stderr
        assert "Signed in. office has 1 tools." in done.stdout
        (saved,) = (tmp_path / "saved").glob("*.json")
        if os.name == "posix":
            assert stat.S_IMODE(saved.stat().st_mode) == 0o600

        instructions, result = await through_proxy(config, env)
        assert "Not signed in" not in instructions
        assert result.content[0].text == "signed in"

        first = json.loads(saved.read_text())["tokens"]["access_token"]
        time.sleep(5)  # run out, then restart: renewing must work without a browser
        env = {**env, "BROWSER": "false"}
        instructions, result = await through_proxy(config, env)
        assert result.content[0].text == "signed in", instructions
        assert json.loads(saved.read_text())["tokens"]["access_token"] != first
        assert "renewed" in log.read_text()


@pytest.mark.anyio
async def test_client_id_given_by_hand(tmp_path, env):
    """Office sign-in services often refuse self-registration."""
    port = free_port()
    with secure_server(tmp_path / "server.log", 3600, port) as url:
        config = write_config(tmp_path, url)
        assert login(config, env).returncode != 0  # no client id: cannot register

        config = write_config(tmp_path, url, oauth={"client_id": "preset-client", "port": port, "scope": "mcp"})
        done = login(config, env)
        assert done.returncode == 0, done.stderr
        _, result = await through_proxy(config, env)
        assert result.content[0].text == "signed in"


def test_login_says_why_it_cannot(tmp_path, env):
    config = write_config(tmp_path, "http://127.0.0.1:9/mcp", headers={"Authorization": "Bearer x"})
    done = login(config, env)
    assert done.returncode != 0 and "needs no sign-in" in done.stderr
