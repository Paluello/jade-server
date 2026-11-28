# Jade-Server 1.0: piano di implementazione

> **Per agenti:** SOTTO-SKILL RICHIESTA: superpowers:subagent-driven-development (consigliata) o superpowers:executing-plans, task per task. I passi usano le caselle (`- [ ]`). Ogni task segue TDD: test che falliscono, implementazione, test verdi, commit.

**Obiettivo:** dall'app Jade si cerca un album su MusicBrainz, lo si richiede, e Jade-Server lo procura da Soulseek (via slskd), lo verifica, lo tagga e lo mette nella cartella che Jellyfin legge. Poco dopo l'album compare nell'app.

**Dove gira:** a casa, sulla stessa macchina di Jellyfin (decisione di Mattia, 28 nov 2026). Scrive direttamente nella cartella della musica.

**Architettura:** un pacchetto Python `jade_server` con API FastAPI, database SQLite (SQLAlchemy 2 + Alembic), un lavoratore asincrono nello stesso processo che porta avanti le richieste come macchina a stati persistita nel database. Client separati e sostituibili per Jellyfin, MusicBrainz e slskd, tutti dietro `httpx.AsyncClient` così nei test si usano `respx`/trasporti finti.

**Stack:** Python 3.13, FastAPI, Uvicorn, SQLAlchemy 2 (async, aiosqlite), Alembic, httpx, pydantic-settings, mutagen, sse-starlette, pytest + pytest-asyncio + respx, ruff, uv per le dipendenze. Docker + docker-compose.

