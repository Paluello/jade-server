# Jade-Server

Il server facoltativo di [Jade](https://github.com/Paluello/jade-ios), l'app musicale per Jellyfin.

Dall'app cerchi un album che non hai, lo richiedi, e Jade-Server lo trova su Soulseek (tramite [slskd](https://github.com/slskd/slskd)), lo controlla, scrive i tag e la copertina presi da [MusicBrainz](https://musicbrainz.org) e lo mette nella cartella che Jellyfin legge. Quando arriva, l'album resta "da controllare" finché non dici che va bene: se è sbagliato lo scarti, finisce in un cestino e il server prova un'altra copia.

L'app funziona benissimo anche senza: Jade-Server aggiunge solo la ricerca online e le richieste.

## Cosa fa

- Accesso con il tuo account Jellyfin: famiglia e amici entrano con il loro, e ognuno vede le sue richieste.
- Ricerca nel catalogo MusicBrainz (artisti, album, edizioni).
- Ricerca su Soulseek con un punteggio per ogni copia trovata: numero di brani, durate, formato preferito, velocità. Se la copia migliore è chiaramente giusta parte da sola, altrimenti scegli tu dall'app.
- Verifica dei file, tag MusicBrainz, copertina, nomi ordinati: `Artista/Album (Anno)/NN - Titolo.ext`.
- Coda che sopravvive ai riavvii, aggiornamenti in tempo reale verso l'app.
- Raccolta degli ascolti, che resta sul tuo server (servirà per i consigli).

## Installazione

Serve una macchina sempre accesa con Docker, la stessa dove gira Jellyfin, così Jade-Server scrive direttamente nella cartella della musica.

```sh
git clone https://github.com/Paluello/jade-server.git
cd jade-server
cp .env.example .env
nano .env                      # cartella musica, Jellyfin, account Soulseek
mkdir -p data/jade data/slskd/downloads
docker compose up -d --build
```

Poi:

1. **Chiave API di Jellyfin:** nel pannello di Jellyfin, *Dashboard › Chiavi API › +*, chiamala "Jade-Server" e incollala in `JADE_JELLYFIN_API_KEY`. Serve per aggiornare la libreria quando arriva un album.
2. **slskd:** il compose lo avvia già, con il tuo account Soulseek e la stessa chiave `JADE_SLSKD_API_KEY`. La sua pagina è su `http://<server>:5030`. Per scaricare più veloce, apri la porta `50300` sul router.
3. **Nell'app Jade:** *Account › Jade-Server*, indirizzo `http://<server>:8484`, e accedi con il tuo utente Jellyfin.

Controllo veloce: `curl http://<server>:8484/api/v1/health` deve rispondere con `"jellyfin": "ok"` e `"slskd": "ok"`.

### Se slskd ce l'hai già

Usa `docker-compose.existing-slskd.yml`, che avvia solo Jade-Server. Nel `.env` metti anche `SLSKD_DOWNLOADS_DIR` (la cartella dove il tuo slskd scarica, quella montata come `/downloads`), `JADE_SLSKD_URL` (l'indirizzo della sua pagina web) e in `JADE_SLSKD_API_KEY` una chiave API di slskd (nel suo `slskd.yml`, sotto `web.authentication.api_keys`).

```sh
docker compose -f docker-compose.existing-slskd.yml up -d --build
```

### Variabili

| Variabile | Cosa è |
|---|---|
| `MUSIC_DIR` | La cartella della musica sul server, la stessa di Jellyfin |
| `PUID`, `PGID` | Utente e gruppo proprietari della cartella musica (`id` per vederli) |
| `JADE_JELLYFIN_URL` | Indirizzo di Jellyfin visto dal container |
| `JADE_JELLYFIN_API_KEY` | Chiave API di Jellyfin |
| `SOULSEEK_USERNAME`, `SOULSEEK_PASSWORD` | Account Soulseek |
| `JADE_SLSKD_API_KEY` | Una stringa casuale lunga, condivisa tra Jade-Server e slskd |
| `JADE_PREFERRED_FORMATS` | Formati in ordine di preferenza (`flac,mp3-320`) |

Altre, facoltative: `JADE_MAX_ACTIVE_REQUESTS` (richieste lavorate insieme, 2), `JADE_TRASH_DAYS` (giorni nel cestino, 30), `JADE_SEARCH_TIMEOUT_SECONDS` (90), `JADE_DOWNLOAD_STALL_HOURS` (6).

### Aggiornare e fare il backup

```sh
git pull && docker compose up -d --build
```

Tutto lo stato di Jade-Server sta in `data/jade` (database, chiave dei token, cestino): è l'unica cartella da salvare.

## Come lavora una richiesta

`in coda → ricerca su Soulseek → (scegli tu | download) → verifica → tag e archiviazione → aggiornamento Jellyfin → da controllare → approvato | scartato`

- I file vengono preparati in `MUSIC_DIR/.jade-tmp` e spostati nella libreria con un'unica rinomina, quindi Jellyfin non vede mai un album a metà.
- Una cartella già presente in libreria non viene mai sovrascritta.
- Un album scartato va in `data/jade/trash` per 30 giorni, poi viene cancellato.
- Jade-Server non cancella mai niente nella cartella della musica, tranne togliere un album che lui stesso ha aggiunto e che tu hai scartato (e che finisce nel cestino).

## API

Tutto sotto `/api/v1`. La documentazione interattiva è su `http://<server>:8484/docs`. Il piano con il formato delle risposte è in [docs/plan-1.0.md](docs/plan-1.0.md).

## Sviluppo

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
JADE_MUSIC_DIR=/tmp/music JADE_DATA_DIR=/tmp/jade uv run jade-server
```

## Licenza e crediti

AGPL-3.0. Il codice è stato scritto da Claude (Anthropic) su indicazione di Mattia Paluello. Le idee su punteggio e verifica delle copie si ispirano a DroppedNeedle, ma nessuna riga di codice viene da lì.
