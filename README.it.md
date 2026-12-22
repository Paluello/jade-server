# Jade-Server

[English](README.md) · **Italiano**

Il server facoltativo di [Jade](https://github.com/Paluello/jade-ios), l'app musicale per Jellyfin.

Dall'app cerchi un album nel catalogo di [MusicBrainz](https://musicbrainz.org) e lo richiedi. Jade-Server cerca una copia nelle sorgenti che hai configurato, la controlla brano per brano, scrive tag e copertina e la mette nella cartella che Jellyfin legge. Quando arriva, l'album resta "da controllare" finché non dici che va bene: se è sbagliato lo scarti, finisce in un cestino e il server prova un'altra copia.

Le sorgenti sono due, e decidi tu quali usare:

- **Cartella di importazione:** ci metti gli album che hai già (comprati in digitale, rippati dai tuoi CD) e Jade-Server li riconosce, li ordina e li tagga. Viene sempre guardata per prima.
- **Soulseek**, tramite [slskd](https://github.com/slskd/slskd), facoltativa. Leggi prima [Uso responsabile](#uso-responsabile).

L'app funziona benissimo anche senza: Jade-Server aggiunge solo la ricerca online e le richieste.

## Cosa fa

- Accesso con il tuo account Jellyfin: famiglia e amici entrano con il loro, e ognuno vede le sue richieste.
- Ricerca nel catalogo MusicBrainz (artisti, album, edizioni).
- Ricerca nelle sorgenti con un punteggio per ogni copia trovata: numero di brani, durate, formato preferito, velocità. Se la copia migliore è chiaramente giusta parte da sola, altrimenti scegli tu dall'app.
- Verifica dei file, tag MusicBrainz, copertina, nomi ordinati: `Artista/Album (Anno)/NN - Titolo.ext`.
- Coda che sopravvive ai riavvii, aggiornamenti in tempo reale verso l'app.
- Testi: trova quelli che mancano su LRCLIB e si accorge da solo di quelli sbagliati (vedi [Testi](#testi)).
- Mix fatti per ognuno: quello di oggi che cambia con l'ora, uno per ogni lato dei tuoi gusti, il mix della settimana, "In ripetizione", i più ascoltati per genere e mix creati su richiesta da un umore (vedi [Mix](#mix)).
- Suggerimenti dalla tua libreria, per ognuno: "Per te", "Riscopri" e radio da un brano, un album o un artista. Ogni suggerimento dice perché (vedi [Suggerimenti](#suggerimenti)).

## Installazione

Serve una macchina sempre accesa con Docker, la stessa dove gira Jellyfin, così Jade-Server scrive direttamente nella cartella della musica.

Si cambia una riga in un file. Tutto il resto te lo chiede il browser.

1. **Prendi il file.** Copia [install/docker-compose.yml](install/docker-compose.yml) e incollalo come nuovo progetto nel pannello del NAS o di Docker (Container Manager di Synology, Docker di UGREEN, Portainer, Dockge). Nella riga segnata con `<<<` metti la cartella della tua musica, la stessa che legge Jellyfin. Poi avvialo.
2. **Apri `http://<server>:8484`** nel browser, dal computer o dal telefono. La pagina trova Jellyfin, crea la chiave API quando accedi, controlla che la cartella della musica sia quella giusta e ti chiede da dove possono arrivare i nuovi album.
3. **Abbina il telefono** con il QR che compare alla fine.

![La pagina di configurazione: Jellyfin trovato, una cartella sbagliata spiegata, le sorgenti dei nuovi album, il QR](docs/images/setup.webp)

Da terminale, il primo passo è:

```sh
mkdir jade-server && cd jade-server
curl -O https://raw.githubusercontent.com/Paluello/jade-server/main/install/docker-compose.yml
nano docker-compose.yml        # la riga segnata con <<<
docker compose up -d
```

- **Fallo subito dopo l'avvio:** finché il server non è configurato, chiunque sia nella tua rete può aprire la pagina. Dopo, chiede un amministratore di Jellyfin.
- **Cartella di importazione (facoltativa):** una cartella dove metti gli album che hai già, uno per cartella. Togli il `#` dalla riga `:/import` e mettici la tua. Quando un album combacia viene spostato in libreria, quindi la cartella si svuota da sola.
- **Soulseek (facoltativo):** spento finché non lo accendi nella pagina. Niente di tuo viene condiviso, a meno che tu non attivi le due righe della condivisione nel file.
- **Se cambi idea:** apri `http://<server>:8484/setup`. Se Jellyfin si è spostato e non riesci più ad accedere: `docker exec jade-server jade-server setup`, poi riavvia il container.
- **Aggiornare:** scarica la nuova immagine dal pannello, oppure `docker compose pull && docker compose up -d`.
- **Backup:** `docker cp jade-server:/data ./jade-backup`. Dentro c'è tutto quello che Jade-Server sa (impostazioni, database, chiave dei token, identità del ponte, cestino).

### Con un file .env

L'altro modo, per chi preferisce tenere tutte le impostazioni in un file o costruire l'immagine dal codice. I server installati così continuano a funzionare come prima, e la pagina di configurazione non ci cambia niente.

```sh
git clone https://github.com/Paluello/jade-server.git
cd jade-server
cp .env.example .env
nano .env                      # cartella musica, Jellyfin, sorgenti
mkdir -p data/jade data/slskd/downloads data/import data/shared
docker compose up -d --build
```

Poi:

1. **Chiave API di Jellyfin:** nel pannello di Jellyfin, *Dashboard › Chiavi API › +*, chiamala "Jade-Server" e incollala in `JADE_JELLYFIN_API_KEY`. Serve per aggiornare la libreria quando arriva un album.
2. **Cartella di importazione:** di default è `data/import`; per usarne un'altra metti `IMPORT_DIR` nel `.env`. Un album per cartella. Quando un album combacia viene spostato in libreria, quindi la cartella si svuota da sola.
3. **slskd (facoltativo):** il compose lo avvia già, con il tuo account Soulseek e la stessa chiave `JADE_SLSKD_API_KEY`. La sua pagina è su `http://<server>:5030`. Di default condivide una cartella vuota (`data/shared`), quindi niente; per condividere altro metti `SHARE_DIR` nel `.env`. Se non vuoi usarlo, metti `JADE_SLSKD_ENABLED=false`.
4. **Nell'app Jade:** *Account › Jade-Server*, indirizzo `http://<server>:8484`, e accedi con il tuo utente Jellyfin.

Controllo veloce: `curl http://<server>:8484/api/v1/health` deve rispondere con `"jellyfin": "ok"` e l'elenco delle sorgenti, ognuna con `"ok": true`.

### Se slskd ce l'hai già

Usa `docker-compose.existing-slskd.yml`, che avvia solo Jade-Server. Nel `.env` metti anche `SLSKD_DOWNLOADS_DIR` (la cartella dove il tuo slskd scarica, quella montata come `/downloads`), `JADE_SLSKD_URL` (l'indirizzo della sua pagina web) e in `JADE_SLSKD_API_KEY` una chiave API di slskd (nel suo `slskd.yml`, sotto `web.authentication.api_keys`).

```sh
docker compose -f docker-compose.existing-slskd.yml up -d --build
```

### Variabili

I nomi con `JADE_` funzionano anche sotto `environment:` in `install/docker-compose.yml`, e vincono sulla pagina di configurazione. Gli altri valgono solo per il file `.env`.

| Variabile | Cosa è |
|---|---|
| `MUSIC_DIR` | La cartella della musica sul server, la stessa di Jellyfin |
| `PUID`, `PGID` | Utente e gruppo proprietari della cartella musica (`id` per vederli) |
| `JADE_JELLYFIN_URL` | Indirizzo di Jellyfin visto dal container |
| `JADE_JELLYFIN_API_KEY` | Chiave API di Jellyfin |
| `IMPORT_DIR` | Cartella di importazione sul server (di default `./data/import`) |
| `JADE_SLSKD_ENABLED` | `false` per non usare Soulseek (di default `true`) |
| `SHARE_DIR` | Cartella che slskd condivide, in sola lettura (di default `./data/shared`, vuota) |
| `SOULSEEK_USERNAME`, `SOULSEEK_PASSWORD` | Account Soulseek, se lo usi |
| `JADE_SLSKD_API_KEY` | Una stringa casuale lunga, condivisa tra Jade-Server e slskd |
| `JADE_PREFERRED_FORMATS` | Formati in ordine di preferenza (`flac,mp3-320`) |

Altre, facoltative: `JADE_MAX_ACTIVE_REQUESTS` (richieste lavorate insieme, 2), `JADE_TRASH_DAYS` (giorni nel cestino, 30), `JADE_SEARCH_TIMEOUT_SECONDS` (90), `JADE_MAX_WAITING_REQUESTS` (album che aspettano insieme nella coda di altri utenti, 4), `JADE_REMOTE_QUEUE_MINUTES` (dopo quanti minuti di coda ferma si passa a un'altra copia, 30), `JADE_STALL_MINUTES` (dopo quanti minuti un download fermo viene richiesto, 10), `JADE_MAX_CANDIDATES_PER_REQUEST` (copie provate al massimo, 10), `JADE_PEER_MEMORY_DAYS` (giorni in cui chi rifiuta resta in fondo, 30), `JADE_LIBRARY_INTERVAL_HOURS` (ogni quante ore rilegge la libreria per i suggerimenti, 6), `JADE_LISTENBRAINZ_ENABLED` (`false` per non chiedere artisti simili a ListenBrainz), `JADE_LISTENBRAINZ_LABS_URL` (la classifica degli artisti simili; vuoto per usare solo la radio di ListenBrainz), `JADE_LYRICS_ENABLED` (`false` per non toccare i testi), `JADE_LYRICS_PAUSE_SECONDS` (pausa tra due brani chiesti a LRCLIB, 1), `JADE_LYRICS_INTERVAL_HOURS` (ogni quante ore cerca brani da controllare, 1).

### Aggiornare e fare il backup di un'installazione con .env

```sh
git pull && docker compose up -d --build
```

Tutto lo stato di Jade-Server sta in `data/jade` (database, chiave dei token, cestino): è l'unica cartella da salvare.

## Come lavora una richiesta

`in coda → ricerca nelle sorgenti → (scegli tu | download) → verifica → tag e archiviazione → aggiornamento Jellyfin → da controllare → approvato | scartato`

### Quando un download non parte

Su Soulseek chi condivide può metterti in coda, essere offline o rifiutare (spesso perché tu non condividi niente). Jade-Server se ne accorge e cambia copia da solo:

| Cosa succede | Cosa fa Jade-Server |
|---|---|
| L'utente è offline o non accetta la richiesta | Passa subito alla copia successiva |
| L'utente rifiuta i file | Passa subito alla copia successiva e mette quell'utente in fondo per 30 giorni |
| I file restano nella sua coda | Aspetta. Se dopo 30 minuti non sono partiti e la posizione non scende, passa alla copia successiva |
| Un file dà errore | Lo chiede di nuovo una volta, poi cambia copia |
| Il download si ferma a metà | Dopo 10 minuti fermo lo chiede di nuovo una volta, poi cambia copia |
| slskd dimentica il download (riavvio) | Lo chiede di nuovo una volta, poi cambia copia |
| slskd non risponde o non è collegato a Soulseek | Le richieste aspettano senza consumare tempo, e ripartono quando torna |

Prova fino a 10 copie, preferendo chi ha un posto libero e poca coda. Se una ricerca non trova niente ne fa una seconda con meno parole (senza "Deluxe Edition", "Remastered" e simili). Quando non ha più idee la richiesta passa a **Scegli tu**, con tutte le copie trovate e il motivo per cui ognuna è stata lasciata: puoi sceglierne una o cercare di nuovo. Una copia si può cambiare anche durante il download. Ogni richiesta ha la sua storia (`events`) e `GET /api/v1/status` dice se Soulseek, Jellyfin e il disco funzionano.

Un album che aspetta nella coda di un altro utente non occupa uno dei posti attivi: ne lavorano 2 alla volta, più fino a 4 in attesa.

- I file vengono preparati in `MUSIC_DIR/.jade-tmp` e spostati nella libreria con un'unica rinomina, quindi Jellyfin non vede mai un album a metà.
- **Niente doppioni.** Prima di accettare una richiesta, e di nuovo prima di cercare, Jade-Server guarda se l'album c'è già: per ID MusicBrainz, poi per nome (senza badare ad accenti, maiuscole, "The", "Remastered 2011", "Deluxe Edition"), poi tra le cartelle della musica. Se c'è, non scarica niente. Dall'app puoi chiederlo comunque ("Richiedi comunque"), per esempio per un'altra edizione.
- Una cartella già presente in libreria non viene mai sovrascritta.
- Un album scartato va in `data/jade/trash` per 30 giorni, poi viene cancellato.
- Jade-Server non cancella mai niente nella cartella della musica. Sposta nel cestino solo un album che lui stesso ha aggiunto e che tu hai scartato, o le copie doppie che scegli tu nel Controllo libreria.

## Controllo libreria

`GET /api/v1/library/checkup` (solo amministratori Jellyfin; in Jade: Account > Jade-Server > Controllo libreria) cerca:

- **album doppi**: lo stesso album in più cartelle, con brani, formato e dimensione di ogni copia e quella consigliata da tenere (più brani, poi senza perdita, poi più grande);
- **album rovinati**: album arrivati da Jade-Server a cui mancano brani, o la cui cartella non c'è più;
- **richieste ferme** da più di un giorno.

Per i doppi scegli tu quali copie togliere. Vanno nel cestino di Jade-Server (`data/jade/trash`) per 30 giorni e si possono rimettere a posto dall'app; una copia di ogni album resta sempre. Il controllo usa l'indice della libreria: dopo l'aggiornamento serve un giro dell'indice (ogni 6 ore, o subito dall'app) perché conosca le cartelle.

## Mix

I mix sono playlist che il server prepara per ogni persona. Ognuno ha un nome, una riga che dice cosa contiene, un umore e resta uguale fino alla scadenza: riaprendolo trovi gli stessi brani.

| Mix | Cosa contiene | Si rinnova |
| --- | --- | --- |
| Mix di oggi | Quello che ascolti di solito a quest'ora, con un umore | Mattina, pomeriggio, sera, notte |
| Mix dei tuoi gusti | Uno per ogni famiglia di generi che ascolti (da 2 a 6) | Ogni giorno |
| Mix della settimana | Brani che hai e non hai quasi mai ascoltato, vicini ai tuoi gusti | Lunedì |
| In ripetizione | I più ascoltati degli ultimi 30 giorni | Ogni giorno |
| Riscopri | Amati e non sentiti da mesi | Ogni 5 giorni |
| I tuoi più ascoltati | La tua classifica per genere | Lunedì |
| Creati da te | Umore, punto di partenza (genere, artista, più ascoltati) e durata | Restano una settimana |

**Come sceglie.** Per i brani che conosci conta quanto li ascolti: un brano finito vale, uno saltato dopo pochi secondi vale mezzo salto, uno che sei andato a cercare vale più di uno capitato in un mix. Per quelli che non conosci cerca un motivo: viene ascoltato insieme a un brano che ami (ListenBrainz), è di un artista vicino ai tuoi, suona come un brano che ami, l'hai ascoltato più volte subito prima o dopo un brano che ami, è un brano mai sentito di un artista che ami; tra i brani di un artista preferisce i più noti. Poi equilibra (una quota di brani nuovi, pochi brani per artista, nessun genere che si prende tutto) e ricorda cosa ha già proposto: un brano proposto e mai ascoltato pesa meno. Ogni mix apre con un brano che ami e non mette mai due volte di fila lo stesso artista.

**Umori.** Cinque: calmo, energia, concentrazione, malinconia, festa. Vengono dai generi e dai tag e, per i brani già analizzati, dal suono: orientano un mix, non sono un'etichetta sicura.

**Il suono dei brani.** Jade-Server analizza i file audio sulla tua macchina: li legge con FFmpeg (tramite [PyAV](https://pyav.org)) e per ogni brano calcola 16 numeri (tempo, volume e dinamica, brillantezza, rumore, quali note suonano insieme). Da lì sa quanto un brano è intenso rispetto al resto della libreria, quali brani suonano simili (anche di generi diversi) e come ordinare un mix perché l'intensità salga e scenda senza salti. Il suono dice quanto un brano è intenso, non se è allegro o triste: la malinconia viene ancora dai tag. L'analisi parte dai brani più ascoltati, usa un solo processo a bassa priorità (circa 150 MB di memoria), fa una pausa ogni 20 brani e riprende da dove era rimasta; i mix funzionano da subito e migliorano man mano. `GET /api/v1/library/sound` dice a che punto è. Si spegne con `JADE_SOUND_ENABLED=false`; `JADE_SOUND_BATCH` (20), `JADE_SOUND_PAUSE_SECONDS` (5) e `JADE_SOUND_INTERVAL_MINUTES` (30) regolano il ritmo.

**Indirizzi.** `GET /api/v1/mixes` (elenco nell'ordine della Home, il primo è quello di oggi; `lang=it|en`, `tzOffset` in minuti o `tz`), `GET /api/v1/mixes/{id}` (i brani, ognuno con il suo perché), `POST /api/v1/mixes/{id}/refresh` ("Altri brani"), `POST /api/v1/mixes` (`mood`, `seed`, `minutes`), `DELETE /api/v1/mixes/{id}`, `GET /api/v1/mixes/options`. `POST /api/v1/plays` accetta `context` (`mix:<id>`, `album:<id>`, `playlist:<id>`, `radio:<id>`, `shuffle`, `search`).

**Cosa esce dal server.** Verso ListenBrainz vanno identificativi MusicBrainz di brani e artisti, per chiedere popolarità, tag e brani simili, e titolo e artista dei brani di cui non si conosce la registrazione, per trovarla. Mai chi ascolta cosa. L'identificativo scritto nei file spesso è quello della traccia su un disco e non della registrazione: Jade-Server lo usa solo se ListenBrainz lo conosce, altrimenti cerca il brano per titolo e artista e lo prende solo se coincidono tutti e due (un brano al secondo, una volta sola; `GET /api/v1/library/health` dice quanti ne ha riconosciuti). I brani simili vengono da un servizio sperimentale di ListenBrainz: se cambia, i mix continuano con gli artisti simili; il nome dell'algoritmo si imposta con `JADE_LISTENBRAINZ_RECORDINGS_ALGORITHM`. `JADE_TIMEZONE` (di base `Europe/Rome`) serve quando l'app non dice il suo fuso.

## Suggerimenti

Jade-Server impara dai tuoi ascolti (quelli che l'app manda e i contatori di Jellyfin) e dai dati aperti di [MusicBrainz](https://musicbrainz.org) e [ListenBrainz](https://listenbrainz.org).

- **Per te**: un mix al giorno, con brani che ami e che non senti da un paio di settimane, e brani di artisti vicini che conosci poco.
- **Riscopri**: brani amati (cuore o tanti ascolti) che non senti da almeno tre mesi.
- **Radio**: parte da un brano, un album o un artista e passa agli artisti più vicini.
- Artisti vicini vuol dire: ascoltati insieme da altre persone (ListenBrainz), collegati su MusicBrainz (membri, collaborazioni) o con tag e generi in comune.
- I brani saltati due volte non tornano (un brano lasciato nei primi 10 secondi conta mezzo salto), e dall'app puoi dire "Non mi interessa" a un brano, un album o un artista.

**Privacy.** La cronologia d'ascolto non lascia mai il server. Ogni 6 ore Jade-Server legge la libreria da Jellyfin e chiede a MusicBrainz e ListenBrainz informazioni sugli artisti, mandando l'identificativo MusicBrainz dell'artista e, per riconoscere i brani, titolo e artista. Con `JADE_LISTENBRAINZ_ENABLED=false` non contatta nemmeno ListenBrainz.

I collegamenti funzionano con i brani che hanno gli ID MusicBrainz nei tag (gli album arrivati da Jade-Server li hanno; per gli altri c'è [Picard](https://picard.musicbrainz.org)). Senza ID restano i generi di Jellyfin. `GET /api/v1/library/health` dice quanta parte della libreria è collegata.

## Testi

Jade-Server tiene in ordine i testi delle canzoni, in sottofondo, un brano al secondo, partendo dai più ascoltati. Per ogni brano chiede a [LRCLIB](https://lrclib.net), un archivio libero di testi, il testo di quel brano preciso: stesso titolo, stesso artista e durata uguale entro 2 secondi.

- **Testo mancante:** lo dà a Jellyfin (sincronizzato se c'è, altrimenti semplice). Jellyfin lo salva accanto al brano o nella sua cartella dei metadati, come è impostata la libreria.
- **Testo sbagliato:** se ha righe dopo la fine del brano, se il file del testo dice un altro titolo, un altro artista o un'altra durata, o se le parole non c'entrano con la versione giusta, lo sostituisce con quello di LRCLIB.
- **Testo dubbio:** se non c'è niente di meglio lo lascia, ma lo segna, e l'app mostra un avviso sopra il testo.
- **Testo semplice** quando LRCLIB ha le stesse parole sincronizzate: lo sostituisce con quello sincronizzato.
- **Senza segnalare niente a mano:** se l'app vede che un testo viene aperto e chiuso subito, lo dice al server. Quando succede con due persone, o in tre giorni diversi, il server riguarda il brano.

Ci pensa anche il plugin LrcLib di Jellyfin, se l'hai: Jade-Server lavora sopra, controlla anche i testi che ha messo il plugin e non sovrascrive mai un testo giusto. Un testo scritto dentro i tag del file non si può togliere: se è sbagliato resta segnato come dubbio.

A LRCLIB arrivano solo titolo, artista, album e durata del brano. `GET /api/v1/lyrics/summary` (solo amministratori) dice quanti testi ha aggiunto, sistemato o segnato come dubbi, con l'elenco dei dubbi.

## Fuori casa

Jade-Server fa anche da ponte: fuori casa l'app raggiunge lui e Jellyfin attraverso [iroh](https://iroh.computer), senza aprire porte sul router, senza VPN e senza un dominio. Non c'è niente da configurare.

- **Abbinare un telefono:** a casa Jade trova Jade-Server da sola e propone "Abbina" (usa l'accesso Jellyfin che hai già). Se non lo trova, apri dal computer `http://<server>:8484/pair`: c'è un QR da inquadrare e un codice da copiare, validi 10 minuti e per un solo telefono. Da lì in poi l'app parla con Jade-Server solo tramite iroh, a casa e fuori, anche se cambia l'indirizzo del NAS.
- **Fuori casa:** se Jellyfin non risponde, l'app passa da sola dal ponte (oppure sempre, se lo scegli in Impostazioni › Connessione). I dispositivi si collegano direttamente quando le reti lo permettono, altrimenti passano dai relay gratuiti di iroh, che vedono solo dati cifrati. Jellyfin chiede comunque il suo accesso.
- **Ascolta insieme:** chi ospita una stanza fuori casa può far sentire tutta la libreria, non solo i brani scaricati.
- L'identità del ponte resta in `data/jade/bridge.json`: cancellarlo cambia indirizzo e chiave, e l'app va ricollegata a casa. Si spegne con `JADE_BRIDGE_ENABLED=false`; `JADE_BRIDGE_RELAY` indica un relay tuo al posto di quelli di iroh. `GET /api/v1/health` dice se il ponte è `online`.

## Uso responsabile

Jade-Server è uno strumento per ordinare la **tua** musica. Il progetto non ospita, non indicizza e non distribuisce musica, e non ha nessun accordo con Soulseek o con le case discografiche.

- Richiedi, scarica e condividi solo musica che hai il diritto di avere: album che hai comprato, musica con licenza libera, registrazioni di artisti che la distribuiscono gratis.
- Su Soulseek si trova anche materiale protetto da diritto d'autore. Scaricarlo senza permesso è illegale in molti paesi, Italia compresa, e **condividerlo è ancora più grave**. Per questo il compose non condivide niente: se vuoi condividere, scegli tu con `SHARE_DIR` una cartella con file che puoi condividere.
- Chi installa e usa Jade-Server è responsabile di quello che ci passa.

Fino alla versione precedente il compose condivideva la cartella musica. Per tenere tutto com'era metti `SHARE_DIR` uguale a `MUSIC_DIR` nel `.env`, sapendo cosa condividi.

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

AGPL-3.0. Il codice è stato scritto da Claude (Anthropic) su indicazione di Mattia Paluello, che decide cosa deve fare, sceglie tra le proposte e lo prova ogni giorno sul server di casa. Le idee su punteggio e verifica delle copie si ispirano a DroppedNeedle, ma nessuna riga di codice viene da lì.
