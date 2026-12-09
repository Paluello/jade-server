# Download robusti (passo 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Jade-Server riconosce perché un download non parte e reagisce da solo; l'app mostra cosa succede e permette di cambiare copia in ogni momento.

**Architecture:** Un modulo puro `transfers.py` classifica i trasferimenti di slskd; il worker usa la classificazione per decidere (aspetta, riprova un file, cambia copia). Nuove tabelle `request_events` e `peers`; nuovi campi `wait_*` sulla richiesta. L'app legge `wait`, `copies`, `events` e `GET /status`.

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy async, Alembic, pytest (server); Swift/SwiftUI, JadeServerKit (app).

**Spec:** `docs/superpowers/specs/2026-12-09-download-robusti-design.md`

## Global Constraints

- Coda remota: cambio copia dopo `remote_queue_minutes = 30` dall'ultimo miglioramento (accodato o posizione scesa).
- Trasferimento fermo: `stall_minutes = 10` senza byte nuovi → riprova il file una volta, poi copia successiva.
- `max_candidates_per_request = 10`, `max_active_requests = 2`, `max_waiting_requests = 4`, `peer_memory_days = 30`.
- Stati invariati (compatibilità app 1.5.x): "Serve te" = `needs_pick` + `errorCode` (`no_results`, `copies_exhausted`).
- `candidates` nel JSON resta "solo copie nuove"; tutte le copie vanno in `copies`.
- Testi dell'app in italiano, semplici. Versioni: server 1.3.0, app 1.6.0.

## Review Focus

1. slskd riavviato a metà download (trasferimenti spariti) → rimette in coda una volta, poi cambia copia, mai attesa infinita.
2. slskd giù per ore → nessuna copia bruciata per timeout; riparte quando torna.
3. Copia scelta a mano durante il download → i trasferimenti vecchi vengono annullati e quella copia non torna scelta da sola.
4. Posizione in coda che scende lentamente → il timer di 30 minuti riparte a ogni discesa.
5. Utente che rifiuta → alla richiesta successiva (anche di un altro album) finisce in fondo e non parte da solo per primo.

---

### Task 1: Config, modello, migrazione 0007

