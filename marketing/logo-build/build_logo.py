"""Draw the SceneShelf logo, and a preview page of the variants in every accent, dark and light.

    python3 marketing/logo-build/build_logo.py

writes
    src/sceneshelf/web/static/logo.svg       the favicon and README logo, in the violet accent
    src/sceneshelf/web/templates/_logo.html  the logo for the pages, drawn with var(--g1) and var(--g2),
                                             so it follows the accent chosen under Settings > General
    marketing/logo-build/preview.html        the variants side by side (not kept in git)

Each variant is a function of the two gradient colours. D is the logo.
"""

from __future__ import annotations

import math
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --g1 / --g2 of each accent (src/sceneshelf/web/static/app.css), dark and light
ACCENTS = {
    "violet": (("#5d6bf8", "#8b5cf6"), ("#5d6bf8", "#8b5cf6")),
    "green": (("#1ed760", "#10b981"), ("#16a34a", "#059669")),
    "blue": (("#2563eb", "#0ea5e9"), ("#2563eb", "#0ea5e9")),
    "orange": (("#f97316", "#f59e0b"), ("#ea580c", "#d97706")),
    "rose": (("#e11d48", "#db2777"), ("#e11d48", "#db2777")),
    "teal": (("#0d9488", "#0891b2"), ("#0d9488", "#0891b2")),
}
DARK = {"bg": "#0e1220", "panel": "#151a2a", "text": "#e7eaf3", "muted": "#8b93ab"}
LIGHT = {"bg": "#f3f4fa", "panel": "#ffffff", "text": "#1a1f30", "muted": "#5d6580"}


def books(dx: float, ink: str, plank: tuple[float, float], lean: float = 15.0) -> str:
    """Three upright bars and one leaning on them, standing on a shelf: SceneShelf's own shape."""
    y0 = 44.0
    bars = [(16, 22), (24, 27), (32, 16)]  # x, height
    out = [f'<rect x="{x + dx}" y="{y0 - h}" width="6" height="{h}" rx="1.6" fill="{ink}"/>' for x, h in bars]
    px = 43 + dx  # the leaning bar pivots on its bottom-left corner and rests on the third bar
    out.append(f'<rect x="{px}" y="{y0 - 22}" width="6" height="22" rx="1.6" fill="{ink}" '
               f'transform="rotate({-lean} {px} {y0})"/>')
    x1, x2 = plank
    out.append(f'<rect x="{x1}" y="{y0}" width="{x2 - x1}" height="3.6" rx="1.8" fill="{ink}"/>')
    return "".join(out)


def grad(uid: str, g1: str, g2: str) -> str:
    return (f'<linearGradient id="{uid}" x1="0" y1="0" x2="1" y2="1">'
            f'<stop offset="0" style="stop-color:{g1}"/><stop offset="1" style="stop-color:{g2}"/></linearGradient>')


def disc(uid: str, g1: str, g2: str) -> str:
    """A: a full gradient disc, white shelf inside, a soft light from above (Seerr's softness, our shape)."""
    return (f'<defs>{grad(uid, g1, g2)}<radialGradient id="{uid}h" cx=".35" cy=".2" r=".8">'
            f'<stop offset="0" stop-color="#fff" stop-opacity=".28"/><stop offset=".6" stop-color="#fff" '
            f'stop-opacity="0"/></radialGradient></defs>'
            f'<circle cx="32" cy="32" r="30" fill="url(#{uid})"/><circle cx="32" cy="32" r="30" fill="url(#{uid}h)"/>'
            f'<circle cx="32" cy="32" r="29.2" fill="none" stroke="#fff" stroke-opacity=".18" stroke-width="1.2"/>'
            + books(-1.5, "#fff", (12.5, 51.5)))


def ring(uid: str, g1: str, g2: str) -> str:
    """B: a gradient ring around the shelf, the bars in the gradient too: light and airy."""
    return (f'<defs>{grad(uid, g1, g2)}</defs>'
            f'<circle cx="32" cy="32" r="28" fill="none" stroke="url(#{uid})" stroke-width="4.5"/>'
            + books(-1.5, f"url(#{uid})", (13.5, 50.5)))


