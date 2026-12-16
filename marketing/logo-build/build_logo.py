"""Put the two logo drawings of this folder where the pages need them.

    python3 marketing/logo-build/build_logo.py

sceneshelf-neon-logo.svg (icon, wordmark, tagline) and sceneshelf-neon-icon.svg (icon alone) are the final
design and stay untouched. It writes
    src/sceneshelf/web/templates/_logo.html  both inline, so the theme's CSS variables reach them (see .brand
                                             in app.css); the icon's gradient gets its own id, as both are on
                                             one page and a hidden one must not supply the other's colours
    src/sceneshelf/web/static/logo.svg       the icon alone: favicon and README
"""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent.parent / "src" / "sceneshelf" / "web"
LOGO, ICON = HERE / "sceneshelf-neon-logo.svg", HERE / "sceneshelf-neon-icon.svg"


def inline(path: Path, cls: str) -> str:
    return path.read_text(encoding="utf-8").strip().replace("<svg ", f'<svg class="{cls}" ', 1)


if __name__ == "__main__":
    icon = inline(ICON, "logo-icon").replace("sceneshelf-gradient", "sceneshelf-gradient-icon")
    macro = ("{# Made by marketing/logo-build/build_logo.py: change the SVG files there, not here. #}\n"
             "{% macro logo() -%}\n"
             f'{inline(LOGO, "logo-full")}\n{icon}\n'
             "{%- endmacro %}\n")
    (APP / "templates" / "_logo.html").write_text(macro, encoding="utf-8")
    (APP / "static" / "logo.svg").write_bytes(ICON.read_bytes())
