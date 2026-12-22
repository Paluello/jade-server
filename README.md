# Jade-Server

**English** · [Italiano](README.it.md)

The optional companion server for [Jade](https://github.com/Paluello/jade-ios), a native music app for [Jellyfin](https://jellyfin.org). It sits next to Jellyfin and adds what a player alone can't do: mixes made from your own library, lyrics that fix themselves, access from outside your home without opening ports, and album requests.

Jade works fine without it.

> **How it's made.** The code is written by Claude (Anthropic), directed by Mattia Paluello, a designer, who decides what it should do, chooses between the options and tests it every day on a real home server. The project started in November 2026 and is maintained by one person.

## What it does

- **Mixes for each person:** one for right now that changes with the time of day, one for each side of your taste, a weekly one, and mixes you create from a mood. All of it from music you already have (see [Mixes](#mixes)).
- **Suggestions with a reason:** "For you", "Rediscover" and radio from a track, an album or an artist. Each one says why it is there (see [Suggestions](#suggestions)).
- **Lyrics:** finds the missing ones on LRCLIB and notices the wrong ones by itself (see [Lyrics](#lyrics)).
- **Away from home:** Jade reaches your server through [iroh](https://iroh.computer), with no open ports, VPN or domain (see [Away from home](#away-from-home)).
- **Album requests:** look up an album on [MusicBrainz](https://musicbrainz.org) and request it from the app. Jade-Server looks in the sources you configured, checks the copy track by track, writes tags and cover art and files it as `Artist/Album (Year)/NN - Title.ext`. You have the last word: a wrong album goes to a trash folder.
- **Library checkup:** duplicate albums, damaged albums and stuck requests.
- **Your Jellyfin accounts:** family and friends sign in with theirs, and everyone has their own mixes and requests.

You choose which sources requests use:

- **Import folder:** drop in albums you already own (bought as downloads, ripped from your CDs). Jade-Server recognises, tags and files them. It always looks here first.
- **Soulseek**, through [slskd](https://github.com/slskd/slskd), optional. Read [Responsible use](#responsible-use) first.

<a id="installazione"></a>

## Installation

You need an always-on machine with Docker, the same one that runs Jellyfin, so that Jade-Server can write straight into your music folder. Jellyfin 10.10 or later.

You change one line in a file. Everything else is asked in the browser.

1. **Get the file.** Copy [install/docker-compose.yml](install/docker-compose.yml) and paste it as a new project in your NAS or Docker panel (Synology Container Manager, UGREEN Docker, Portainer, Dockge). In the line marked with `<<<`, put the folder with your music, the same one Jellyfin reads. Then start it.
2. **Open `http://<server>:8484`** in a browser, from a computer or a phone. The page finds Jellyfin, makes its API key when you sign in, checks that the music folder is the right one, and asks where new albums can come from.
3. **Pair your phone** with the QR code at the end.

![The setup page: finding Jellyfin, a wrong music folder explained, sources for new albums, the QR code](docs/images/setup.webp)

From a terminal, the first step is:

```sh
mkdir jade-server && cd jade-server
curl -O https://raw.githubusercontent.com/Paluello/jade-server/main/install/docker-compose.yml
nano docker-compose.yml        # the line marked with <<<
docker compose up -d
```

- **Do it right after starting the server:** until it is set up, anyone on your network can open the page. Afterwards it asks for a Jellyfin administrator.
- **Import folder (optional):** a folder where you drop albums you already own, one folder each. Remove the `#` from the `:/import` line and put your folder there. A matching album is moved into the library, so the folder empties itself.
- **Soulseek (optional):** off until you turn it on in the page. Nothing of yours is shared unless you uncomment the two sharing lines in the file.
- **Changing your mind:** open `http://<server>:8484/setup`. If Jellyfin has moved and you can't sign in any more: `docker exec jade-server jade-server setup`, then restart the container.
- **Updating:** pull the new image from your panel, or `docker compose pull && docker compose up -d`.
- **Backing up:** `docker cp jade-server:/data ./jade-backup`. It holds everything Jade-Server knows (settings, database, token key, bridge identity, trash).

### With a .env file

The other way, for who prefers to keep every setting in a file or to build the image from the source. Servers installed like this keep working as they are, and the setup page changes nothing on them.

```sh
git clone https://github.com/Paluello/jade-server.git
cd jade-server
cp .env.example .env
nano .env                      # music folder, Jellyfin, sources
mkdir -p data/jade data/slskd/downloads data/import data/shared
docker compose up -d --build
```

Then:

1. **Jellyfin API key:** in Jellyfin, *Dashboard › API Keys › +*, name it "Jade-Server" and paste it into `JADE_JELLYFIN_API_KEY`.
2. **Import folder:** `data/import` by default; set `IMPORT_DIR` in `.env` to use another one. One album per folder. A matching album is moved into the library, so the folder empties itself.
3. **slskd (optional):** the compose file starts it with your own Soulseek account and the same `JADE_SLSKD_API_KEY`. Its page is at `http://<server>:5030`. By default it shares an empty folder (`data/shared`), so nothing; set `SHARE_DIR` in `.env` to share something else. If you don't want slskd at all, set `JADE_SLSKD_ENABLED=false` and start only the server with `docker compose up -d --build --no-deps jade-server`.
4. **In Jade:** at home the app finds Jade-Server by itself. Otherwise open `http://<server>:8484/pair` on a computer and scan the QR code.

Quick check: `curl http://<server>:8484/api/v1/health` should answer with `"jellyfin": "ok"` and the list of sources, each with `"ok": true`.

### If you already run slskd

Use `docker-compose.existing-slskd.yml`, which starts only Jade-Server. In `.env` also set `SLSKD_DOWNLOADS_DIR` (the folder your slskd downloads to, the one mounted as `/downloads`), `JADE_SLSKD_URL` (the address of its web page) and, in `JADE_SLSKD_API_KEY`, one of its API keys (in its `slskd.yml`, under `web.authentication.api_keys`).

```sh
docker compose -f docker-compose.existing-slskd.yml up -d --build
```

### Updating and backing up a .env installation

```sh
git pull && docker compose up -d --build
```

Everything Jade-Server knows is in `data/jade` (database, token key, bridge identity, trash). It is the only folder to back up.

### Settings

The names with `JADE_` also work under `environment:` in `install/docker-compose.yml`, and win over the setup page. The others are only for the `.env` file.

| Variable | What it is |
|---|---|
| `MUSIC_DIR` | The music folder on the server, the same one Jellyfin reads |
| `PUID`, `PGID` | User and group that own the music folder (run `id` to see them) |
| `JADE_JELLYFIN_URL` | Jellyfin's address as seen from the container |
| `JADE_JELLYFIN_API_KEY` | Jellyfin API key |
| `IMPORT_DIR` | Import folder on the server (default `./data/import`) |
| `JADE_SLSKD_ENABLED` | `false` to not use Soulseek (default `true`) |
| `SHARE_DIR` | Folder slskd shares, read-only (default `./data/shared`, empty) |
| `SOULSEEK_USERNAME`, `SOULSEEK_PASSWORD` | Soulseek account, if you use it |
| `JADE_SLSKD_API_KEY` | A long random string shared by Jade-Server and slskd |
| `JADE_PREFERRED_FORMATS` | Formats in order of preference (`flac,mp3-320`) |
| `JADE_TIMEZONE` | Used when the app doesn't send its time zone (default `Europe/Rome`) |

<details>
<summary>Less common settings</summary>

| Variable | What it is | Default |
|---|---|---|
| `JADE_BRIDGE_ENABLED` | `false` turns off access from outside home | `true` |
| `JADE_BRIDGE_RELAY` | Your own iroh relay instead of the public ones | |
| `JADE_LYRICS_ENABLED` | `false` leaves lyrics alone | `true` |
| `JADE_LYRICS_PAUSE_SECONDS` | Pause between two tracks asked to LRCLIB | 1 |
| `JADE_LYRICS_INTERVAL_HOURS` | How often to look for tracks to check | 1 |
| `JADE_LISTENBRAINZ_ENABLED` | `false` never contacts ListenBrainz | `true` |
| `JADE_LISTENBRAINZ_LABS_URL` | Similar artists ranking; empty to use only ListenBrainz radio | |
| `JADE_LISTENBRAINZ_RECORDINGS_ALGORITHM` | Name of the ListenBrainz similar tracks algorithm | |
| `JADE_LIBRARY_INTERVAL_HOURS` | How often to read the library again | 6 |
| `JADE_SOUND_ENABLED` | `false` turns off sound analysis | `true` |
| `JADE_SOUND_BATCH` | Tracks analysed before a pause | 20 |
| `JADE_SOUND_PAUSE_SECONDS` | Length of that pause | 5 |
| `JADE_SOUND_INTERVAL_MINUTES` | How often to look for new tracks to analyse | 30 |
| `JADE_MAX_ACTIVE_REQUESTS` | Requests worked on at once | 2 |
| `JADE_MAX_WAITING_REQUESTS` | Albums that can wait in other users' queues | 4 |
| `JADE_MAX_CANDIDATES_PER_REQUEST` | Copies tried for each request, at most | 10 |
| `JADE_SEARCH_TIMEOUT_SECONDS` | Length of a search | 90 |
| `JADE_REMOTE_QUEUE_MINUTES` | Minutes in a queue that doesn't move before trying another copy | 30 |
| `JADE_STALL_MINUTES` | Minutes before a stopped download is asked for again | 10 |
| `JADE_PEER_MEMORY_DAYS` | Days a user who refused stays at the bottom | 30 |
| `JADE_TRASH_DAYS` | Days an album stays in the trash | 30 |

</details>

## Mixes

Mixes are playlists the server prepares for each person. A mix stays the same until it expires, so when you open it again you find the same tracks.

| Mix | What's in it | Renewed |
| --- | --- | --- |
| Today's mix | What you usually play at this hour, with a mood | Morning, afternoon, evening, night |
| Taste mixes | One for each family of genres you play (2 to 6) | Every day |
| Weekly mix | Tracks you own and have hardly ever played, close to your taste | Monday |
| On repeat | Your most played of the last 30 days | Every day |
| Rediscover | Loved, and not heard for months | Every 5 days |
| Your top tracks | Your chart, by genre | Monday |
| Made by you | Mood, starting point (genre, artist, most played) and length | Kept for a week |

**How it chooses.** For tracks you know, it counts how you listen: a finished track counts, one skipped after a few seconds counts as half a skip, one you went looking for counts more than one that came up in a mix. For tracks you don't know, it looks for a reason: other people play it alongside a track you love (ListenBrainz), it's by an artist close to yours, it sounds like a track you love, or it's an unheard track by an artist you love. Then it balances the result, and never plays the same artist twice in a row.

**Moods.** Calm, energy, focus, melancholy, party. They come from genres, tags and sound: they steer a mix, they are not a precise label.

**Sound.** Jade-Server analyses your audio files on your own machine with [PyAV](https://pyav.org) and numpy: 16 numbers per track, such as tempo, loudness and brightness. That tells it how intense a track is, which ones sound alike and how to order a mix. It runs as a single low-priority process (about 150 MB of memory) and pauses often. Mixes work right away and get better as it goes. Sound says how intense a track is, not whether it's happy or sad.

## Suggestions

- **For you:** a daily mix of tracks you love and haven't heard for a couple of weeks, and tracks by nearby artists you hardly know.
- **Rediscover:** tracks you love and haven't heard for at least three months.
- **Radio:** starts from a track, an album or an artist and moves to the closest artists.

"Close" means played together by other people (ListenBrainz), linked on MusicBrainz (members, collaborations) or sharing tags and genres. Tracks skipped twice don't come back, and you can say "Not interested" to a track, an album or an artist.

This works best when your files have MusicBrainz IDs in their tags ([Picard](https://picard.musicbrainz.org) adds them). Without IDs, Jade-Server looks tracks up by title and artist, and falls back on Jellyfin genres.

## Lyrics

Jade-Server keeps lyrics in order in the background, one track per second, starting from the most played. For each track it asks [LRCLIB](https://lrclib.net), an open lyrics archive, for that exact recording: same title, same artist, length within 2 seconds.

- **Missing:** it gives them to Jellyfin, synced when available.
- **Wrong:** lines after the end of the track, another title, artist or length in the file, or words that have nothing to do with the right version. They get replaced.
- **Doubtful:** if there is nothing better they stay, and the app shows a note above them.
- **Plain, when LRCLIB has the same words synced:** replaced with the synced ones.

Nobody has to report anything: when the app sees lyrics opened and closed right away by two people, or on three different days, the server checks that track again. It also works alongside Jellyfin's LrcLib plugin.

## Away from home

Jade-Server is also a bridge: outside your home, the app reaches it and Jellyfin through [iroh](https://iroh.computer). There's nothing to configure on your router.

- **Pairing:** at home Jade finds Jade-Server and offers to pair. Otherwise `http://<server>:8484/pair` shows a QR code and a code to copy, valid for 10 minutes and for one phone.
- **Connection:** devices connect directly when the networks allow it. Otherwise they go through iroh's free public relays, which only see encrypted data. Jellyfin still asks for its own sign-in.
- **Listen together:** someone hosting a room away from home can play the whole library, not only downloaded tracks.
- The bridge identity is in `data/jade/bridge.json`. If you delete it, phones have to be paired again.

## How a request works

`queued → looking in your sources → (you choose | download) → check → tags and filing → Jellyfin refresh → to review → approved | discarded`

- **No duplicates.** Before accepting a request, and again before searching, Jade-Server checks whether you already have the album: by MusicBrainz ID, then by name, then in the music folders. You can still ask for it anyway, for example for another edition.
- **It never overwrites** a folder in your library, and Jellyfin never sees half an album: files are prepared in `MUSIC_DIR/.jade-tmp` and moved in one step.
- **It never deletes** anything from your music folder. It only moves to the trash (`data/jade/trash`, 30 days) an album it added and you discarded, or the duplicates you pick in the library checkup.
- **It handles problems by itself.** If a copy is refused, stuck or damaged it tries the next one, up to 10. When it runs out of ideas it asks you to choose, and tells you why each copy was left out.

## Privacy

Your listening history never leaves your server. Jade-Server has no account, telemetry or tracking of its own. This is what it sends out, and you can turn off everything but MusicBrainz and Cover Art Archive:

| Service | What it receives |
|---|---|
| MusicBrainz | Album searches and artist IDs |
| ListenBrainz | MusicBrainz IDs of tracks and artists; title and artist of tracks it has to recognise |
| Cover Art Archive | IDs of the albums whose cover it needs |
| LRCLIB | Title, artist, album and length of a track |
| Soulseek, only if you use it | Artist and album you requested |
| iroh | What devices need to find each other, and encrypted traffic when a direct connection isn't possible |

<a id="uso-responsabile"></a>

## Responsible use

Jade-Server is a tool to organise **your** music. The project doesn't host, index or distribute music, and has no agreement with Soulseek, Jellyfin or any record label.

- Only request, download and share music you have the right to have: albums you bought, freely licensed music, recordings whose artists give them away.
- Copyrighted material can also be found on Soulseek. Downloading it without permission is illegal in many countries, Italy included, and **sharing it is even more serious**. That's why the compose file shares nothing: if you want to share, you choose a folder of files you're allowed to share with `SHARE_DIR`.
- Whoever installs and uses Jade-Server is responsible for what goes through it.

## API

Everything is under `/api/v1`, with interactive documentation at `http://<server>:8484/docs`. The original design, in Italian, is in [docs/plan-1.0.md](docs/plan-1.0.md). The [Italian README](README.it.md) describes the mixes and lyrics endpoints in more detail.

## Development

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
JADE_MUSIC_DIR=/tmp/music JADE_DATA_DIR=/tmp/jade uv run jade-server
```

Bug reports and ideas are welcome in the [issues](https://github.com/Paluello/jade-server/issues), in English or Italian.

## License and credits

AGPL-3.0. The ideas behind scoring and checking copies are inspired by DroppedNeedle, but no code comes from it.
