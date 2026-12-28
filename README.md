# Daily Pulse — Tech, AI & Gaming

Una rassegna giornaliera automatica che raccoglie ogni mattina le ultime notizie su **Tech & AI** e **Gaming** da fonti italiane e internazionali, e pubblica una pagina web veloce e leggibile anche da smartphone su **GitHub Pages**.

🌐 **Pagina live:** https://acejoker93.github.io/daily-tech-gaming-digest/

## Come funziona

Tutto gira **gratis nel cloud**, senza bisogno del PC acceso:

1. **Fonti (`config/feeds.json`)** — contiene l'elenco dei feed RSS/Atom da seguire.
2. **Aggregatore (`scripts/generate_digest.py`)** — script in Python puro (zero librerie esterne) che scarica i feed in parallelo, rimuove i duplicati, ordina per data e crea la pagina HTML interattiva (`dist/index.html`) e i dati (`dist/digest.json`).
3. **Automazione (`.github/workflows/daily-digest.yml`)** — **GitHub Actions** esegue i test e rigenera/pubblica il sito ogni mattina alle **06:00 UTC** (07:00 ora solare / 08:00 ora legale in Italia).

## Funzionalità della pagina

- Filtri per categoria (**Tutti**, **Tech & AI**, **Gaming**, **Salvati ★**)
- Filtro lingua (**Tutte**, **IT**, **EN**)
- Ricerca istantanea (premi `/` da tastiera)
- Tema **Scuro / Chiaro** salvato nel browser
- Articoli preferiti salvati in locale (`localStorage`)
- Indicatore stato delle fonti per capire subito se tutti i feed rispondono

## Come personalizzare il progetto (anche da browser!)

### Aggiungere o togliere una fonte
1. Apri [`config/feeds.json`](config/feeds.json) su GitHub e clicca sull'icona della matita (**Edit**).
2. Aggiungi o rimuovi un blocco nella lista `"feeds"`:
   ```json
   {
     "name": "Nome Fonte",
     "url": "https://esempio.it/feed/",
     "category": "tech",
     "lang": "IT",
     "max_items": 8
   }
   ```
   Valori di `"category"`: `"tech"` oppure `"gaming"`.
3. Clicca **Commit changes**: GitHub Actions aggiornerà automaticamente la pagina online.

### Forzare un aggiornamento manuale
1. Vai nella scheda **Actions** di questo repository.
2. Seleziona **Aggiorna Rassegna Giornaliera** a sinistra.
3. Clicca **Run workflow** → **Run workflow**.

### Cambiare l'orario dell'aggiornamento
Modifica la riga `cron` dentro [`.github/workflows/daily-digest.yml`](.github/workflows/daily-digest.yml). Ricorda che gli orari cron di GitHub Actions sono in **UTC**:
- `0 6 * * *` → 07:00 CET / 08:00 CEST
- `30 7 * * *` → 08:30 CET / 09:30 CEST
- `0 18 * * *` → 19:00 CET / 20:00 CEST

## Esecuzione locale (opzionale)

```bash
python3 -m unittest discover -s tests -v
python3 scripts/generate_digest.py --output-dir dist
```
Poi apri `dist/index.html` nel browser.
