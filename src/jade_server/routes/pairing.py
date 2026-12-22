"""The page that pairs a phone: a QR and a code to paste, both valid for ten minutes and one phone."""

from __future__ import annotations

import html
import json

import segno
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = """<!doctype html>
<html lang="{lang}" data-step="pair">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
{refresh}<title>{title} · Jade-Server</title>
<link rel="icon" type="image/png" href="/web/icon.png">
<link rel="stylesheet" href="/web/style.css">
</head>
<body>
<header><img src="/web/icon.png" alt="" width="36" height="36"><span>Jade-Server {version}</span></header>
<main>
{body}
</main>
</body>
</html>
"""

APP_PAGE = "https://jade.paluello.me"

TEXTS = {
    "it": {
        "title": "Abbina un telefono",
        "ready": "Pronto. Ora il telefono",
        "starting": "Il collegamento per i telefoni si sta avviando. La pagina si aggiorna da sola.",
        "off": "Il ponte iroh non è attivo su questo server (JADE_BRIDGE_ENABLED). In Jade: Impostazioni › "
        "Collega Jade-Server, e scrivi l'indirizzo di questa pagina senza /pair.",
        "qr": "Codice QR per abbinare Jade",
        "how": "In Jade: Impostazioni › Collega Jade-Server › <b>Scansiona il QR</b>. Oppure inquadralo con la "
        "Fotocamera dell'iPhone, o copia il codice e incollalo nell'app.",
        "open": "Apri in Jade su questo telefono",
        "app": f'Non hai ancora Jade? <a href="{APP_PAGE}/it/#install">Installala sul telefono</a>.',
        "settings": "Cambia le impostazioni del server",
        "copy": "Copia il codice",
        "copied": "Copiato",
        "valid": "Vale 10 minuti e per un solo telefono. Ricarica la pagina per averne uno nuovo.",
    },
    "en": {
        "title": "Pair a phone",
        "ready": "Ready. Now your phone",
        "starting": "The connection for phones is starting. This page updates by itself.",
        "off": "The iroh bridge isn't running on this server (JADE_BRIDGE_ENABLED). In Jade: Settings › Connect "
        "Jade-Server, and type the address of this page without /pair.",
        "qr": "QR code to pair Jade",
        "how": "In Jade: Settings › Connect Jade-Server › <b>Scan the QR Code</b>. Or point the iPhone Camera at it, "
        "or copy the code and paste it in the app.",
        "open": "Open in Jade on this phone",
        "app": f'No Jade yet? <a href="{APP_PAGE}/#install">Install it on your phone</a>.',
        "settings": "Change the server settings",
        "copy": "Copy the code",
        "copied": "Copied",
        "valid": "Valid for 10 minutes and for one phone. Reload the page to get a new one.",
    },
}


def page_language(accept_language: str) -> str:
    """Italian when it's the browser's first language, English for everyone else (as in the app)."""
    first = accept_language.split(",")[0].strip().lower()
    return "it" if first.split(";")[0].split("-")[0] == "it" else "en"


@router.get("/pair", response_class=HTMLResponse)
async def pair_page(request: Request) -> HTMLResponse:
    """Opened from a computer at home: shows a fresh code each time the page loads."""
    from jade_server import __version__

    lang = page_language(request.headers.get("accept-language", ""))
    text = TEXTS[lang]
    # "?new": where the setup page ends.
    title = text["ready"] if "new" in request.query_params else text["title"]
    bridge = getattr(request.app.state, "bridge", None)
    link = bridge.pair_link(bridge.new_pair_code()) if bridge is not None else None
    starting = link is None and getattr(bridge, "status", "off") == "starting"
    if link is None:
        body = f"<h1>{title}</h1><p>{text['starting' if starting else 'off']}</p>"
    else:
        qr = segno.make(link, error="m").svg_inline(omitsize=True, dark="#000", light="#fff", border=0)
        body = f"""<div class="pair">
<div class="qr" role="img" aria-label="{text["qr"]}">{qr}</div>
<div class="text">
<h1>{title}</h1>
<p>{text["how"]}</p>
<div class="actions">
<a class="button open" href="{html.escape(link)}">{text["open"]}</a>
<button type="button" class="quiet" id="copy">{text["copy"]}</button>
</div>
<p class="note">{text["valid"]}</p>
<p class="note">{text["app"]}</p>
<p class="note"><a href="/setup">{text["settings"]}</a></p>
</div></div>
<script>
const link = {json.dumps(link)};
document.getElementById("copy").addEventListener("click", async (event) => {{
  if (navigator.clipboard) {{
    await navigator.clipboard.writeText(link);
  }} else {{
    // Browsers offer navigator.clipboard only over HTTPS, and at home this page is plain HTTP.
    const field = document.createElement("textarea");
    field.value = link;
    document.body.append(field);
    field.select();
    document.execCommand("copy");
    field.remove();
  }}
  event.target.textContent = {json.dumps(text["copied"])};
}});
</script>"""
    return HTMLResponse(
        PAGE.format(
            lang=lang,
            title=text["title"],
            version=html.escape(__version__),
            refresh='<meta http-equiv="refresh" content="3">\n' if starting else "",
            body=body,
        ),
        headers={"Cache-Control": "no-store", "Vary": "Accept-Language"},
    )
