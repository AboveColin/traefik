"""The client against a real Traefik, with a password on its API.

These run when the environment has TRAEFIK_BINARY, the path of the program.
Continuous integration takes it from the official image.
"""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio

from traefik import TraefikAuthenticationError, TraefikClient, TraefikConnectionError

BINARY = os.environ.get("TRAEFIK_BINARY")
pytestmark = pytest.mark.skipif(not BINARY, reason="TRAEFIK_BINARY is not set")

# Made with: htpasswd -nbB jos 'pass:word' and htpasswd -nbB zoe 'wachtw\u00f6\u00f6rd \u20ac'
USERS = {
    "jos": ("pass:word", "$2y$05$ycMcF5HYg.HYHF2xEFe8WO.Pw8aKS32THo0WI2ubUzRlDubu29pYq"),
    "zoe": ("wachtw\u00f6\u00f6rd \u20ac", "$2y$05$9TiUM9LGZBf7lv84CZMmOO024CzinWDtz1PiWbHUEOeiW3f5jc3ty"),
}

DYNAMIC = """
http:
  routers:
    api:
      rule: PathPrefix(`/api`)
      service: api@internal
      middlewares: [login]
    shop:
      rule: Host(`shop.example`) && PathPrefix(`/cart`)
      service: shop
    broken:
      rule: Host(`broken.example`)
      service: there-is-no-such-service
  middlewares:
    login:
      basicAuth:
        users: [{users}]
  services:
    shop:
      loadBalancer:
        servers:
          - url: http://127.0.0.1:9
"""


@dataclass
class Running:
    """The addresses of a Traefik that runs."""

    url: str
    metrics_url: str


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _is_ready(url: str) -> bool:
    try:
        async with aiohttp.ClientSession() as session, session.get(f"{url}/api/version") as response:
            return response.status == 401  # before the routes are there it is 404
    except aiohttp.ClientError:
        return False


@pytest_asyncio.fixture
async def real(tmp_path: Path) -> AsyncIterator[Running]:
    users = ", ".join(f'"{name}:{digest}"' for name, (_, digest) in USERS.items())
    routes = tmp_path / "routes.yml"
    routes.write_text(DYNAMIC.format(users=users), encoding="utf-8")
    web, metrics = _free_port(), _free_port()
    process = await asyncio.create_subprocess_exec(
        str(BINARY),
        "--api=true",
        f"--entryPoints.web.address=127.0.0.1:{web}",
        f"--entryPoints.metrics.address=127.0.0.1:{metrics}",
        "--metrics.prometheus=true",
        "--metrics.prometheus.entryPoint=metrics",
        "--metrics.prometheus.addRoutersLabels=true",
        f"--providers.file.filename={routes}",
        "--global.checkNewVersion=false",
        "--global.sendAnonymousUsage=false",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    running = Running(f"http://127.0.0.1:{web}", f"http://127.0.0.1:{metrics}")
    try:
        async with asyncio.timeout(20):
            while not await _is_ready(running.url):
                assert process.returncode is None, "Traefik stopped"
                await asyncio.sleep(0.1)
        yield running
    finally:
        if process.returncode is None:
            process.terminate()
        await process.wait()


@pytest.mark.parametrize("username", USERS)
async def test_the_password_opens_the_api(real: Running, username: str) -> None:
    async with TraefikClient(real.url, username=username, password=USERS[username][0]) as client:
        assert (await client.get_version()).version


@pytest.mark.parametrize("login", [{}, {"username": "jos", "password": "wrong"}, {"username": "jos"}])
async def test_a_wrong_login_is_refused(real: Running, login: dict[str, str]) -> None:
    async with TraefikClient(real.url, **login) as client:
        with pytest.raises(TraefikAuthenticationError):
            await client.get_version()


async def test_everything_that_the_client_reads(real: Running) -> None:
    async with TraefikClient(real.url, username="jos", password="pass:word", metrics_url=real.metrics_url) as client:
        overview = await client.get_overview()
        routers = {router.name: router for router in await client.list_routers()}
        # Traefik adds the last one for its metrics.
        assert routers.keys() == {"api@file", "shop@file", "broken@file", "prometheus@internal"}
        assert (overview.http_routers.total, overview.http_routers.errors) == (4, 1)
        assert routers["shop@file"].hostnames == ("shop.example",)
        assert routers["shop@file"].status == "enabled"
        assert routers["broken@file"].status == "disabled"

        assert "shop@file" in {service.name for service in await client.list_services()}
        assert {entrypoint.name for entrypoint in await client.list_entrypoints()} == {"web", "metrics"}
        assert (await client.get_metrics()) is not None


async def test_a_server_that_stopped(real: Running) -> None:
    async with TraefikClient(f"http://127.0.0.1:{_free_port()}") as client:
        with pytest.raises(TraefikConnectionError):
            await client.get_version()