**Files:** Modify `src/jade_server/config.py`, `src/jade_server/models.py`; Create `src/jade_server/migrations/versions/0007_download_waits.py`; Test `tests/test_api.py` (migrazione già provata dall'avvio app nei test).

- Settings: aggiungi `remote_queue_minutes: int = 30`, `stall_minutes: int = 10`, `max_waiting_requests: int = 4`, `peer_memory_days: int = 30`; `max_candidates_per_request = 10`; togli `download_stall_hours`.
- `Request`: `wait_kind: str | None` (`remote_queue`, `slot`, `service`, `starting`), `wait_detail: dict | None` (`username`, `place`, `bestPlace`, `reason`), `wait_since: datetime | None`, `give_up_at: datetime | None`, `enqueued_at: datetime | None`, `bytes_done: int = 0`, `file_retries: dict | None`, `requeues: int = 0`, `search_round: int = 0`. Relazione `events` (ordinata per id).
- `Candidate`: `problem: str | None` (codice dell'ultimo errore), `problem_detail: str | None`.
- Nuove tabelle: `RequestEvent(id, request_id FK cascade, at, kind, data JSON)`; `Peer(username PK, rejected int, unresponsive int, last_problem_at, last_reason, last_success_at)`.
- Commit: `Download: campi di attesa, storia e utenti Soulseek (migrazione 0007)`.

### Task 2: Classificare i trasferimenti di slskd

**Files:** Create `src/jade_server/transfers.py`; Modify `src/jade_server/clients/slskd.py`; Test `tests/test_transfers.py`, `tests/test_clients.py`.

**Produces:**
- `class Kind(StrEnum)`: `REQUESTED, QUEUED_REMOTE, QUEUED_LOCAL, INITIALIZING, IN_PROGRESS, SUCCEEDED, REJECTED, CANCELLED, TIMED_OUT, ERRORED, ABORTED, MISSING`.
- `@dataclass FileStatus(filename, kind, place: int|None, bytes: int, reason: str|None, transfer_id: str|None)`.
- `classify(state: str, exception: str|None) -> Kind` (stato slskd tipo `"Queued, Remotely"`, `"Completed, Rejected"`).
- `statuses(wanted: list[str], transfers: list[dict]) -> list[FileStatus]` (filename assente = `MISSING`).
- `SlskdClient.enqueue(...) -> list[str]` filenames falliti (dal campo `failed`/`Failed` della risposta 201); HTTP 500 → `PeerUnavailable(message)` (sottoclasse di `Exception`, non di `SlskdError`); trasporto/401/429/503 → `SlskdError`.
- `SlskdClient.server_state() -> dict` (`GET /server`: `isConnected`, `isLoggedIn`), `SlskdClient.place_in_queue(username, id) -> int|None` (`GET /transfers/downloads/{u}/{id}/position`, errori → None), `SlskdClient.enqueue_one` non serve: si riusa `enqueue` con un file.

Test: `test_classify_states` (Queued+Remotely→QUEUED_REMOTE, "Completed, Rejected"→REJECTED, "InProgress"→IN_PROGRESS, "Completed, Succeeded"→SUCCEEDED, "Completed, TimedOut"→TIMED_OUT, ""→REQUESTED), `test_statuses_marks_missing`, `test_enqueue_500_is_peer_unavailable`, `test_enqueue_returns_failed_files`.

### Task 3: Storia e memoria degli utenti

**Files:** Create `src/jade_server/history.py`; Test `tests/test_worker.py`.

**Produces:** `log(r: Request, kind: str, now: datetime, **data)` (aggiunge un `RequestEvent`); `async peer_problem(session, username, reason_kind: Literal["rejected","unresponsive"], reason: str|None, now)`; `async peer_success(session, username, now)`; `async peer_penalties(session, now, days) -> dict[str, float]` (rifiutato negli ultimi `days` → 40; ogni "non manda" → 10, massimo 30).

Eventi usati: `search_started{text, round}`, `search_done{found, auto}`, `copy_chosen{username, source, byYou}`, `waiting_queue{username, place}`, `download_started{username}`, `file_retry{username, file}`, `copy_failed{username, code, reason}`, `service_down{service}`, `service_back{}`, `downloaded{}`, `imported{}`, `needs_you{code}`, `approved`, `rejected`, `cancelled`.

### Task 4: Punteggio sulla disponibilità

**Files:** Modify `src/jade_server/scoring.py`, `src/jade_server/worker.py` (`_scored`); Test `tests/test_scoring_naming.py`.

- `WEIGHT_FREE_SLOT = 15`, `PENALTY_QUEUE = 15` (coda/5, massimo 15). `score_responses(..., penalties: dict[str, float] = {})` sottrae la penalità; `detail["peer"] = penalità`, `detail["freeSlot"]`, `detail["queue"]`.
- Ordinamento: `(auto_ok and penalty < 40, score)` decrescente: chi ha rifiutato non parte da solo per primo.
- Test: `test_free_slot_beats_queue_for_same_copy` (due copie FLAC identiche, una con posto libero e coda 0, l'altra senza posto e coda 400 → la prima vince); `test_peer_who_rejected_goes_last`.

### Task 5: Ricerca in due giri e "Serve te"

**Files:** Modify `src/jade_server/worker.py`; Test `tests/test_worker.py`.

- `simplified_text(artist, title) -> str`: toglie parti tra parentesi `()[]` e parole `deluxe|remaster(ed)?|edition|expanded|anniversary`; se uguale al primo testo, usa solo il titolo semplificato.
- Ricerca senza copie al giro 1 → giro 2 con `simplified_text`; vuota anche il giro 2 → `needs_pick`, `error_code="no_results"`.
- `_candidate_failed`: copia successiva automatica se `attempts < max` e ci sono copie `auto_ok` non penalizzate; altrimenti `needs_pick` con `error_code` uguale all'ultimo errore se restano copie nuove, oppure `"copies_exhausted"` se non ne restano. Mai `failed` per copie finite.
- `retry` ammesso anche in `needs_pick`. `pick` ammesso in `downloading` (annulla i trasferimenti della copia attuale, la segna `failed` con `problem="changed_by_you"`) e su copie con stato `failed` (non `rejected`).
- Test: `test_empty_search_tries_simplified_text`, `test_no_copies_left_needs_you_not_failed`, `test_pick_while_downloading_switches_copy`, `test_retry_from_needs_pick` (aggiornare `test_no_results_fails_and_retry_searches_again`).

### Task 6: Download che capisce cosa succede

**Files:** Modify `src/jade_server/worker.py` (`step_downloading`, `tick`, `_choose`); Test `tests/test_worker.py`; Modify `tests/conftest.py` (FakeSlskd: `offline`, `failed_files`, `place`, `bytes`, `server` state).

Regole (ogni tick su una richiesta in `downloading` da Soulseek):
1. Non accodato: `enqueue`. `PeerUnavailable` → copia fallita `peer_offline` + `peer_problem(unresponsive)`. File rifiutati in risposta → `peer_refused`. Ok → `enqueued_at = last_progress_at = now`, `give_up_at = now + 30 min`, `wait_kind="remote_queue"`.
2. `statuses()`: qualunque `REJECTED` → copia fallita `peer_rejected` (motivo = exception) + `peer_problem(rejected)`.
3. `ERRORED/TIMED_OUT/ABORTED/CANCELLED` su un file: se `file_retries[file] < 1` → annulla e rimetti in coda quel file, `log file_retry`; altrimenti copia fallita `download_failed`.
4. Tutti `MISSING`: se `requeues < 1` → rimetti in coda tutto (`requeues += 1`); altrimenti `download_lost`.
5. Tutti `SUCCEEDED` → `verifying`, `peer_success`, pulisci `wait_*`.
6. Nessun byte e nessun file partito: `wait_kind="remote_queue"`, `place` = minimo `PlaceInQueue` noto (chiedi `place_in_queue` al più ogni 5 minuti per il primo file); se `place < bestPlace` → `bestPlace = place`, `give_up_at = now + 30 min`. `now > give_up_at` → copia fallita `peer_queue_too_long` + `peer_problem(unresponsive)`.
7. Partito: `wait_kind=None`; `bytes_done` aumenta → `last_progress_at = now`; fermo da 10 min → annulla e rimetti in coda i file `IN_PROGRESS` una volta (`file_retries`), poi copia fallita `download_stalled`.

Posti: in `tick`, `active` = richieste in `BUSY` con `wait_kind != "remote_queue"`; `waiting` = quelle in coda remota. Una `queued` parte solo se `active < max_active_requests` e `active + waiting < max_active_requests + max_waiting_requests`.

Test: `test_offline_peer_moves_to_next_copy`, `test_rejection_moves_on_and_remembers_peer`, `test_remote_queue_gives_up_after_30_minutes`, `test_queue_place_going_down_extends_wait`, `test_errored_file_is_retried_once`, `test_lost_transfers_requeued_once`, `test_stalled_transfer_retried_then_switched`, `test_waiting_request_frees_active_slot`.

### Task 7: Servizi giù e `GET /status`

**Files:** Modify `src/jade_server/worker.py` (`tick`), `src/jade_server/routes/requests.py` o nuovo `routes/status.py`, `src/jade_server/app.py`; Test `tests/test_api.py`, `tests/test_worker.py`.

- All'inizio di `tick`, se Soulseek è attivo: `server_state()`; slskd irraggiungibile o `isLoggedIn` falso → `soulseek_down = True`. Le richieste Soulseek in `searching`/`downloading` non avanzano: `wait_kind="service"`, `wait_detail={"service": "slskd"|"soulseek"}`, e `give_up_at`/`last_progress_at` vengono spostati in avanti del tempo passato (i timer si fermano). Evento `service_down` una volta, `service_back` al ritorno.
- `SlskdError` dentro uno step = come sopra (non più il solo `step_detail`).
- `GET /status` (utente autenticato): `{"soulseek": {"enabled", "reachable", "loggedIn"}, "jellyfin": {"reachable"}, "disk": {"freeBytes"}}` (spazio libero di `music_dir` con `shutil.disk_usage`).
- Test: `test_slskd_down_freezes_timers`, `test_status_endpoint`.

### Task 8: JSON per l'app, versione, note

**Files:** Modify `src/jade_server/serialize.py`, `src/jade_server/__init__.py`, `pyproject.toml`, `docs/release-notes/`, `README.md`; Test `tests/test_api.py`.

- `request_json`: `wait = {"kind", "username", "place", "since", "giveUpAt", "service"}` o `null`; con `include_candidates`: `copies` (tutte, con `status`, `problem`, `problemDetail`, `freeSlot`, `queueLength`) ed `events` (`[{"at","kind","data"}]`, ultimi 50). `candidate_json` aggiunge `problem`, `problemDetail`, `freeSlot`, `queueLength`.
- `/requests/summary`: `needsPick` include i "Serve te".
- Versione 1.3.0, note di rilascio in italiano semplice.
- Test: `test_request_json_has_wait_copies_events`.

### Task 9: App iPhone 1.6.0 (repo jade-ios)

**Files:** Modify `Packages/JadeKit/Sources/JadeServerKit/Models.swift`, `JadeServerClient.swift`, `DemoServerTransport.swift`, `Jade/Server/RequestScreens.swift`, `Jade/Server/JadeServerModel.swift`; Test `Packages/JadeKit/Tests/JadeServerKitTests/JadeServerClientTests.swift`.

- Modelli: `RequestWait(kind, username, place, since, giveUpAt, service)`, `RequestEvent(at, kind, data)`, `RequestCandidate` + `status`, `username`, `problem`, `problemDetail`, `freeSlot`, `queueLength` (tutti opzionali); `AlbumRequest` + `wait`, `copies`, `events`; `ServerStatus`; `JadeServerClient.status()`.
- Testi: download in coda remota → "In coda da {utente} · {n}° posto" e dettaglio "Se non parte entro le HH:mm provo un'altra copia."; servizio → "Soulseek non è collegato: aspetto che torni."; `needs_pick` + `no_results` → "Nessuna copia trovata, nemmeno con una ricerca più semplice."; + `copies_exhausted` → "Ho provato {n} copie e nessuno l'ha mandata."; codici nuovi in `failureText` e per le copie (`peer_offline` "offline", `peer_rejected` "ha rifiutato", `peer_queue_too_long` "non l'ha mai mandata", `download_stalled` "si è fermato", `changed_by_you` "cambiata da te").
- Azioni: in download "Cambia copia" (apre l'elenco `copies`); in "Serve te" "Cerca di nuovo" (retry) + elenco copie; elenco copie con stato e "posto libero / N in coda".
- Sezione "Cosa è successo" con gli `events` in frasi.
- Barra in Richieste quando `status()` dice Soulseek giù.
- Demo: una richiesta in coda remota, una "Serve te" con copie provate.
- Test: decodifica di `wait`, `copies`, `events`, `status`.
- Poi chiedere a Mattia: "e per Android lo facciamo adesso?"
