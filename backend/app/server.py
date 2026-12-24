"""The web server: uvicorn, which lets open Live pages go when it stops, and gives up on a
live stream whose reader is gone."""

import socket

import uvicorn
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

from app.search.live_tab import Boards

# What was sent on a live stream and not taken for this long ends the connection. A computer
# that dropped off the network says nothing, and Linux by itself goes on trying for about 15
# minutes, with the person's place taken (ADR-0059). A quiet stream is not touched: with
# nothing on its way there is nothing to wait for. Live streams only, since Linux counts a
# reader that is there but reads nothing the same way: a download may be paused for longer.
GONE_AFTER_S = 60
STREAMS = frozenset({"/api/live/stream", "/api/search/live"})
# Linux only. Elsewhere there is no such option, and the system's own time stands.
OPTION: int | None = getattr(socket, "TCP_USER_TIMEOUT", None)


class Protocol(HttpToolsProtocol):
    def on_headers_complete(self) -> None:
        super().on_headers_complete()
        sock = self.transport.get_extra_info("socket")
        if OPTION is not None and sock is not None:  # each request: a connection is used again
            wait = GONE_AFTER_S * 1000 if self.scope.get("path") in STREAMS else 0  # 0: system's
            sock.setsockopt(socket.IPPROTO_TCP, OPTION, wait)


class Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, boards: Boards) -> None:
        super().__init__(config)
        self._boards = boards

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        await self._boards.stop()
        await super().shutdown(sockets)
