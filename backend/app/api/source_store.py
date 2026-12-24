"""The running app's source store, for the /api/sources routers."""

from fastapi import Request

from app.ingest.sources import SourceStore


def _store(request: Request) -> SourceStore:
    store: SourceStore = request.app.state.sources
    return store
