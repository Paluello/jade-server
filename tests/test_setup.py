"""The setup page: a new server configured from the browser, and what happens to the ones already running."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient

from jade_server import app as app_module
from jade_server import setup
from jade_server.app import create_app, create_setup_app
from jade_server.config import Settings

JELLYFIN = "http://192.168.1.10:8096"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in ("JADE_JELLYFIN_URL", "JADE_JELLYFIN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env


def make_settings(tmp_path: Path, slskd: bool = True, **values) -> Settings:
    (tmp_path / "music").mkdir(exist_ok=True)
    if slskd:
        (tmp_path / "slskd").mkdir(exist_ok=True)
    return Settings.load(
        music_dir=tmp_path / "music",
        data_dir=tmp_path / "data",
        slskd_config_dir=tmp_path / "slskd",
        import_mount=tmp_path / "import",
        **values,
    )


def client_for(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://nas.test")


class FakeServer:
    """Jellyfin's answers, over HTTP."""

    def __init__(self, router: respx.MockRouter, folder: str = "/media/musica") -> None:
        self.keys: list[dict] = []
        self.songs = [f"{folder}/Marea Bassa/Sale (2021)/0{n} - Brano.flac" for n in (1, 2, 3)]
        self.signed_out = 0
        router.get(f"{JELLYFIN}/System/Info/Public").respond(
            json={"ServerName": "Casa", "Version": "10.11.0", "Id": "id-1"}
        )
        router.post(f"{JELLYFIN}/Users/AuthenticateByName").mock(side_effect=self.sign_in)
        router.get(f"{JELLYFIN}/Auth/Keys").mock(side_effect=lambda r: httpx.Response(200, json={"Items": self.keys}))
        router.post(f"{JELLYFIN}/Auth/Keys").mock(side_effect=self.new_key)
        router.post(f"{JELLYFIN}/Sessions/Logout").mock(side_effect=self.sign_out)
        router.get(f"{JELLYFIN}/Library/VirtualFolders").mock(
            side_effect=lambda r: (
                httpx.Response(200, json=[{"CollectionType": "music", "Locations": [folder]}])
                if 'Token="key-1"' in r.headers["authorization"]
                else httpx.Response(401)
            )
        )
        router.get(f"{JELLYFIN}/Items").mock(
            side_effect=lambda r: httpx.Response(
                200, json={"TotalRecordCount": len(self.songs), "Items": [{"Path": p} for p in self.songs]}
            )
        )

    def sign_in(self, request):
        body = json.loads(request.content)
        if body["Pw"] != "pw":
            return httpx.Response(401)
        name = body["Username"]
        return httpx.Response(
            200,
            json={
                "AccessToken": "t",
                "User": {"Id": name, "Name": name, "Policy": {"IsAdministrator": name == "mattia"}},
            },
        )

    def new_key(self, request):
        self.keys.append({"AccessToken": "key-1", "AppName": request.url.params["app"]})
        return httpx.Response(204)

    def sign_out(self, request):
        self.signed_out += 1
        return httpx.Response(204)


@pytest.fixture
def jellyfin():
    with respx.mock(assert_all_called=False) as router:
        yield FakeServer(router)


ADMIN = {"url": "192.168.1.10:8096/web/index.html", "username": "mattia", "password": "pw"}


def add_song(root: Path) -> None:
    album = root / "Marea Bassa" / "Sale (2021)"
    album.mkdir(parents=True)
    (album / "01 - Brano.flac").touch()


async def test_from_nothing_to_a_running_server(tmp_path, jellyfin):
    settings = make_settings(tmp_path)
    assert settings.needs_setup
    add_song(settings.music_dir)
    app = create_setup_app(settings)
    restarts = []
    app.state.setup.restart = lambda: restarts.append(1)
    async with client_for(app) as client:
        assert (await client.get("/")).headers["location"] == "/setup"
        assert "Jade-Server" in (await client.get("/setup")).text
        assert (await client.get("/web/setup.js")).status_code == 200
        assert (await client.get("/api/v1/health")).json()["setup"] is True
        assert (await client.get("/setup/api/state")).json()["mode"] == "first"
        assert (await client.post("/setup/api/finish", json={})).status_code == 409

        answer = await client.post("/setup/api/jellyfin/sign-in", json=ADMIN)
        assert answer.json() == {"name": "Casa", "account": "mattia"}
        report = (await client.get("/setup/api/music")).json()
        assert (report["status"], report["songs"], report["matching"]) == ("ok", 3, 1)
        done = await client.post("/setup/api/finish", json={"timezone": "Europe/Lisbon"})
    assert done.status_code == 200 and restarts == [1]
    assert jellyfin.signed_out == 1

    path = settings.config_path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert '"pw"' not in path.read_text()
    ready = make_settings(tmp_path)
    assert not ready.needs_setup and not ready.set_by_environment
    assert (ready.jellyfin_url, ready.jellyfin_api_key) == (JELLYFIN, "key-1")
    assert ready.slskd_enabled is False and ready.timezone == "Europe/Lisbon" and ready.import_dir is None
    assert not (settings.data_dir / "setup-draft.json").exists()


