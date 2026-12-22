"""Application factory."""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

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
from jade_server.routes import setup as setup_routes
from jade_server.setup import SetupState
from jade_server.sound import SoundKeeper
from jade_server.worker import Services, Worker

log = logging.getLogger("jade_server")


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
    settings = settings or Settings.load()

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

    for module in (auth, catalog, requests, plays, library, suggestions, mixes, lyrics):
        app.include_router(module.router, prefix="/api/v1")
    app.include_router(pairing.router)
    _add_pages(app, SetupState(settings, restart=lambda: None, first_time=False), home="/pair")
    return app


def create_setup_app(settings: Settings) -> FastAPI:
    """A server not configured yet: only the setup page, no database and nothing running behind it."""
    app = FastAPI(title="Jade-Server", version=__version__)

    @app.get("/api/v1/health")
    async def health() -> dict:
        return {"name": "Jade-Server", "version": __version__, "setup": True, "sources": []}

    state = SetupState(settings, restart=lambda: None)
    state.recall()
    _add_pages(app, state, home="/setup")
    return app


def _add_pages(app: FastAPI, state: SetupState, home: str) -> None:
    app.state.setup = state
    app.include_router(setup_routes.router)
    app.mount("/web", StaticFiles(directory=setup_routes.WEB), name="web")

    @app.get("/", include_in_schema=False)
    async def _home() -> RedirectResponse:
        return RedirectResponse(home)

    @app.exception_handler(HTTPException)
    async def _errors(_request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "error", "message": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content={"error": detail})


def serve_once() -> bool:
    """Runs the server, or the setup page when there is no configuration yet. True: start again, with the
    settings the page just saved."""
    import uvicorn

    settings = Settings.load()
    if settings.needs_setup:
        app = create_setup_app(settings)
        log.info("Not configured yet: open http://<this machine>:%s in a browser", settings.port)
    else:
        app = create_app(settings)
    config = uvicorn.Config(app, host="0.0.0.0", port=settings.port, proxy_headers=True, timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    again = False

    def restart() -> None:
        nonlocal again
        again = True
        server.should_exit = True

    app.state.setup.restart = restart
    server.run()
    if not server.started:
        raise SystemExit(3)
    return again


def main() -> None:
    if sys.argv[1:] == ["setup"]:
        # For when the page can't be opened any more, e.g. Jellyfin moved: restart the container after this.
        path = Settings().config_path
        if path.exists():
            path.replace(path.with_name("config.old.json"))
        print("At the next start Jade-Server opens its setup page. Restart it now.")
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    while serve_once():
        log.info("Starting again with the new settings")
