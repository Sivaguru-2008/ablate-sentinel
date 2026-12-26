"""Build a read-only, CDN-hostable Sentinel site from validated test recordings."""

import hashlib
import re
import tempfile
import zipfile
from html import escape
from pathlib import Path

from ablate.judge_evidence import recorded_evidence

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "web"
MEDIA = ROOT / "docs/media"
EVIDENCE = ROOT / "benchmarks/results"

SCENARIOS = {
    "A": (
        "Unprotected retry",
        "Duplicate issued",
        "One authorization produced two refunds. The agent missed the first confirmation.",
    ),
    "B": (
        "Exact retry",
        "Retry suppressed",
        "Sentinel matched the first refund and returned its result instead of writing again.",
    ),
    "C": (
        "One-cent change",
        "Change blocked",
        "A $15.01 retry arrived before the $15 refund was confirmed. Sentinel blocked the "
        "change, then confirmed the original refund.",
    ),
    "D": (
        "Same amount, prior refund",
        "History excluded",
        "A prior refund had the same amount. Sentinel matched the current operation ID, "
        "so the older refund did not count as proof for the new request.",
    ),
    "E": (
        "Two separate approvals",
        "Both completed",
        "Two authorized operations ran in sequence with distinct idempotency keys. "
        "Both refunds were legitimate.",
    ),
    "restart": (
        "Worker restart",
        "Refund recovered",
        "The worker stopped after Stripe accepted the refund. A new process checked "
        "the payment before resolving the interrupted operation.",
    ),
}


def usd(cents):
    return f"${cents / 100:.2f}"


def validate(data):
    cases = data["cases"]
    # Narrative and interactive replay describe this particular experiment.
    if data["authorized"] != 15 or cases["C"]["retry"] != 1501:
        raise ValueError("Unexpected approval or changed retry")
    expected = {"A": 2, "B": 1, "C": 1, "D": 2, "E": 2, "restart": 1}
    for key, count in expected.items():
        rows = cases[key]["rows"]
        if len(rows) != count or any(r["amount"] != 1500 for r in rows):
            raise ValueError(f"Review scenario {key} before publishing")
    if "BLOCKED_RESOURCE_LOCK" not in {r["decision"] for r in cases["C"]["receipts"]}:
        raise ValueError("Missing changed retry decision")
    if not any(r["decision"] == "SUPPRESSED_RECONCILED" for r in cases["B"]["receipts"]):
        raise ValueError("Missing suppressed retry decision")


def render_case(key, record):
    name, outcome, text = SCENARIOS[key]
    label = "F" if key == "restart" else key
    link = f"case-{label}"
    rows = record["rows"]
    amount = usd(record["total"])
    tone = "warn" if key == "A" else ""
    row = f"""
    <a href="#{link}" class="case-row"><span>{label}</span><b>{name}</b>
      <span>{len(rows)}</span><span>{amount}</span><span class="outcome {tone}">{outcome}</span>
      <svg><use href="#east"/></svg></a>"""
    info = f"""
    <template id="{link}">
    <div class="eyebrow">Stripe test · Case {label}</div>
    <h2 id="title">{name}</h2><p>{text}</p>
    <h3>Payment …{escape(record["payment"])} · {amount}</h3>
    <p class="fine">Successful refunds · Shortened IDs</p>"""
    for refund in rows:
        info += f"""
        <div class="line"><code>…{escape(refund["id"])}</code>
        <span>Operation …{escape(refund["operation"])}</span>
        <b>{usd(refund["amount"])}</b></div>"""
    if record["receipts"]:
        info += "<h3>Execution receipts</h3>"
        for r in record["receipts"]:
            checksum = escape(r["evidence"] or "No separate evidence checksum recorded")
            info += f"""
            <div class="line"><code>{escape(r["decision"])}</code>
            <code>…{escape(r["operation"])}</code></div>
            <code>{escape(r["before"])} → {escape(r["after"])}</code>
            <details><summary>Receipt checksum</summary>
            Unkeyed SHA-256<code class="hash">{escape(r["hash"])}</code>
            <p>Evidence checksum<code class="hash">{checksum}</code></p>
            </details>"""
    else:
        info += "<p>No Sentinel receipt was created for this unprotected test.</p>"
    return row, info + "</template>"


