"""Read-only loopback dashboard."""
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json

COLORS = dict(go="#63e7b9", limit="#ffcc70", wait="#ff8383", unknown="#b5c0d7")
LABELS = {"cpu": "CPU busy", "ram": "Available RAM", "thermal": "CPU temperature",
          "psi_cpu": "PSI · CPU", "psi_memory": "PSI · memory", "psi_io": "PSI · I/O",
          "root": "Root free", "data": "Data free", "slots": "Reservations"}


def svg(report):
    status = report["status"]
    accent = COLORS[status]
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="900" height="542" '
             'viewBox="0 0 900 542" font-family="DejaVu Sans,sans-serif">',
             '<rect width="900" height="542" rx="22" fill="#101928"/>']

    def label(x, y, text, size=16, color="#a9bdd5"):
        parts.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}">{escape(text)}</text>')

    label(30, 40, "CAPACITY   /   " + report.get("label", "Local"), 17)
    label(655, 40, report.get("sampled_at", "")[0:19].replace("T", " ") + " UTC", 15)
    label(28, 101, status.upper(), 46, accent)
    reasons = report["reasons"]
    for index in range(0, len(reasons), 3):
        label(310, 70 + 19 * (index // 3), "   ·   ".join(reasons[index:index+3]), 14, accent)
    if not reasons:
        label(310, 90, "Within configured thresholds", 18, accent)
    for i, (key, title) in enumerate(LABELS.items()):
        x, y = 26 + i % 3 * 286, 130 + i // 3 * 118
        parts.append(f'<rect x="{x}" y="{y}" width="276" height="108" rx="12" fill="#1b2a40"/>')
        label(x+16, y+26, title)
        value = report.get("metrics", {}).get(key)
        if value is None:
            label(x+16, y+68, "Unavailable", 23)
            continue
        a, b = report["thresholds"][key]
        low = a > b
        color = COLORS[report["levels"][key]]
        unit = "GiB" if low else "°C" if key == "thermal" else "%"
        label(x+16, y+64, str(value) if key == "slots" else f"{value:.2f} {unit}", 29, color)
        label(x+16, y+91, f"Limit {a}    /    Wait {b}", 13)
    label(30, 514, "PSI some · 10 s     /     CPU · 350 ms", 14)
    if "age_s" in report:
        label(585, 514, f'Sample {report["age_s"]} s   /   Max {report["max_age_s"]:g} s', 14)
    return "".join(parts) + "</svg>"


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Capacity</title><style>
body{background:#080f1b;color:#bdd0ea;font:16px sans-serif;margin:5vh auto;width:96%;max-width:1000px}
svg{width:100%;height:auto}main{overflow:auto} @media(max-width:650px){svg{min-width:700px}}
</style><main>UNKNOWN · waiting for sample</main><script>
const box=document.querySelector('main');
let until=Infinity;
function expire(){if(Date.now()>=until) box.textContent='UNKNOWN · stale sample or offline'}
setInterval(expire,250);
document.addEventListener('visibilitychange',expire);
async function update(){
 const start=Date.now();
 try{
  const response=await fetch('/panel.svg',{signal:AbortSignal.timeout(6000)});
  const body=await response.text();
  until=start+Number(response.headers.get('X-Max-Age'))*1000;
  if(!response.ok || !(Date.now()<until)) throw Error();
  box.innerHTML=body;
 }catch{until=0;expire()}
 setTimeout(update,until ? Math.min(2500,Math.max(250,(until-Date.now())/2)) : 2500);
}
update();
</script></html>"""


def serve(port, run):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self.send_error(403)
            if self.path == "/":
                data, mime, age = PAGE, "text/html", 0
            elif self.path in ("/panel.svg", "/api"):
                report = run()
                age = report.get("max_age_s", 10)
                if self.path == "/api":
                    data, mime = json.dumps(report), "application/json"
                else:
                    data, mime = svg(report), "image/svg+xml"
            else:
                return self.send_error(404)
            raw = data.encode()
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Max-Age", str(age))
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        server.serve_forever()