def record(uid: str, g1: str, g2: str) -> str:
    """C: a soft rounded square; two sleeves, a record and a leaning sleeve on the shelf."""
    y0, ink = 44.0, "#fff"
    shapes = [f'<rect x="13" y="{y0 - 24}" width="6" height="24" rx="1.6" fill="{ink}"/>',
              f'<rect x="21" y="{y0 - 28}" width="6" height="28" rx="1.6" fill="{ink}"/>']
    cx, r = 38, 9  # the record stands on the shelf, clear of the sleeves
    cy = y0 - r
    shapes.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{ink}"/>'
                  f'<circle cx="{cx}" cy="{cy}" r="5.8" fill="none" stroke="url(#{uid})" stroke-opacity=".45" '
                  f'stroke-width="1"/><circle cx="{cx}" cy="{cy}" r="2.8" fill="url(#{uid})"/>'
                  f'<circle cx="{cx}" cy="{cy}" r="1" fill="{ink}"/>')
    px = 49.5
    shapes.append(f'<rect x="{px}" y="{y0 - 21}" width="5.5" height="21" rx="1.6" fill="{ink}" '
                  f'transform="rotate(-8 {px} {y0})"/>')
    shapes.append(f'<rect x="10" y="{y0}" width="44" height="3.6" rx="1.8" fill="{ink}"/>')
    return (f'<defs>{grad(uid, g1, g2)}<linearGradient id="{uid}h" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="#fff" stop-opacity=".22"/><stop offset=".55" stop-color="#fff" '
            f'stop-opacity="0"/></linearGradient></defs>'
            f'<rect x="2" y="2" width="60" height="60" rx="17" fill="url(#{uid})"/>'
            f'<rect x="2" y="2" width="60" height="60" rx="17" fill="url(#{uid}h)"/>' + "".join(shapes))


def pierce(uid: str, g1: str, g2: str) -> str:
    """D: a gradient disc with a round opening; the last sleeve leans out of it into the ring."""
    ink, y0 = f"url(#{uid})", 44.0
    lean = 'transform="rotate(10 42 44)"'
    gap = 1.8
    bars = "".join(f'<rect x="{x}" y="{y0 - h}" width="6" height="{h}" rx="1.6" fill="{ink}"/>'
                   for x, h in ((19, 17), (26.5, 21), (34, 14)))
    return (f'<defs>{grad(uid, g1, g2)}<mask id="{uid}m"><rect width="64" height="64" fill="#fff"/>'
            f'<circle cx="31" cy="34" r="19.5" fill="#000"/>'
            f'<rect x="{42 - gap}" y="{y0 - 25 - gap}" width="{6 + 2 * gap}" height="{25 + 2 * gap}" rx="3.4" '
            f'fill="#000" {lean}/></mask></defs>'
            f'<circle cx="32" cy="32" r="30" fill="{ink}" mask="url(#{uid}m)"/>' + bars +
            f'<rect x="42" y="{y0 - 25}" width="6" height="25" rx="1.6" fill="{ink}" {lean}/>'
            f'<rect x="17" y="{y0}" width="27" height="3.6" rx="1.8" fill="{ink}"/>')


def niche(uid: str, g1: str, g2: str) -> str:
    """E: a gradient disc with a shelf compartment cut into it; the sleeves stand inside."""
    ink, y0 = f"url(#{uid})", 44.0
    bars = "".join(f'<rect x="{x}" y="{y0 - h}" width="6" height="{h}" rx="1.6" fill="{ink}"/>'
                   for x, h in ((16.5, 20), (24, 24), (31.5, 15)))
    return (f'<defs>{grad(uid, g1, g2)}<mask id="{uid}m"><rect width="64" height="64" fill="#fff"/>'
            f'<rect x="11.5" y="13" width="41" height="38" rx="10" fill="#000"/></mask></defs>'
            f'<circle cx="32" cy="32" r="30" fill="{ink}" mask="url(#{uid}m)"/>' + bars +
            f'<rect x="42" y="{y0 - 21}" width="6" height="21" rx="1.6" fill="{ink}" transform="rotate(-15 42 44)"/>'
            f'<rect x="15" y="{y0}" width="34" height="3.6" rx="1.8" fill="{ink}"/>')


