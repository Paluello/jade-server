# Download robusti e coda con priorità: design

Data: 9 dic 2026. Studio completo, approvato da Mattia il 9 dic con commenti: https://claude.ai/artifact/FbNKoBEHDz39gX9MkTwQng

## Perché

Gli album restavano per ore su "Aspetto che chi lo condivide inizi a mandarlo". Il server non distingueva
coda remota, utente offline e rifiuto; aspettava 6 ore prima di cambiare copia; nel frattempo occupava uno
dei 2 posti; il punteggio ignorava quasi la disponibilità. L'app offriva solo Annulla e Riprova.

## Decisioni di Mattia (9 dic)

- "Metti in cima" = diventa il prossimo. "Scarica adesso" è un pulsante separato che prende il posto
  all'album più lento (passo 2).
- Cambio utente se il download non parte dopo **30 minuti** senza che la posizione in coda scenda.
- Discografia in ordine **dal più vecchio** (passo 2).
- Tre passi: (1) server robusto e app che spiega cosa succede, (2) pausa, ordine e gruppi,
  (3) cerca di nuovo con parametri e cambia edizione.

## Passo 1 (questo lavoro)

Obiettivi:
- Riconoscere ogni stato di slskd: in coda remota (con posizione), offline, rifiutato (con motivo),
  errore, fermo, trasferimento perso, servizio giù.
- Reagire da soli: offline/rifiuto → copia successiva subito; coda remota ferma 30 min → copia successiva;
  trasferimento fermo 10 min → riprova il file una volta, poi copia successiva; errore su un file → riprova
  una volta; trasferimento sparito → rimetti in coda una volta.
- Ricordare per 30 giorni chi rifiuta o non manda; punteggio che pesa posto libero, coda e storia.
- Fino a 10 copie provate; seconda ricerca con testo semplificato se la prima è vuota.
- Copie finite o ricerca vuota → "Serve te" (stato `needs_pick` con `errorCode`), non "Non riuscito".
- Un album in attesa nella coda di un altro non occupa un posto attivo: 2 attivi + fino a 4 in attesa.
- Servizio giù (slskd irraggiungibile o non collegato a Soulseek): la richiesta aspetta senza consumare
  tempo dei timer; `GET /status` per la barra nell'app.
- Storia di ogni richiesta (`events`), tutte le copie con il loro stato (`copies`), stato di attesa (`wait`).
- "Cambia copia" anche durante il download; "Cerca di nuovo" anche in "Serve te".
- L'app 1.5.x continua a funzionare (solo campi in più; stati invariati).

Non obiettivi del passo 1: pausa, ordine, gruppi, "Scarica adesso" (passo 2); ricerca con parametri,
cambio edizione (passo 3); completare brani mancanti da un'altra copia.

## Approcci considerati

1. Solo timeout più corti: semplice, ma continua a non sapere perché e non insegna niente. Scartato.
2. **Classificare lo stato di ogni trasferimento slskd e reagire per tipo** (scelto): pochi cambi al modello,
   un modulo puro testabile (`transfers.py`), il worker resta a passi.
3. Usare i "batch" di slskd e la sua coda: lega Jade a una versione recente di slskd. Scartato per ora.