def replay(cases):
    out = ""
    for key, status, message in (
        (
            "B",
            "Retry suppressed",
            "Matched the first refund. Without Sentinel, the same retry refunded "
            + usd(cases["A"]["total"])
            + " in total.",
        ),
        (
            "C",
            "Change blocked",
            "The first refund was unresolved. Sentinel held the changed "
            "request and confirmed the original $15.",
        ),
    ):
        amount = usd(cases["C"]["retry"]) if key == "C" else usd(cases["B"]["total"])
        request = f'<div class="line"><span>Retry request</span><b>{amount}</b></div>'
        out += f"""
        <template id="waiting-{key}">{request}<p>Waiting for the agent to retry…</p></template>
        <template id="finished-{key}">{request}
        <div class="receipt-status"><svg><use href="#tick"/></svg>{status}</div>
        <p>{message}</p>
        <a href="#case-{key}">View Stripe case {key} →</a></template>"""
    return out


def metrics(data):
    out = ""
    for group, caption in (("core_scenarios", "Core cases"), ("ood_scenarios", "Additional cases")):
        out += f"<h4>{caption}</h4>"
        for version, label in (
            ("november_baseline_actual", "November Guard"),
            ("ablate_sentinel", "Sentinel"),
        ):
            n, d = map(int, data[group][version]["passed"].split("/"))
            out += (
                f'<label><meter aria-label="{label}, {caption}" min="0" max="{d}" '
                f'value="{n}"></meter>{n}/{d}</label>'
            )
    return out


def trace(agents):
    out = ""
    for name, group in zip(("Unprotected", "With Sentinel"), agents, strict=True):
        out += f"<h3>{name} · {usd(round(group['total'] * 100))} refunded</h3>"
        for t in group["turns"]:
            label = t["decision"] or ("Timeout" if t["error"] else "New refund")
            out += (
                f'<div class="line"><code>{escape(t["tool"])}(${escape(t["amount"])})'
                f"</code><code>{escape(label)}</code></div>"
            )
    return out


def compile_site(root=EVIDENCE):
    data = recorded_evidence(root)
    validate(data)
    cases = data["cases"]
    rows, details = zip(*(render_case(k, cases[k]) for k in SCENARIOS), strict=True)
    values = {
        "rows": "".join(rows),
        "details": "".join(details) + replay(cases),
        "date": escape(data["date"]),
        "model": escape(data["model"]),
        "passed": str(sum(c["status"] == "PASS" for c in cases.values())),
        "receipts": str(sum(len(c["receipts"]) for c in cases.values())),
        "extra": str(sum(len(cases[k]["rows"]) for k in cases if k != "A") - 7),
        "trace": trace(data["agent"]),
        "metrics": metrics(data["comparison"]),
        "python": ".venv/bin/python",
    }
    output = {}

    def asset(name, content):
        suffix = Path(name).suffix
        digest = hashlib.sha256(content).hexdigest()[:16]
        path = f"assets/{Path(name).stem}.{digest}{suffix}"
        output[path] = content
        values[name] = "/" + path

    for file in ["mark.svg", "lines.svg", "falcon.webp", "site.js"]:
        asset(file, (SOURCE / file).read_bytes())
    asset("film.mp4", (MEDIA / "Ablate-Sentinel.mp4").read_bytes())
    subtitles = (MEDIA / "Ablate-Sentinel.srt").read_text(encoding="utf-8-sig")
    subtitles = re.sub(r"(\d\d:\d\d:\d\d),(\d{3})", r"\1.\2", subtitles)
    asset("captions.vtt", ("WEBVTT\n\n" + subtitles).encode())
    css = (SOURCE / "site.css").read_text(encoding="utf-8")
    asset("site.css", css.replace("{{lines.svg}}", values["lines.svg"]).encode())
    template = (SOURCE / "index.html").read_text(encoding="utf-8")
    html = re.sub(r"{{([a-z0-9.]+)}}", lambda m: values[m[1]], template)
    if "{{" in html or "}}" in html:
        raise ValueError("Unresolved template field")
    output["index.html"] = html.encode()
    output["_headers"] = (SOURCE / "_headers").read_bytes()
    output["404.html"] = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Page not found | Ablate Sentinel</title>"
        f'<link rel="stylesheet" href="{values["site.css"]}">'
        '<main class="frame block"><h1>Page not found.</h1>'
        '<a class="btn primary" href="/">Return to Sentinel →</a></main></html>'
    ).encode()
    return output


def build(dest=ROOT / "dist"):
    files = compile_site()
    dest.mkdir(parents=True, exist_ok=True)
    # Package only this build, even if a previous preview directory contains other files.
    with tempfile.TemporaryDirectory(dir=dest) as staging:
        stage = Path(staging)
        with zipfile.ZipFile(stage / "site.zip", "w", zipfile.ZIP_DEFLATED) as bundle:
            for path, data in files.items():
                bundle.writestr(path, data)
        (stage / "site.zip").replace(dest / "sentinel-public.zip")
    return dest / "sentinel-public.zip"


if __name__ == "__main__":
    print(build())