async def test_the_same_key_is_used_again(tmp_path, jellyfin):
    async with client_for(create_setup_app(make_settings(tmp_path))) as client:
        for _ in range(2):
            assert (await client.post("/setup/api/jellyfin/sign-in", json=ADMIN)).status_code == 200
    assert len(jellyfin.keys) == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"username": "anna"}, "not_administrator"),
        ({"password": "no"}, "invalid_credentials"),
        ({"url": "http://localhost:8096"}, "localhost"),
        ({"url": "127.0.0.1:8096"}, "localhost"),
        ({"url": "ftp://nas"}, "bad_address"),
        ({"url": "nas:port"}, "bad_address"),
    ],
)
async def test_what_can_go_wrong_signing_in(tmp_path, jellyfin, change, code):
    async with client_for(create_setup_app(make_settings(tmp_path))) as client:
        answer = await client.post("/setup/api/jellyfin/sign-in", json=ADMIN | change)
    assert answer.json()["error"]["code"] == code
    assert jellyfin.keys == []


async def test_a_key_made_by_hand(tmp_path, jellyfin):
    async with client_for(create_setup_app(make_settings(tmp_path))) as client:
        wrong = await client.post("/setup/api/jellyfin/key", json={"url": JELLYFIN, "key": "wrong-key"})
        assert wrong.json()["error"]["code"] == "invalid_key"
        short = await client.post("/setup/api/jellyfin/key", json={"url": JELLYFIN, "key": "x"})
        assert short.status_code == 422


async def test_jellyfin_is_remembered_when_the_container_starts_again(tmp_path, jellyfin):
    async with client_for(create_setup_app(make_settings(tmp_path))) as client:
        await client.post("/setup/api/jellyfin/sign-in", json=ADMIN)
    async with client_for(create_setup_app(make_settings(tmp_path))) as client:
        state = (await client.get("/setup/api/state")).json()
    assert state["jellyfin"] == {"ready": True, "url": JELLYFIN, "name": "Casa"}
    assert "key-1" not in json.dumps(state)


async def music_status(settings: Settings) -> dict:
    state = setup.SetupState(settings, restart=lambda: None)
    state.values = {"jellyfin_url": JELLYFIN, "jellyfin_api_key": "key-1"}
    return await setup.check_music(state)


async def test_wrong_music_folders(tmp_path, jellyfin):
    settings = make_settings(tmp_path)
    assert (await music_status(settings))["status"] == "empty"
    (settings.music_dir / "Documenti").mkdir()
    assert (await music_status(settings))["status"] == "different"
    # /volume1 given instead of /volume1/musica
    add_song(settings.music_dir / "musica")
    report = await music_status(settings)
    assert (report["status"], report["inside"]) == ("too_high", "musica")
    jellyfin.songs = []
    settings.music_dir = tmp_path / "nowhere"
    assert (await music_status(settings))["status"] == "missing"
    settings.music_dir = tmp_path / "new"
    settings.music_dir.mkdir()
    assert (await music_status(settings))["status"] == "new"


async def test_soulseek_account_goes_to_slskd(tmp_path, jellyfin):
    settings = make_settings(tmp_path)
    async with client_for(create_setup_app(settings)) as client:
        await client.post("/setup/api/jellyfin/sign-in", json=ADMIN)
        answer = await client.post("/setup/api/soulseek", json={"username": "marea", "password": 'a"b: c'})
        assert answer.status_code == 200
        written = json.loads((settings.slskd_config_dir / "slskd.yml").read_text())
        assert written["soulseek"] == {"username": "marea", "password": 'a"b: c'}
        assert "shares" not in written  # nothing is shared unless the owner asks for it
        await client.post("/setup/api/finish", json={"formats": "space"})
    ready = make_settings(tmp_path)
    assert ready.slskd_enabled and ready.preferred_formats == ["mp3-320", "mp3-v0", "m4a"]
    assert ready.slskd_api_key == written["web"]["authentication"]["api_keys"]["jade"]["key"]


async def test_soulseek_off_leaves_slskd_without_an_account(tmp_path, jellyfin):
    settings = make_settings(tmp_path)
    async with client_for(create_setup_app(settings)) as client:
        await client.post("/setup/api/jellyfin/sign-in", json=ADMIN)
        await client.post("/setup/api/soulseek", json={"username": "marea", "password": "x"})
        await client.delete("/setup/api/soulseek")
        await client.post("/setup/api/finish", json={})
    assert json.loads((settings.slskd_config_dir / "slskd.yml").read_text())["soulseek"]["username"] == ""
    assert make_settings(tmp_path).slskd_enabled is False


async def test_import_folder_is_used_when_mounted(tmp_path):
    settings = make_settings(tmp_path)
    settings.save({"jellyfin_url": JELLYFIN, "jellyfin_api_key": "key-1"})
    (tmp_path / "import").mkdir()
    assert make_settings(tmp_path).import_dir == tmp_path / "import"