VARIANTS = {"A": ("Disc", disc), "B": ("Ring", ring), "C": ("Rounded square with a record", record),
            "D": ("Ring, the last sleeve leans out", pierce), "E": ("Ring with a shelf compartment", niche)}
SHOWN = ["D", "E"]  # the variants on the preview page
_count = 0


def svg(variant: str, g1: str, g2: str, size: int) -> str:
    global _count
    _count += 1
    body = VARIANTS[variant][1](f"v{variant}{_count}", g1, g2)
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="{size}" height="{size}">{body}</svg>'


def sidebar(variant: str, theme: dict, g1: str, g2: str) -> str:
    return (f'<div class="side" style="background:{theme["panel"]};color:{theme["text"]}">'
            f'{svg(variant, g1, g2, 30)}<div><b>SceneShelf</b><small style="color:{theme["muted"]}">'
            f'music scene library</small></div></div>')


def page() -> str:
    parts = []
    for key in SHOWN:
        title = VARIANTS[key][0]
        rows = []
        for mode, theme, index in (("Dark", DARK, 0), ("Light", LIGHT, 1)):
            cells = "".join(f'<figure>{svg(key, *colours[index], 64)}<figcaption>{name}</figcaption></figure>'
                            for name, colours in ACCENTS.items())
            g1, g2 = ACCENTS["violet"][index]
            sizes = "".join(f'<span>{svg(key, g1, g2, s)}<i>{s}</i></span>' for s in (16, 24, 32, 128))
            rows.append(f'<div class="mode" style="background:{theme["bg"]};color:{theme["muted"]}">'
                        f'<h3>{mode}</h3><div class="row">{cells}</div>'
                        f'<div class="row sizes">{sizes}{sidebar(key, theme, g1, g2)}</div></div>')
        parts.append(f'<section><h2>{key}: {title}</h2>{"".join(rows)}</section>')
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>SceneShelf logo variants</title>
<style>
body {{ margin: 0; padding: 28px; background: #0b0e18; color: #e7eaf3; font: 14px/1.5 system-ui, sans-serif; }}
h1 {{ margin: 0 0 4px; font-size: 22px; }} h2 {{ margin: 34px 0 10px; font-size: 19px; }}
h3 {{ margin: 0 0 10px; font-size: 12px; text-transform: uppercase; letter-spacing: .5px; }}
.mode {{ padding: 18px 20px; border-radius: 14px; margin-bottom: 10px; }}
.row {{ display: flex; flex-wrap: wrap; gap: 22px; align-items: end; }}
figure {{ margin: 0; text-align: center; }} figcaption {{ font-size: 12px; margin-top: 4px; }}
.sizes {{ margin-top: 18px; }} .sizes span {{ display: grid; justify-items: center; gap: 4px; font-size: 11px; }}
.sizes i {{ font-style: normal; }}
.side {{ display: flex; gap: 10px; align-items: center; padding: 12px 16px; border-radius: 12px; margin-left: 20px; }}
.side b {{ display: block; font-size: 17px; }} .side small {{ font-size: 12px; }}
</style></head><body>
<h1>SceneShelf logo variants</h1>
<p style="color:#8b93ab">Each variant in the six accent colours, dark and light, at small sizes and in the sidebar.</p>
{"".join(parts)}
</body></html>
"""


LOGO = "D"
APP = HERE.parent.parent / "src" / "sceneshelf" / "web"


def logo_file() -> str:
    body = VARIANTS[LOGO][1]("g", *ACCENTS["violet"][0])
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">{body}</svg>\n'


def logo_macro() -> str:
    body = VARIANTS[LOGO][1]("sslogo", "var(--g1, #5d6bf8)", "var(--g2, #8b5cf6)")
    return ("{# Made by marketing/logo-build/build_logo.py: change the drawing there, not here. #}\n"
            "{% macro logo(size=26) -%}\n"
            f'<svg class="logo" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="{{{{ size }}}}" '
            f'height="{{{{ size }}}}" aria-hidden="true">{body}</svg>\n'
            "{%- endmacro %}\n")


if __name__ == "__main__":
    for path, text in ((APP / "static" / "logo.svg", logo_file()), (APP / "templates" / "_logo.html", logo_macro()),
                       (HERE / "preview.html", page())):
        path.write_text(text, encoding="utf-8")
        print(path)
