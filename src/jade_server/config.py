"""Settings, read from JADE_* environment variables or a .env file, or saved by the setup page."""

from __future__ import annotations

import json
import os
import secrets
from functools import cached_property
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# What the setup page writes in data/config.json. An environment variable always wins over it.
SAVED_FIELDS = (
    "jellyfin_url",
    "jellyfin_api_key",
    "slskd_enabled",
    "slskd_api_key",
    "preferred_formats_raw",
    "timezone",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JADE_", env_file=".env", extra="ignore")

    jellyfin_url: str = "http://jellyfin:8096"

    # The port this server listens on (inside the container).
    port: int = 8484
    # Bridge: the app reaches this server and Jellyfin from outside the house through iroh, with
    # nothing to open on the router. Off with JADE_BRIDGE_ENABLED=false. JADE_BRIDGE_RELAY: a relay
    # of your own instead of n0's free public ones.
    bridge_enabled: bool = True
    bridge_relay: str = ""
    jellyfin_api_key: str = ""

    music_dir: Path
    data_dir: Path = Path("/data")

    # Sources, tried in this order. The import folder is a place where you drop albums you
    # already own (bought, ripped); Soulseek goes through slskd and can be turned off.
    import_dir: Path | None = None
    slskd_enabled: bool = True
    slskd_url: str = "http://slskd:5030"
    slskd_api_key: str = ""
    slskd_downloads_dir: Path = Path("/downloads")

    # The setup page only. slskd's own folder, shared with this server so the page can write the Soulseek
    # account in slskd.yml; and where the import folder is, when docker-compose.yml mounts one.
    slskd_config_dir: Path = Path("/slskd")
    import_mount: Path = Path("/import")

    preferred_formats_raw: str = Field(default="flac,mp3-320", alias="JADE_PREFERRED_FORMATS")

    musicbrainz_url: str = "https://musicbrainz.org/ws/2"
    coverart_url: str = "https://coverartarchive.org"

    secret_key: str = ""
    token_days: int = 90
    max_active_requests: int = 2
    max_candidates_per_request: int = 10
    # Albums waiting in another user's queue don't hold one of the active places; at most this many wait at once.
    max_waiting_requests: int = 4
    trash_days: int = 30
    search_timeout_seconds: int = 90
    # A copy that never starts (the other user's queue doesn't move) is dropped after this many minutes.
    remote_queue_minutes: int = 30
    # A download that started and stopped moving: retry the file once, then try another copy.
    stall_minutes: int = 10
    # Soulseek users who refused or never sent a copy are tried last for this many days.
    peer_memory_days: int = 30
    worker_interval_seconds: float = 3.0

    # Library index for suggestions: how often it runs, and the pause between two artists asked to MusicBrainz.
    library_interval_hours: float = 6.0
    profile_pause_seconds: float = 2.0
    # Similar artists from ListenBrainz (only artist ids are sent). Off: suggestions use MusicBrainz alone.
    listenbrainz_enabled: bool = True
    listenbrainz_url: str = "https://api.listenbrainz.org"
    listenbrainz_labs_url: str = "https://labs.api.listenbrainz.org"
    # Similar songs come from an experimental ListenBrainz service whose "algorithm" name changes now and
    # then: when it does, songs fall back to similar artists until the name here is updated.
    listenbrainz_recordings_algorithm: str = (
        "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
    )
    # How many songs per person are asked for similar songs at each library index (one call each).
    similar_recordings_per_run: int = 300
    # Songs whose tagged id is not a recording are looked up by title and artist, this many per index
    # run, with this pause between two.
    recording_search_per_run: int = 4000
    recording_search_pause_seconds: float = 1.0

    # Sound: the audio files are analysed on this machine, slowly, to know what songs sound like (how
    # intense, which ones sound alike). Nothing is sent anywhere. One low-priority process, a few songs
    # at a time, with a pause between batches.
    sound_enabled: bool = True
    sound_batch: int = 20
    sound_pause_seconds: float = 5.0
    sound_interval_minutes: float = 30.0

    # Playlists ("mix"): the time zone used for "this morning" and "Monday" when the app doesn't say its own.
    timezone: str = "Europe/Rome"

    # Lyrics: songs without lyrics get them from LRCLIB (title, artist, album and length are sent), and
    # lyrics that look like another song's are replaced, or marked doubtful when there is nothing better.
    lyrics_enabled: bool = True
    lrclib_url: str = "https://lrclib.net"
    # Pause between two songs asked to LRCLIB, and how often the server looks for songs to check.
    lyrics_pause_seconds: float = 1.0
    lyrics_interval_hours: float = 1.0

    @classmethod
    def load(cls, **values) -> Settings:
        """The environment, completed with what the setup page saved."""
        settings = cls(**values)
        saved = settings.saved()
        if not saved:
            return settings
        update = {k: saved[k] for k in SAVED_FIELDS if k in saved and k not in settings.model_fields_set}
        if settings.import_dir is None and settings.import_mount.is_dir():
            update["import_dir"] = settings.import_mount
        return settings.model_copy(update=update)

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    def saved(self) -> dict:
        try:
            data = json.loads(self.config_path.read_text())
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, values: dict) -> None:
        """Written whole and then renamed: a crash halfway never leaves half a file. It holds keys, so 0600."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        write_private(self.config_path, json.dumps({k: values[k] for k in SAVED_FIELDS if k in values}, indent=2))

    @property
    def set_by_environment(self) -> bool:
        """Installed with a .env file, as before the setup page existed: the page changes nothing."""
        return not self.config_path.exists() and bool({"jellyfin_url", "jellyfin_api_key"} & self.model_fields_set)

    @property
    def needs_setup(self) -> bool:
        return not self.config_path.exists() and not self.set_by_environment

    @property
    def preferred_formats(self) -> list[str]:
        return [f.strip().lower() for f in self.preferred_formats_raw.split(",") if f.strip()]

    @property
    def import_enabled(self) -> bool:
        return self.import_dir is not None

    @property
    def database_path(self) -> Path:
        return self.data_dir / "jade.db"

    @property
    def trash_dir(self) -> Path:
        return self.data_dir / "trash"

    @property
    def tmp_dir(self) -> Path:
        """Staging folder inside the music folder, so the final move is an atomic rename."""
        return self.music_dir / ".jade-tmp"

    @cached_property
    def signing_key(self) -> str:
        """JADE_SECRET_KEY, or a random key generated once and kept in the data folder."""
        if self.secret_key:
            return self.secret_key
        path = self.data_dir / "secret.key"
        if path.exists():
            return path.read_text().strip()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key = secrets.token_urlsafe(48)
        path.write_text(key)
        path.chmod(0o600)
        return key


def write_private(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".new")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(text)
    temporary.replace(path)
