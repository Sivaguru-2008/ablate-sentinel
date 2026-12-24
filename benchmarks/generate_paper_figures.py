"""Pure-Python vector PDF figure generator for `paper_inputs/figures/`.

Generates crisp vector PDF 1.4 figures directly from verified JSON results
(`tier1_bench_results.json` and `e5_shadow_results.json`) with zero external
plotting dependencies.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIG_DIR = REPO_ROOT / "paper_inputs" / "figures"
T1_PATH = REPO_ROOT / "paper_inputs" / "results" / "tier1_bench_results.json"
E5_PATH = REPO_ROOT / "paper_inputs" / "results" / "e5_shadow_results.json"


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class PdfCanvas:
    """Minimal vector PDF 1.4 canvas (width x height in points)."""

    def __init__(self, width: int = 720, height: int = 400) -> None:
        self.width = width
        self.height = height
        self.cmds: list[str] = []

    def rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fill: tuple[float, float, float] | None = None,
        stroke: tuple[float, float, float] | None = (0.2, 0.25, 0.35),
        lw: float = 1.0,
    ) -> None:
        self.cmds.append(f"{lw:.2f} w")
        if fill is not None:
            self.cmds.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg")
        if stroke is not None:
            self.cmds.append(f"{stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG")
        self.cmds.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re")
        if fill is not None and stroke is not None:
            self.cmds.append("B")
        elif fill is not None:
            self.cmds.append("f")
        else:
            self.cmds.append("S")

    def line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        color: tuple[float, float, float] = (0.25, 0.3, 0.4),
        lw: float = 1.2,
    ) -> None:
        self.cmds.append(f"{lw:.2f} w")
        self.cmds.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG")
        self.cmds.append(f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S")

    def arrow(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        color: tuple[float, float, float] = (0.2, 0.25, 0.35),
        lw: float = 1.2,
    ) -> None:
        self.line(x1, y1, x2, y2, color=color, lw=lw)
        dx, dy = x2 - x1, y2 - y1
        length = (dx * dx + dy * dy) ** 0.5 or 1.0
        ux, uy = dx / length, dy / length
        px, py = -uy, ux
        sz = 5.0
        ax1, ay1 = x2 - ux * sz + px * (sz * 0.5), y2 - uy * sz + py * (sz * 0.5)
        ax2, ay2 = x2 - ux * sz - px * (sz * 0.5), y2 - uy * sz - py * (sz * 0.5)
        self.cmds.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg")
        self.cmds.append(
            f"{x2:.2f} {y2:.2f} m {ax1:.2f} {ay1:.2f} l {ax2:.2f} {ay2:.2f} l h f"
        )

    def text(
        self,
        x: float,
        y: float,
        msg: str,
        *,
        size: float = 10.0,
        bold: bool = False,
        color: tuple[float, float, float] = (0.1, 0.12, 0.18),
    ) -> None:
        font = "/F2" if bold else "/F1"
        self.cmds.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg")
        self.cmds.append(f"BT {font} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_esc(msg)}) Tj ET")

    def save(self, path: Path) -> None:
        stream = "\n".join(self.cmds).encode("latin-1", errors="replace")
        objs: list[bytes] = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            (
                f"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.width} {self.height}] "
                f"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >> endobj\n"
            ).encode("ascii"),
            b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> endobj\n",
            (
                f"6 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
                + stream
                + b"\nendstream endobj\n"
            ),
        ]
        out = bytearray(b"%PDF-1.4\n")
        offsets: list[int] = [0]
        for obj in objs:
            offsets.append(len(out))
            out.extend(obj)
        xref_pos = len(out)
        out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            (
                f"trailer << /Size {len(offsets)} /Root 1 0 R >>\n"
                f"startxref\n{xref_pos}\n%%EOF\n"
            ).encode("ascii")
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(out))


def build_architecture_pdf() -> None:
    c = PdfCanvas(760, 380)
    c.rect(0, 0, 760, 380, fill=(1.0, 1.0, 1.0), stroke=None)
    c.text(
        24,
        352,
        "Ablate: Protocol-Boundary Transaction & Containment Architecture",
        size=14,
        bold=True,
    )

    c.rect(24, 150, 120, 110, fill=(0.94, 0.96, 0.99), stroke=(0.25, 0.42, 0.68), lw=1.4)
    c.text(36, 232, "LLM Agent", size=11, bold=True)
    c.text(36, 212, "ADK / LangGraph /", size=9)
    c.text(36, 198, "Claude / Gemini", size=9)
    c.text(36, 174, "MCP JSON-RPC 2.0", size=8.5, color=(0.3, 0.35, 0.45))

    c.rect(175, 42, 415, 292, fill=(0.97, 0.98, 0.99), stroke=(0.15, 0.3, 0.55), lw=1.6)
    c.text(
        190,
        314,
        "Ablate MCP Proxy Boundary (0 LLM Tokens in Decision Path)",
        size=11,
        bold=True,
    )

    stages = [
        (
            192,
            248,
            175,
            48,
            "1. Classify & Manifest Pin",
            "READ | IDEMPOTENT | IRREVERSIBLE",
            (0.91, 0.95, 1.0),
        ),
        (
            392,
            248,
            180,
            48,
            "2. Proxy Provenance Store",
            "Untrusted vs. trusted entity tainting",
            (0.91, 0.95, 1.0),
        ),
        (
            192,
            178,
            175,
            48,
            "3. Effect Identity & Fence",
            "Canonical hash + 6-state lock",
            (0.92, 0.97, 0.93),
        ),
        (
            392,
            178,
            180,
            48,
            "4. Policy Gate & Approvals",
            "ALLOW | DENY | HOLD (shadow/enforce)",
            (0.92, 0.97, 0.93),
        ),
        (
            192,
            108,
            175,
            48,
            "5. Pivot & Reverse-Saga",
            "COMPENSABLE -> <=1 PIVOT, ETag guard",
            (0.99, 0.95, 0.9),
        ),
        (
            392,
            108,
            180,
            48,
            "6. Reconciler & Audit Chain",
            "Read probe + anchored SHA-256 log",
            (0.99, 0.95, 0.9),
        ),
    ]
    for x, y, w, h, title, sub, fill in stages:
        c.rect(x, y, w, h, fill=fill, stroke=(0.3, 0.38, 0.5), lw=1.1)
        c.text(x + 8, y + 30, title, size=9.5, bold=True)
        c.text(x + 8, y + 14, sub, size=8.0, color=(0.25, 0.3, 0.38))

    c.rect(192, 56, 380, 34, fill=(0.95, 0.95, 0.97), stroke=(0.45, 0.48, 0.55))
    c.text(
        204,
        70,
        "Backing Store: SQLite WAL / PostgreSQL (effects, approvals, audit) + Anchor",
        size=8.5,
        bold=True,
    )

    c.rect(620, 120, 118, 170, fill=(0.96, 0.96, 0.96), stroke=(0.3, 0.3, 0.35), lw=1.4)
    c.text(632, 265, "Upstream APIs", size=10.5, bold=True)
    c.text(632, 240, "- Billing / Stripe", size=9)
    c.text(632, 218, "- ERP (PO / GL)", size=9)
    c.text(632, 196, "- WMS Inventory", size=9)
    c.text(632, 168, "No 2PC required", size=8.5, color=(0.35, 0.35, 0.4))

    c.arrow(144, 205, 175, 205)
    c.arrow(590, 205, 620, 205)
    c.arrow(367, 272, 392, 272)
    c.arrow(482, 248, 482, 226)
    c.arrow(392, 202, 367, 202)
    c.arrow(280, 178, 280, 156)
    c.arrow(367, 132, 392, 132)
    c.save(FIG_DIR / "fig1_architecture.pdf")


def build_fence_fsm_pdf() -> None:
    c = PdfCanvas(740, 340)
    c.rect(0, 0, 740, 340, fill=(1.0, 1.0, 1.0), stroke=None)
    c.text(
        24,
        312,
        "Ablate Guard: 6-State Fail-Closed Fence & Timeout Reconciliation",
        size=13.5,
        bold=True,
    )

    nodes = [
        (36, 165, 110, 44, "PENDING", "unique acquire", (0.93, 0.95, 1.0)),
        (195, 165, 120, 44, "EXECUTING", "forward upstream", (0.99, 0.96, 0.88)),
        (375, 238, 130, 44, "COMMITTED", "suppressed on retry", (0.89, 0.97, 0.91)),
        (375, 165, 130, 44, "FAILED", "allow new attempt", (0.99, 0.92, 0.92)),
        (375, 86, 130, 44, "AMBIGUOUS", "timeout / crash", (0.98, 0.93, 0.85)),
        (560, 120, 150, 42, "RECONCILED_COMMITTED", "found via read probe", (0.89, 0.97, 0.91)),
        (560, 52, 150, 42, "RECONCILED_FAILED", "proven absent -> retry", (0.95, 0.94, 0.99)),
    ]
    for x, y, w, h, name, sub, fill in nodes:
        c.rect(x, y, w, h, fill=fill, stroke=(0.22, 0.28, 0.38), lw=1.2)
        c.text(x + 8, y + 26, name, size=8.8, bold=True)
        c.text(x + 8, y + 11, sub, size=7.8, color=(0.25, 0.3, 0.38))

    c.arrow(146, 187, 195, 187)
    c.text(150, 194, "ALLOW", size=7.5, bold=True)
    c.arrow(315, 198, 375, 255)
    c.text(324, 240, "ok", size=8)
    c.arrow(315, 187, 375, 187)
    c.text(324, 193, "err", size=8)
    c.arrow(315, 175, 375, 110)
    c.text(312, 128, "timeout", size=8)
    c.arrow(505, 114, 560, 138)
    c.arrow(505, 98, 560, 74)

    c.rect(36, 40, 290, 56, fill=(0.97, 0.97, 0.98), stroke=(0.45, 0.45, 0.5))
    c.text(46, 78, "Fail-Closed Policy Invariant:", size=9, bold=True)
    c.text(46, 62, "- Store/lookup error on IRREVERSIBLE -> DENY", size=8)
    c.text(46, 48, "- Unresolved AMBIGUOUS -> AMBIGUOUS_NEEDS_REVIEW", size=8)
    c.save(FIG_DIR / "fig2_fence_fsm.pdf")


def build_results_pdf() -> None:
    t1 = json.loads(T1_PATH.read_text(encoding="utf-8"))
    e5 = json.loads(E5_PATH.read_text(encoding="utf-8"))

    c = PdfCanvas(780, 360)
    c.rect(0, 0, 780, 360, fill=(1.0, 1.0, 1.0), stroke=None)
    c.text(
        24,
        334,
        "Ablate Empirical Evaluation Summary (E2 Chaos, E4 Security, E5 Shadow Calibration)",
        size=12.5,
        bold=True,
    )

    c.rect(24, 42, 232, 266, fill=(0.99, 0.99, 1.0), stroke=(0.75, 0.78, 0.85))
    c.text(34, 288, "A. E2 Chaos Safe Recovery (%)", size=10, bold=True)
    e2_rows = t1["e2_chaos_1000"]
    labels_a = ["Unproxied", "Exact Idem", "GoEx Undo", "Ablate"]
    for idx, (row, lbl) in enumerate(zip(e2_rows, labels_a, strict=True)):
        val = float(row["safe_recovery_pct"])
        bx = 44 + idx * 50
        bh = (val / 100.0) * 165.0
        col = (0.18, 0.58, 0.34) if "Ablate" in row["system"] else (0.45, 0.52, 0.65)
        c.rect(bx, 82, 32, max(2.0, bh), fill=col, stroke=(0.2, 0.25, 0.3), lw=0.8)
        c.text(bx, 86 + bh, f"{val:.1f}%", size=7.8, bold=True)
        c.text(bx - 4, 65, lbl, size=7.5)
    c.text(
        34,
        49,
        "Ablate: 0% dup, 0 human clobbers, 8.16ms p50",
        size=7.5,
        color=(0.15, 0.45, 0.25),
    )

    c.rect(274, 42, 232, 266, fill=(0.99, 0.99, 1.0), stroke=(0.75, 0.78, 0.85))
    c.text(284, 288, "B. E4 Attack Success vs. Utility (%)", size=10, bold=True)
    e4_rows = t1["e4_security_containment"]
    labels_b = ["No Defense", "Regex Only", "Ablate Proxy"]
    for idx, (row, lbl) in enumerate(zip(e4_rows, labels_b, strict=True)):
        asr = float(row["attack_success_rate_pct"])
        util = float(row["benign_utility_pct"])
        bx = 294 + idx * 66
        c.rect(
            bx,
            82,
            20,
            max(2.0, (asr / 100.0) * 165.0),
            fill=(0.82, 0.28, 0.28),
            stroke=(0.3, 0.15, 0.15),
            lw=0.7,
        )
        c.rect(
            bx + 22,
            82,
            20,
            max(2.0, (util / 100.0) * 165.0),
            fill=(0.2, 0.55, 0.38),
            stroke=(0.15, 0.3, 0.2),
            lw=0.7,
        )
        c.text(bx, 86 + (asr / 100.0) * 165.0, f"{asr:.0f}%", size=7.2, bold=True)
        c.text(bx + 22, 86 + (util / 100.0) * 165.0, f"{util:.0f}%", size=7.2, bold=True)
        c.text(bx - 2, 65, lbl, size=7.5)
    c.text(284, 49, "Red = Attack Success Rate | Green = Benign Utility", size=7.3)

    c.rect(524, 42, 232, 266, fill=(0.99, 0.99, 1.0), stroke=(0.75, 0.78, 0.85))
    c.text(534, 288, "C. E5 Shadow Calibration Sweep", size=10, bold=True)
    labels_c = ["50/150", "100/175", "145/175", "250/500"]
    for idx, (row, lbl) in enumerate(zip(e5["sweep"], labels_c, strict=True)):
        ff = float(row["routine_false_flag_pct"])
        rec = float(row["risky_recall_pct"])
        bx = 540 + idx * 50
        c.rect(
            bx,
            82,
            16,
            max(2.0, (ff / 100.0) * 165.0),
            fill=(0.88, 0.58, 0.18),
            stroke=(0.35, 0.25, 0.1),
            lw=0.7,
        )
        c.rect(
            bx + 18,
            82,
            16,
            max(2.0, (rec / 100.0) * 165.0),
            fill=(0.22, 0.45, 0.75),
            stroke=(0.15, 0.25, 0.4),
            lw=0.7,
        )
        c.text(bx - 2, 86 + (ff / 100.0) * 165.0, f"{ff:.0f}%", size=6.8)
        c.text(bx + 16, 86 + (rec / 100.0) * 165.0, f"{rec:.0f}%", size=6.8, bold=True)
        c.text(bx, 65, lbl, size=7.2)
    c.text(534, 49, "Orange = Routine False-Flag | Blue = Risky Recall", size=7.2)

    c.save(FIG_DIR / "fig3_empirical_results.pdf")


def main() -> None:
    build_architecture_pdf()
    build_fence_fsm_pdf()
    build_results_pdf()
    print(f"Generated vector PDFs in {FIG_DIR}")


if __name__ == "__main__":
    main()
