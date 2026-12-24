"""The web server's own part of a live stream: how long it waits for a reader that is gone.
On Linux (CI) the option is read from the socket the server uses; elsewhere there is none.
What Linux does with it was measured with the network cut: 63 s, and about 950 s before."""

import socket
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from app import main, server
from app.auth.tls import ensure_self_signed
from app.core.config import AppConfig
from app.main import create_app
from tests.integration.test_live_flow import until


class NoBoards:
    async def stop(self) -> None: ...


async def _empty(
    scope: dict[str, Any], _: Any, send: Callable[[dict[str, Any]], Awaitable[None]]
) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})  # fmt: skip
    await send({"type": "http.response.body"})


@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("loop", ["uvloop", "asyncio"])
def test_only_a_live_stream_gives_up_on_a_reader_that_takes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, loop: Any, tls: bool
) -> None:
    """A minute for a stream, and the system's own time again for the next request on the
    same connection: a download may be paused for longer."""
    seen: list[tuple[str, int | None]] = []

    class Protocol(server.Protocol):
        def on_headers_complete(self) -> None:
            super().on_headers_complete()
            sock = self.transport.get_extra_info("socket")
            option = server.OPTION
            wait = None if option is None else sock.getsockopt(socket.IPPROTO_TCP, option)
            seen.append((self.scope["path"], wait))

    files = ensure_self_signed(tmp_path, []) if tls else None
    web = server.Server(
        uvicorn.Config(
            _empty, http=Protocol, loop=loop, host="127.0.0.1", port=0, lifespan="off",
            log_level="error", ssl_certfile=str(files.cert) if files else None,
            ssl_keyfile=str(files.key) if files else None,
        ),
        NoBoards(),  # type: ignore[arg-type]  # no Live pages here
    )  # fmt: skip
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    until(lambda: web.started)
    port = web.servers[0].sockets[0].getsockname()[1]
    paths = ["/api/live/stream", "/api/query/export", "/api/search/live"]
    base = f"http{'s' if tls else ''}://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base, verify=False) as client:  # its own certificate
            assert [client.get(p).status_code for p in paths] == [200, 200, 200]
    finally:
        web.should_exit = True
        thread.join(10)
    linux = hasattr(socket, "TCP_USER_TIMEOUT")
    assert seen == list(zip(paths, [60_000, 0, 60_000] if linux else [None] * 3, strict=True))


def test_the_streams_are_the_apps_own(tmp_path: Path) -> None:
    app = create_app(AppConfig.model_validate({"paths": {"data_dir": str(tmp_path)}}))
    assert server.STREAMS <= set(app.openapi()["paths"])


def test_the_server_that_runs_is_this_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`run` starts it with its own way of handling a connection, not uvicorn's."""
    started: list[server.Server] = []

    def not_really(self: server.Server) -> None:
        self.started = True
        started.append(self)

    config = AppConfig.model_validate({"paths": {"data_dir": str(tmp_path)}})
    monkeypatch.setattr(main, "load_config", lambda: config)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    monkeypatch.setattr(server.Server, "run", not_really)
    main.run()
    (web,) = started
    assert web.config.http is server.Protocol