**Spec:** documento "Jade: progetto app e server" (https://claude.ai/artifact/LjnEuobECR5unTEanjyFST), sezione "Architettura di Jade-Server". Copia in Markdown in `docs/design.md` al Task 1.

## Vincoli globali

- Repo `Paluello/jade-server`, licenza AGPL-3.0.
- Nessun codice preso da DroppedNeedle.
- Codice, nomi, commit e log in inglese; messaggi d'errore dell'API in inglese con un `code` stabile (l'app li traduce).
- Più persone: ogni richiesta e ogni ascolto appartiene a un `user_id` Jellyfin. Una persona vede solo le sue richieste; un amministratore Jellyfin le vede tutte.
- Configurazione da variabili d'ambiente / file `.env` (wizard web rimandato alla 1.1).
- MusicBrainz: al massimo 1 richiesta al secondo, `User-Agent: JadeServer/<versione> ( https://github.com/Paluello/jade-server )`.
- Nessun dato d'ascolto esce dal server.
- La coda sopravvive ai riavvii: ogni passaggio di stato è scritto prima di fare il lavoro successivo, e all'avvio le richieste "in corso" riprendono dal loro stato.
- Mai cancellare file nella cartella della musica. I file si spostano solo dopo la verifica. L'unica uscita è il rifiuto di un album importato da Jade-Server stesso, che va nel cestino di `JADE_DATA_DIR`, mai cancellato subito.

## Configurazione (`jade_server/config.py`)

| Variabile | Esempio | Note |
|---|---|---|
| `JADE_JELLYFIN_URL` | `http://jellyfin:8096` | |
| `JADE_JELLYFIN_API_KEY` | | chiave creata nel pannello Jellyfin, serve per `/Library/Refresh` |
| `JADE_MUSIC_DIR` | `/music` | la cartella che Jellyfin legge |
| `JADE_SLSKD_URL` | `http://slskd:5030` | |
| `JADE_SLSKD_API_KEY` | | |
| `JADE_SLSKD_DOWNLOADS_DIR` | `/downloads` | dove slskd salva i file, montata anche in Jade-Server |
| `JADE_PREFERRED_FORMATS` | `flac,mp3-320` | ordine di preferenza |
| `JADE_DATA_DIR` | `/data` | database e chiave per i token |
| `JADE_SECRET_KEY` | | generata al primo avvio se manca, salvata in `JADE_DATA_DIR` |

## API verso l'app

Tutte sotto `/api/v1`, JSON, token nell'header `Authorization: Bearer <token>`.

- `GET /health` → `{"version": "1.0.0", "jellyfin": "ok"|"unreachable", "slskd": "ok"|"unreachable"}` (senza login: l'app lo usa per capire se c'è un Jade-Server).
- `POST /auth/login` `{"username","password"}` → `{"token","user":{"id","name","isAdmin"}}`. Il server chiama `POST /Users/AuthenticateByName` su Jellyfin; se va bene emette un token suo (firmato, 90 giorni). La password non viene salvata.
- `GET /catalog/search?q=&type=album|artist` → risultati MusicBrainz (release-group).
- `GET /catalog/artists/{mbid}` → artista e i suoi album (release-group di tipo Album/EP).
- `GET /catalog/albums/{mbid}` → release-group con le edizioni (release) e, per ognuna, numero di tracce e durate.
- `POST /requests` `{"releaseGroupId","releaseId"?}` → richiesta creata (se `releaseId` manca il server sceglie l'edizione più comune). Se lo stesso album è già in libreria o già richiesto, risponde con quello esistente.
- `GET /requests` e `GET /requests/{id}` → stato, passo, candidati (se in "Da rivedere"), errore.
- `POST /requests/{id}/retry`, `POST /requests/{id}/pick` `{"candidateId"}`, `DELETE /requests/{id}` (annulla).
- `POST /requests/{id}/approve` e `POST /requests/{id}/reject` `{"reason"?, "tryAnother": bool}`.
- `GET /requests/summary` → `{"awaitingApproval": n, "needsPick": n, "active": n}` per il numero sul riquadro "Richieste".
- `GET /catalog/search` segna ogni album con `inLibrary` (cercato su Jellyfin per ID MusicBrainz, poi per artista + titolo) e `requestId` se è già stato richiesto.
- `GET /events` → Server-Sent Events: `request.updated` con la richiesta intera.
- `POST /plays` `[{"trackId","startedAt","secondsPlayed","skipped","source"}]` → salvati per utente, idempotenti su (`user_id`, `trackId`, `startedAt`).

## Stati di una richiesta

`queued → searching → (needs_pick | downloading) → verifying → importing → refreshing → awaiting_approval → (approved | rejected)`, più `failed` e `cancelled`.

- `needs_pick` ("Scegli" nell'app): nessun candidato sopra la soglia automatica; la persona sceglie con `/pick`.
- `awaiting_approval` ("Da controllare"): l'album è già in libreria e in Jellyfin, ascoltabile, ma aspetta l'ok di chi l'ha chiesto. Richiesta di Mattia (28 nov): ogni album arrivato resta come record da controllare, anche se quasi sempre va bene.
- `approved`: resta nello storico con la data.
- `rejected`: l'album viene spostato da `JADE_MUSIC_DIR` in `JADE_DATA_DIR/trash/<request_id>/` (cancellato davvero dopo 30 giorni), Jellyfin aggiorna la libreria; la persona sceglie "prova un'altra copia" (riparte da `searching` escludendo la copia scartata) oppure "lascia perdere". Resta nello storico con il motivo.
- `failed`: con `errorCode` (`no_results`, `download_failed`, `verification_failed`, `import_failed`) e il passo in cui è successo. `/retry` riparte da `searching` escludendo i candidati già falliti.

## Focus della revisione

1. **Riavvio a metà:** server spento durante `downloading` o `importing`; al riavvio la richiesta riprende senza doppioni in libreria e senza file mezzi copiati (copia in cartella temporanea dentro `JADE_MUSIC_DIR/.jade-tmp`, poi `rename` atomico).
2. **Punteggio:** una cartella con 11 tracce per un'edizione da 12 non parte mai da sola; un MP3 128 non batte un FLAC completo.
3. **Nomi file:** caratteri vietati (`/ : ? * " < > |`), nomi lunghi, Unicode (`Sigur Rós`, `坂本龍一`), artisti "Various Artists".
4. **Più utenti:** Anna non vede né annulla le richieste di Mattia.
5. **MusicBrainz:** mai più di 1 richiesta al secondo, anche con più richieste in parallelo.

---

### Task 1: Repo, pacchetto, CI e Docker

**File:** `pyproject.toml` (uv, ruff, pytest), `LICENSE` (AGPL-3.0), `README.md` (italiano: cos'è, installazione con compose, variabili), `docs/design.md`, `.gitignore`, `jade_server/__init__.py` (`__version__ = "1.0.0"`), `jade_server/app.py` (factory `create_app(settings)`), `jade_server/config.py`, `Dockerfile` (python:3.13-slim, utente non root), `docker-compose.yml` (jade-server + slskd, volumi `/music`, `/downloads`, `/data`), `.env.example`, `.github/workflows/ci.yml` (ruff + pytest su ubuntu-latest).

- [ ] Test: `GET /api/v1/health` risponde 200 con `version`.
- [ ] Test: `Settings` legge le variabili e fallisce in modo chiaro se manca `JADE_MUSIC_DIR`.
- [ ] Commit `chore: scaffold project, CI and Docker`.

### Task 2: Database e migrazioni

**File:** `jade_server/db.py`, `jade_server/models.py`, `alembic/`.

Tabelle: `users(id TEXT PK, name, is_admin, last_seen)`, `requests(id, user_id, release_group_id, release_id, artist, title, year, track_count, state, step_detail, error_code, error_message, chosen_candidate_id, created_at, updated_at)`, `candidates(id, request_id, username, folder, files JSON, format, bitrate, score, score_detail JSON, status: new|tried|failed)`, `plays(id, user_id, track_id, started_at, seconds_played, skipped, source, UNIQUE(user_id, track_id, started_at))`.

- [ ] Test: migrazione su database vuoto crea le tabelle; round trip Unicode; vincolo di unicità sui play.
- [ ] Commit `feat: database schema and migrations`.

### Task 3: Accesso con Jellyfin

**File:** `jade_server/clients/jellyfin.py`, `jade_server/auth.py`, `jade_server/routes/auth.py`.

- [ ] Test (respx): credenziali giuste → token e utente salvato; 401 da Jellyfin → 401 `invalid_credentials`; Jellyfin irraggiungibile → 503 `jellyfin_unreachable`; token scaduto o manomesso → 401; `isAdmin` letto da `User.Policy.IsAdministrator`.
- [ ] Commit `feat: login with Jellyfin accounts`.

### Task 4: Catalogo MusicBrainz

**File:** `jade_server/clients/musicbrainz.py` (con limitatore 1/s condiviso), `jade_server/routes/catalog.py`.

- [ ] Test: ricerca album mappa release-group → `{id, title, artist, year, type, coverUrl}` (Cover Art Archive `https://coverartarchive.org/release-group/{id}/front-250`); dettaglio album elenca edizioni con tracce e durate; due chiamate ravvicinate sono distanziate di almeno 1 s (orologio finto); 503 da MusicBrainz → riprova una volta, poi 502 `catalog_unavailable`.
- [ ] Commit `feat: MusicBrainz catalog search`.

### Task 5: Client slskd e punteggio

**File:** `jade_server/clients/slskd.py`, `jade_server/scoring.py`.

slskd: `POST /api/v0/searches` `{"searchText"}`, `GET /api/v0/searches/{id}` fino a `isComplete`, `GET /api/v0/searches/{id}/responses`, `POST /api/v0/transfers/downloads/{username}` con la lista dei file, `GET /api/v0/transfers/downloads/{username}` per lo stato. Header `X-API-Key`.

Punteggio (funzione pura, pesi in un solo posto, da tarare): raggruppa le risposte per cartella; scarta cartelle senza file audio; punti per numero di tracce uguale all'edizione (obbligatorio per l'automatico), durate entro ±3 s per traccia, formato secondo `JADE_PREFERRED_FORMATS`, slot libero e velocità di upload, penalità per coda lunga. Soglia automatica: tracce uguali + durate tutte nei limiti + formato tra i preferiti.

- [ ] Test: i casi del "Focus della revisione" punto 2; cartelle con dischi in sottocartelle (`CD1`, `CD2`); file `.cue`/`.log`/immagini ignorati nel conteggio.
- [ ] Commit `feat: slskd client and candidate scoring`.

### Task 6: Lavoratore e macchina a stati

**File:** `jade_server/worker.py`, `jade_server/routes/requests.py`, `jade_server/events.py`.

Un solo lavoratore asincrono avviato con l'app; al massimo 2 richieste attive insieme; legge dal database le richieste non finite e le porta avanti un passo alla volta. Ogni passo è una funzione `async def step_<stato>(request) -> nuovo_stato`, idempotente.

- [ ] Test con client finti: percorso felice fino a `importing`; nessun candidato buono → `review`, poi `/pick` → `downloading`; download fallito → prova il candidato successivo, dopo 3 candidati → `failed`; `/retry` esclude i falliti; `/cancel` ferma il download su slskd; riavvio a metà riprende dal passo salvato; un utente non vede le richieste di un altro (admin sì); richiesta doppia restituisce quella esistente.
- [ ] Test approvazione: `approve` porta in `approved`; `reject` sposta la cartella nel cestino, chiama il refresh e, con `tryAnother`, riparte da `searching` senza la copia scartata; solo chi ha chiesto (o un admin) può approvare o rifiutare; pulizia del cestino dopo 30 giorni.
- [ ] Test SSE: un cambio di stato arriva sul flusso di quell'utente.
- [ ] Commit `feat: request worker and API`.

### Task 7: Verifica, tag e archiviazione

**File:** `jade_server/importer.py`, `jade_server/naming.py`.

- Verifica: ogni file si apre con mutagen, durata entro ±3 s dalla traccia MusicBrainz, numero di file uguale alle tracce.
- Tag: titolo, artista, album, artista dell'album, anno, numero traccia/disco, ID MusicBrainz (release, release-group, recording, artista), copertina da Cover Art Archive incorporata e salvata come `cover.jpg`.
- Percorso: `Artista/Album (Anno)/NN - Titolo.ext`, con `Disco N/` se più dischi; nomi ripuliti.
- Copia in `JADE_MUSIC_DIR/.jade-tmp/<request_id>/`, poi `rename` nella destinazione. Se la destinazione esiste già, `failed` con `already_exists` (mai sovrascrivere).

- [ ] Test con file FLAC e MP3 minuscoli generati nei test (silenzio): tag scritti e riletti; percorsi con caratteri vietati e Unicode; doppio disco; durata sbagliata → `verification_failed`; interruzione dopo la copia temporanea → il nuovo avvio completa senza doppioni.
- [ ] Commit `feat: verify, tag and import albums`.

### Task 8: Aggiornamento di Jellyfin e ascolti

**File:** `jade_server/clients/jellyfin.py`, `jade_server/routes/plays.py`.

- [ ] Test: dopo `importing` il server chiama `POST /Library/Refresh` con la chiave API e passa a `awaiting_approval`; se Jellyfin non risponde riprova 3 volte con attesa crescente, poi `awaiting_approval` comunque con avviso (i file sono già al loro posto e Jellyfin li troverà alla scansione periodica).
- [ ] Test: `POST /plays` salva in blocco, ignora i doppioni, rifiuta oltre 1.000 righe per chiamata.
- [ ] Commit `feat: Jellyfin refresh and play collection`.

### Task 9: Prova completa e documentazione

- [ ] Test di integrazione end to end con tutti i client finti: login → ricerca → richiesta → `awaiting_approval` → `approved`, file nella cartella con i tag giusti.
- [ ] README: installazione con compose accanto a Jellyfin (stessa cartella `/music`), come creare la chiave API di Jellyfin e di slskd, aggiornamento, backup di `/data`.
- [ ] Prova vera sul server di casa di Mattia con un album piccolo (da fare con Mattia).
- [ ] Commit `docs: installation guide`, PR.

## Dopo la 1.0

- App (jade-ios), da mockup https://claude.ai/artifact/F5hZPauEDvjNL8YPsyJhuc:
  - pacchetto `JadeServerKit`, collegamento da Account;
  - Ricerca: "Cerca online" (pulsante grande se non ci sono risultati, ultima riga della lista se ce ne sono) → risultati MusicBrainz con "Richiedi", "In libreria", "Richiesto";
  - Libreria: le righe diventano 6 riquadri come in Home (Playlist, Brani piaciuti, Artisti, Album, Scaricati, Richieste) con numero giallo sulle richieste da controllare; senza Jade-Server il sesto riquadro è "Casuale", così restano pari;
  - Richieste: Da controllare, In corso (con "Scegli"), Storico (approvati e scartati, con "Riprova"); scheda di controllo con verifiche, ascolto, "Va bene, tienilo" e "Non va bene…".
- 1.1: pagina web di configurazione guidata, lista Desiderati.
- Più avanti: AcoustID, singoli brani, analisi audio e consigli.