# ----- servers already running -----


async def test_a_server_with_its_env_file_does_not_change(tmp_path, monkeypatch):
    """Installed before this page existed: no setup, and nobody can change anything from the browser."""
    monkeypatch.setenv("JADE_JELLYFIN_URL", JELLYFIN)
    monkeypatch.setenv("JADE_JELLYFIN_API_KEY", "")
    settings = make_settings(tmp_path, slskd=False)
    assert not settings.needs_setup and settings.set_by_environment
    async with client_for(create_app(settings, start_worker=False)) as client:
        assert (await client.get("/")).headers["location"] == "/pair"
        assert (await client.get("/setup/api/state")).json() == {
            "mode": "environment",
            "version": app_module.__version__,
        }
        for method, path, body in (
            ("POST", "finish", {}),
            ("POST", "jellyfin/sign-in", ADMIN),
            ("POST", "unlock", {"username": "mattia", "password": "pw"}),
            ("GET", "music", None),
        ):
            answer = await client.request(method, "/setup/api/" + path, json=body)
            assert answer.json()["error"]["code"] == "set_by_environment", path


async def test_a_configured_server_asks_for_an_administrator(tmp_path, jellyfin):
    make_settings(tmp_path).save({"jellyfin_url": JELLYFIN, "jellyfin_api_key": "key-1", "slskd_enabled": False})
    app = create_app(make_settings(tmp_path), start_worker=False)
    async with client_for(app) as client:
        assert set((await client.get("/setup/api/state")).json()) == {"mode", "version"}
        for method, path, body in (
            ("GET", "jellyfin/search", None),
            ("POST", "jellyfin/check", {"url": JELLYFIN}),
            ("POST", "jellyfin/sign-in", ADMIN),
            ("POST", "jellyfin/key", {"url": JELLYFIN, "key": "key-1-long"}),
            ("GET", "music", None),
            ("POST", "soulseek", {"username": "a", "password": "b"}),
            ("GET", "soulseek", None),
            ("DELETE", "soulseek", None),
            ("POST", "finish", {}),
        ):
            answer = await client.request(method, "/setup/api/" + path, json=body)
            assert answer.status_code == 401, path
        anna = await client.post("/setup/api/unlock", json={"username": "anna", "password": "pw"})
        assert anna.status_code == 403
        assert (
            await client.post("/setup/api/unlock", json={"username": "mattia", "password": "pw"})
        ).status_code == 200
        state = (await client.get("/setup/api/state")).json()
        assert state["mode"] == "open" and state["jellyfin"]["ready"]
        assert (await client.post("/setup/api/finish", json={"formats": "space"})).status_code == 200
    changed = make_settings(tmp_path)
    assert changed.jellyfin_api_key == "key-1" and changed.preferred_formats[0] == "mp3-320"


def test_environment_wins_over_the_page(tmp_path, monkeypatch):
    make_settings(tmp_path).save({"jellyfin_url": JELLYFIN, "jellyfin_api_key": "key-1", "timezone": "Europe/Rome"})
    monkeypatch.setenv("JADE_TIMEZONE", "Asia/Tokyo")
    settings = make_settings(tmp_path)
    assert settings.timezone == "Asia/Tokyo" and settings.jellyfin_url == JELLYFIN


def test_setup_command_opens_the_page_again(tmp_path, monkeypatch, capsys):
    settings = make_settings(tmp_path)
    settings.save({"jellyfin_url": JELLYFIN, "jellyfin_api_key": "key-1"})
    monkeypatch.setenv("JADE_MUSIC_DIR", str(settings.music_dir))
    monkeypatch.setenv("JADE_DATA_DIR", str(settings.data_dir))
    monkeypatch.setattr("sys.argv", ["jade-server", "setup"])
    app_module.main()
    assert make_settings(tmp_path).needs_setup
    assert "Restart" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("given", "shown"),
    [("Casa", "Casa"), ("257744e991ad", "Jellyfin"), ("", "Jellyfin"), ("facade", "facade")],
)
async def test_a_container_id_is_not_a_name(given, shown):
    def answer(request):
        return httpx.Response(200, json={"ServerName": given, "Version": "10.10.7", "Id": "id-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        assert (await setup.look_at("http://jellyfin:8096", http))["name"] == shown


def test_docker_gateway(tmp_path):
    table = tmp_path / "route"
    table.write_text("Iface Destination Gateway Flags\neth0 00000000 010011AC 0003\neth0 000011AC 00000000 0001\n")
    assert setup.docker_gateway(str(table)) == "172.17.0.1"
    assert setup.docker_gateway(str(tmp_path / "none")) is None


def test_both_languages_say_everything():
    web = Path(setup.__file__).parent / "web"
    english, italian = (web / "texts.js").read_text().split("\n  it: {")
    keys = [set(re.findall(r'^    "([^"]+)":', part, re.M)) for part in (english, italian)]
    assert keys[0] == keys[1]
    used = set(re.findall(r'data-t="([^"]+)"', (web / "setup.html").read_text()))
    assert used <= keys[0]
