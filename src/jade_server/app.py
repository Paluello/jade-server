"""Application factory."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from jade_server import __version__
from jade_server.bridge import Bridge
from jade_server.clients.jellyfin import JellyfinClient
from jade_server.clients.listenbrainz import ListenBrainzClient
from jade_server.clients.lrclib import LrclibClient
from jade_server.clients.musicbrainz import MusicBrainzClient
from jade_server.clients.slskd import SlskdClient
from jade_server.config import Settings
from jade_server.db import make_engine, make_sessionmaker, run_migrations
from jade_server.library import LibraryIndexer
from jade_server.lyrics import LyricsKeeper
from jade_server.routes import auth, catalog, library, lyrics, mixes, pairing, plays, requests, suggestions
from jade_server.sound import SoundKeeper
from jade_server.worker import Services, Worker


def create_app(
    settings: Settings | None = None,
    *,
    jellyfin: JellyfinClient | None = None,
    musicbrainz: MusicBrainzClient | None = None,
    slskd: SlskdClient | None = None,
    listenbrainz: ListenBrainzClient | None = None,
    lrclib: LrclibClient | None = None,
    start_worker: bool = True,
) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(run_migrations, settings.database_path)
        engine = make_engine(settings.database_path)
        services = Services(
            settings=settings,
            sessions=make_sessionmaker(engine),
            jellyfin=jellyfin or JellyfinClient(settings.jellyfin_url, settings.jellyfin_api_key),
            musicbrainz=musicbrainz or MusicBrainzClient(settings.musicbrainz_url, settings.coverart_url),
            slskd=slskd or SlskdClient(settings.slskd_url, settings.slskd_api_key),
            listenbrainz=(
                listenbrainz
                or ListenBrainzClient(settings.listenbrainz_url, labs_url=settings.listenbrainz_labs_url or None)
            )
            if settings.listenbrainz_enabled
            else None,
        )
        worker = Worker(services)
        indexer = LibraryIndexer(services)
        app.state.services = services
        app.state.worker = worker
        app.state.indexer = indexer
        keeper = (
            LyricsKeeper(services, lrclib or LrclibClient(settings.lrclib_url, interval=settings.lyrics_pause_seconds))
            if settings.lyrics_enabled
            else None
        )
        app.state.lyrics = keeper
        sound = SoundKeeper(services) if settings.sound_enabled else None
        app.state.sound = sound
        bridge = Bridge(settings) if settings.bridge_enabled and start_worker else None
        app.state.bridge = bridge
        if bridge:
            # In the background: reaching a relay can take a few seconds, the API is ready at once.
            app.state.bridge_task = asyncio.create_task(bridge.start())
        if start_worker:
            worker.start()
            indexer.start()
            if keeper:
                keeper.start()
            if sound:
                sound.start()
        try:
            yield
        finally:
            for name in ("index_task", "lyrics_task"):
                task = getattr(app.state, name, None)
                if task and not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutting down
                        pass
            if bridge:
                await bridge.stop()
            await worker.stop()
            await indexer.stop()
            if keeper:
                await keeper.stop()
            if sound:
                await sound.stop()
            await engine.dispose()

    app = FastAPI(title="Jade-Server", version=__version__, lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def _errors(_request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "error", "message": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content={"error": detail})

    for module in (auth, catalog, requests, plays, library, suggestions, mixes, lyrics):
        app.include_router(module.router, prefix="/api/v1")
    app.include_router(pairing.router)
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()
    uvicorn.run(create_app(settings), host="0.0.0.0", port=settings.port, proxy_headers=True)
