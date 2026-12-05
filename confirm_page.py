"""confirm_page.py: renders the human confirmation page for a task contract.

Pure function: takes a dict, returns an HTML string. Every value is escaped.
Self-contained styles, so the dashboard CSS is untouched.
"""
from html import escape

SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€"}


def _money(cents: int, currency: str) -> str:
    return f"{SYMBOLS.get(currency.upper(), currency.upper() + ' ')}{cents / 100:,.2f}"


def render_confirm_page(contract: dict, state: str = "open") -> str:
    """state: 'open' (can approve), 'approved', 'rejected', 'expired'."""
    cid = escape(contract["id"], quote=True)
    amount = escape(_money(contract["amount_cents"], contract["currency"]))
    merchant = escape(contract["merchant_display"])
    prompt = escape(contract.get("prompt", ""))
    expires = escape(contract["expires_at"].strftime("%d %b %Y, %H:%M UTC"))
    notes = {
        "approved": "This contract has been approved.",
        "rejected": "This contract was rejected.",
        "expired": "This contract has expired and can no longer be approved.",
    }
    controls = ""
    if state == "open":
        controls = f"""
<label>Admin token
  <input id="tok" type="password" autocomplete="off"></label>
<button id="yes">Approve</button> <button id="no" class="alt">Reject</button>"""
    status_line = f'<p id="msg">{escape(notes.get(state, ""))}</p>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Confirm agent purchase</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;color:#111}}
.card{{border:1px solid #ddd;border-radius:12px;padding:1.5rem}}
h1{{font-size:1.4rem;margin:0 0 .5rem}} .big{{font-size:1.6rem;font-weight:600}}
.meta{{color:#555;font-size:.9rem}} blockquote{{margin:1rem 0;padding-left:1rem;border-left:3px solid #ddd;color:#333}}
label{{display:block;margin:1rem 0 .5rem;font-size:.9rem}} input{{width:100%;padding:.5rem;box-sizing:border-box}}
button{{padding:.6rem 1.2rem;border:0;border-radius:8px;background:#111;color:#fff;cursor:pointer}}
button.alt{{background:#eee;color:#111}}
</style></head><body><div class="card">
<h1>Approve agent purchase?</h1>
<p class="big">Approve up to {amount} at {merchant}</p>
<p class="meta">One purchase only. Expires {expires}.</p>
<p class="meta">The agent's request, as written:</p>
<blockquote>{prompt}</blockquote>
{controls}
{status_line}
</div>
<script>
const cid = "{cid}";
async function send(action) {{
  const tok = document.getElementById("tok").value;
  const msg = document.getElementById("msg");
  const res = await fetch("/v1/contracts/" + encodeURIComponent(cid) + "/" + action, {{
    method: "POST", headers: {{"X-Admin-Token": tok}}
  }});
  msg.textContent = res.ok ? (action === "approve" ? "Approved." : "Rejected.")
                           : "Failed (" + res.status + ").";
  if (res.ok) document.querySelectorAll("button").forEach(b => b.disabled = true);
}}
const y = document.getElementById("yes"), n = document.getElementById("no");
if (y) y.onclick = () => send("approve");
if (n) n.onclick = () => send("reject");
</script></body></html>"""
