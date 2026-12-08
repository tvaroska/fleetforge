"""HTML-escaped inline-SVG same-origin Ops Kiosk view renderer for MicroSurface v1 (`UI-2`).

Pure presentation module (zero FastAPI/DB imports). Emits zero `<script>` tags so the view
works under strict CSP (`default-src 'none'; style-src 'unsafe-inline'`) behind `ff_session`
`SameSite=Strict` cookies.
"""

from __future__ import annotations

import html
from collections.abc import Sequence

from fleetforge.surfaces import SurfaceBlock, SurfaceRecord

KIOSK_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _render_sparkline_svg(points: Sequence[int]) -> str:
    if not points:
        return ""
    width = 180
    height = 40
    pad = 4
    lo = min(points)
    hi = max(points)
    span = hi - lo

    coords: list[tuple[float, float]] = []
    if len(points) == 1:
        y = height / 2.0
        coords.append((float(pad), y))
        coords.append((float(width - pad), y))
    else:
        step = (width - 2 * pad) / float(len(points) - 1)
        for idx, sample in enumerate(points):
            x = pad + idx * step
            if span == 0:
                y = height / 2.0
            else:
                norm = (sample - lo) / float(span)
                y = (height - pad) - norm * (height - 2 * pad)
            coords.append((x, y))

    pts_attr = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    last_x, last_y = coords[-1]
    return (
        f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="sparkline min {lo} max {hi}">'
        f'<polyline fill="none" stroke="#111" stroke-width="2" points="{pts_attr}" />'
        f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="2.5" fill="#111" />'
        "</svg>"
    )


def _render_block(block: SurfaceBlock) -> str:
    label = _esc(block.label)
    value = _esc(block.value)
    meta = _esc(block.meta)
    block_id = _esc(block.id)

    if block.kind == "metric":
        spark_html = _render_sparkline_svg(block.spark)
        meta_html = f'<span class="meta">{meta}</span>' if meta else ""
        return (
            f'<article class="block block-metric" data-block-id="{block_id}">'
            f'<div class="metric-head"><span class="label">{label}</span>{meta_html}</div>'
            f'<div class="metric-val">{value}</div>'
            f"{spark_html}"
            "</article>"
        )

    if block.kind == "row":
        mark = "[x]" if block.checked else "[ ]"
        meta_html = f'<span class="meta">{meta}</span>' if meta else ""
        verbs_html = (
            "".join(f'<span class="pill">{_esc(v)}</span>' for v in block.verbs)
            if block.verbs
            else ""
        )
        return (
            f'<article class="block block-row" data-block-id="{block_id}">'
            f'<span class="check">{mark}</span>'
            f'<span class="label">{label}</span>'
            f"{meta_html}"
            f'<span class="verbs">{verbs_html}</span>'
            "</article>"
        )

    meta_html = f'<span class="meta">{meta}</span>' if meta else ""
    body_html = f'<p class="card-body">{value}</p>' if value else ""
    verbs_html = (
        '<div class="verbs">'
        + "".join(f'<span class="pill">{_esc(v)}</span>' for v in block.verbs)
        + "</div>"
        if block.verbs
        else ""
    )
    return (
        f'<article class="block block-card" data-block-id="{block_id}">'
        f'<div class="card-head"><h2>{label}</h2>{meta_html}</div>'
        f"{body_html}"
        f"{verbs_html}"
        "</article>"
    )


def render_surface_kiosk_html(record: SurfaceRecord) -> str:
    """Render a `SurfaceRecord` as a self-contained HTML5 + inline-SVG Ops Kiosk document."""
    doc = record.document
    refresh_s = max(1, int(doc.refresh_s))
    title = _esc(doc.title)
    subtitle = _esc(doc.subtitle)
    device_id = _esc(record.device_id)
    etag_short = _esc(record.etag[:12])
    source = _esc(record.source_protocol)
    readonly_badge = (
        '<span class="badge badge-ro">READ-ONLY</span>'
        if doc.ui_readonly
        else '<span class="badge">INTERACTIVE</span>'
    )
    subtitle_html = f'<p class="subtitle">{subtitle}</p>' if subtitle else ""
    blocks_html = (
        "".join(_render_block(b) for b in doc.blocks)
        if doc.blocks
        else '<p class="empty">No blocks published.</p>'
    )

    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f'<meta http-equiv="refresh" content="{refresh_s}" />\n'
        f"<title>{title} — {device_id}</title>\n"
        "<style>"
        "body{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:#f7f7f5;"
        "color:#111;margin:0;padding:1.5rem;line-height:1.45;}"
        "main{max-width:54rem;margin:0 auto;}"
        "header{border-bottom:2px solid #111;padding-bottom:.75rem;margin-bottom:1.25rem;}"
        "h1{margin:0;font-size:1.5rem;}h2{margin:0;font-size:1rem;}"
        ".subtitle{margin:.25rem 0 0;color:#444;}"
        ".status{display:flex;flex-wrap:wrap;gap:.75rem;margin-top:.5rem;font-size:.82rem;color:#444;}"
        ".badge{border:1px solid #111;padding:.1rem .4rem;font-weight:700;}"
        ".badge-ro{background:#111;color:#fff;}"
        ".blocks{display:grid;gap:.75rem;}"
        ".block{background:#fff;border:1.5px solid #111;padding:.75rem 1rem;}"
        ".block-row{display:flex;align-items:center;gap:.75rem;flex-wrap:wrap;}"
        ".check{font-weight:700;}.label{font-weight:600;flex:1 1 auto;}"
        ".metric-head,.card-head{display:flex;justify-content:space-between;align-items:baseline;gap:.5rem;}"
        ".metric-val{font-size:1.6rem;font-weight:700;margin:.25rem 0;}"
        ".meta{color:#555;font-size:.85rem;}.card-body{margin:.4rem 0 0;color:#222;}"
        ".verbs{display:flex;gap:.35rem;margin-top:.4rem;}"
        ".pill{border:1px solid #555;padding:.05rem .35rem;font-size:.75rem;}"
        ".spark{display:block;margin-top:.35rem;}"
        ".empty{color:#555;font-style:italic;}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<main>\n"
        "<header>\n"
        f"<h1>{title}</h1>\n"
        f"{subtitle_html}\n"
        '<div class="status">'
        f"<span>device: {device_id}</span>"
        f"<span>gen: {record.gen}</span>"
        f"<span>etag: {etag_short}</span>"
        f"<span>refresh: {refresh_s}s</span>"
        f"<span>src: {source}</span>"
        f"{readonly_badge}"
        "</div>\n"
        "</header>\n"
        f'<section class="blocks">{blocks_html}</section>\n'
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )
