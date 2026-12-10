"""track_page.py: the shareable tracking page for one agent purchase (read-only).

The page itself holds no purchase data. It fetches the timeline as JSON and draws it with
textContent only, so nothing the agent writes can inject markup.
"""
from html import escape


def render_track_page(contract_id: str, key: str) -> str:
    cid = escape(contract_id, quote=True)
    k = escape(key, quote=True)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Track your agent</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:36rem;margin:2.5rem auto;padding:0 1rem;color:#111}}
.card{{border:1px solid #ddd;border-radius:12px;padding:1.25rem 1.5rem}}
h1{{font-size:1.25rem;margin:0 0 .25rem}} .meta{{color:#555;font-size:.9rem}}
.pill{{display:inline-block;padding:.15rem .6rem;border-radius:999px;background:#eee;font-size:.8rem;font-weight:600}}
ol{{list-style:none;margin:1.25rem 0 0;padding:0;border-left:2px solid #e3e3e3}}
li{{position:relative;padding:0 0 1rem 1.25rem}}
li::before{{content:"";position:absolute;left:-7px;top:.35rem;width:12px;height:12px;border-radius:50%;
  background:#1a7f4b;border:2px solid #1a7f4b}}
li.note::before{{background:#fff;border-color:#999}}
li.note .text{{font-style:italic;color:#444}}
.tag{{font-size:.75rem;color:#1a7f4b;font-weight:600}} li.note .tag{{color:#777}}
.time{{font-size:.75rem;color:#888}}
.foot{{margin-top:1rem;font-size:.8rem;color:#666}}
</style></head><body><div class="card">
<h1 id="title">Loading...</h1>
<div class="meta" id="meta"></div>
<p><span class="pill" id="status"></span></p>
<ol id="events"></ol>
<p class="foot">Entries marked "Verified by ACI" are recorded by ACI itself. Entries marked
"Reported by the agent" are the agent's own words and are not verified. Sandbox: mock cards, no real money.</p>
</div>
<script>
const cid = "{cid}", key = "{k}";
const sym = {{GBP: "£", USD: "$", EUR: "€"}};
async function refresh() {{
  let res;
  try {{ res = await fetch("/api/track/" + encodeURIComponent(cid) + "?k=" + encodeURIComponent(key)); }}
  catch (e) {{ return; }}
  if (!res.ok) {{ document.getElementById("title").textContent = "Tracking link not found"; return; }}
  const d = await res.json();
  document.getElementById("title").textContent = d.request || "Agent purchase";
  const cap = d.max_amount == null ? "" : (sym[d.currency] || "") + d.max_amount.toFixed(2);
  document.getElementById("meta").textContent = "Up to " + cap + " at " + (d.merchant || "unknown merchant");
  document.getElementById("status").textContent = d.status;
  const list = document.getElementById("events");
  list.replaceChildren();
  for (const e of d.events) {{
    const li = document.createElement("li");
    li.className = e.kind === "note" ? "note" : "scan";
    const tag = document.createElement("div"); tag.className = "tag";
    tag.textContent = e.kind === "note" ? "Reported by the agent (not verified)" : "Verified by ACI";
    const text = document.createElement("div"); text.className = "text"; text.textContent = e.text;
    const time = document.createElement("div"); time.className = "time";
    time.textContent = new Date(e.at).toLocaleString();
    li.append(tag, text, time); list.append(li);
  }}
}}
refresh(); setInterval(refresh, 4000);
</script></body></html>"""
