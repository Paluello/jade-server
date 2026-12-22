"""The page that pairs a phone: a QR and a code to paste, both valid for ten minutes and one phone."""

from __future__ import annotations

import html
import json

import segno
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title} · Jade-Server</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin: 0; background: #0b0b0c; color: #fff; font: 16px/1.5 -apple-system, system-ui, sans-serif; }}
main {{ max-width: 820px; margin: 0 auto; padding: 40px 24px; display: flex; flex-direction: column; gap: 28px; }}
header {{ color: #98989f; font-size: 15px; }} header b {{ color: #fff; }}
.pair {{ display: flex; flex-wrap: wrap; gap: 40px; align-items: center; }}
.qr {{ background: #fff; border-radius: 16px; padding: 14px; line-height: 0; }}
.qr svg {{ width: 220px; height: 220px; }}
.text {{ flex: 1 1 320px; display: flex; flex-direction: column; gap: 14px; }}
h1 {{ margin: 0; font-size: 30px; }} p {{ margin: 0; color: #c7c7cc; }}
button {{ align-self: flex-start; height: 44px; border: 0; border-radius: 22px; background: #ffc93c; color: #000;
  font: 600 15px -apple-system, system-ui, sans-serif; padding: 0 20px; cursor: pointer; }}
small {{ color: #98989f; font-size: 14px; }}
a {{ color: #ffc93c; }}
</style>
</head>
<body>
<main>
<header><b>Jade-Server</b> {version}</header>
{body}
</main>
</body>
</html>
"""

TEXTS = {
    "it": {
        "title": "Abbina un telefono",
        "off": "Il ponte iroh non è attivo su questo server (JADE_BRIDGE_ENABLED, o il server si sta ancora "
        "avviando). Ricarica tra poco la pagina.",
        "qr": "Codice QR per abbinare Jade",
        "how": "In Jade: Impostazioni › Collega Jade-Server › <b>Scansiona il QR</b>. Oppure inquadralo con la "
        "Fotocamera dell'iPhone, o copia il codice e incollalo nell'app.",
        "copy": "Copia il codice",
        "copied": "Copiato",
        "valid": "Vale 10 minuti e per un solo telefono. Ricarica la pagina per averne uno nuovo.",
    },
    "en": {
        "title": "Pair a phone",
        "off": "The iroh bridge isn't running on this server (JADE_BRIDGE_ENABLED, or the server is still "
        "starting). Reload the page in a moment.",
        "qr": "QR code to pair Jade",
        "how": "In Jade: Settings › Connect Jade-Server › <b>Scan the QR Code</b>. Or point the iPhone Camera at it, "
        "or copy the code and paste it in the app.",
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
    bridge = getattr(request.app.state, "bridge", None)
    link = bridge.pair_link(bridge.new_pair_code()) if bridge is not None else None
    if link is None:
        body = f"<h1>{text['title']}</h1><p>{text['off']}</p>"
    else:
        qr = segno.make(link, error="m").svg_inline(omitsize=True, dark="#000", light="#fff", border=0)
        body = f"""<div class="pair">
<div class="qr" role="img" aria-label="{text["qr"]}">{qr}</div>
<div class="text">
<h1>{text["title"]}</h1>
<p>{text["how"]}</p>
<button type="button" id="copy">{text["copy"]}</button>
<small>{text["valid"]}</small>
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
        PAGE.format(lang=lang, title=text["title"], version=html.escape(__version__), body=body),
        headers={"Cache-Control": "no-store", "Vary": "Accept-Language"},
    )
