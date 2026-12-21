"""The page that pairs a phone: a QR and a code to paste, both valid for ten minutes and one phone."""

from __future__ import annotations

import html
import json

import segno
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = """<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Abbina un telefono · Jade-Server</title>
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


@router.get("/pair", response_class=HTMLResponse)
async def pair_page(request: Request) -> HTMLResponse:
    """Opened from a computer at home: shows a fresh code each time the page loads."""
    from jade_server import __version__

    bridge = getattr(request.app.state, "bridge", None)
    link = bridge.pair_link(bridge.new_pair_code()) if bridge is not None else None
    if link is None:
        body = (
            "<h1>Abbina un telefono</h1><p>Il ponte iroh non è attivo su questo server "
            "(JADE_BRIDGE_ENABLED, o il server si sta ancora avviando). Ricarica tra poco la pagina.</p>"
        )
    else:
        qr = segno.make(link, error="m").svg_inline(scale=1, dark="#000", light="#fff", border=0)
        body = f"""<div class="pair">
<div class="qr" role="img" aria-label="Codice QR per abbinare Jade">{qr}</div>
<div class="text">
<h1>Abbina un telefono</h1>
<p>In Jade: Impostazioni › Collega Jade-Server › <b>Scansiona il QR</b>. Oppure inquadralo con la Fotocamera
dell'iPhone, o copia il codice e incollalo nell'app.</p>
<button type="button" id="copy">Copia il codice</button>
<small>Vale 10 minuti e per un solo telefono. Ricarica la pagina per averne uno nuovo.</small>
</div></div>
<script>
const link = {json.dumps(link)};
document.getElementById("copy").addEventListener("click", async (event) => {{
  await navigator.clipboard.writeText(link);
  event.target.textContent = "Copiato";
}});
</script>"""
    return HTMLResponse(PAGE.format(version=html.escape(__version__), body=body), headers={"Cache-Control": "no-store"})
