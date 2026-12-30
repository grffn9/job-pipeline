"""The image's stand-ins for the Microsoft fonts resumes are often set in, which it can't include.

The one-page check is only right when each line breaks, and ends, where Word puts it. So `build`
takes open fonts of the same style (SIL Open Font License), and gives each letter the width it has
in the Microsoft font, narrowing or widening its shape to suit, and each line that font's height.
metrics.json holds those measurements, never any of a Microsoft font's shapes. 65-resume.conf
makes the stand-ins answer to the Microsoft names.

    python build.py build SOURCES OUT      the Dockerfile's fonts stage (needs fonttools)
    python build.py measure FONTS          writes metrics.json again, from C:/Windows/Fonts
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fontTools import subset
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

METRICS = Path(__file__).with_name("metrics.json")
STYLES = {"Regular": (400, False), "Bold": (700, False), "Italic": (400, True),
          "Bold Italic": (700, True)}  # fmt: skip
# Garamond has no bold italic of its own: Word slants the bold, and so does LibreOffice.
MICROSOFT = {
    "Garamond": {"Regular": "GARA.TTF", "Bold": "GARABD.TTF", "Italic": "GARAIT.TTF"},
    "Cambria": {"Regular": "cambria.ttc", "Bold": "cambriab.ttf", "Italic": "cambriai.ttf",
                "Bold Italic": "cambriaz.ttf"},
    "Georgia": {"Regular": "georgia.ttf", "Bold": "georgiab.ttf", "Italic": "georgiai.ttf",
                "Bold Italic": "georgiaz.ttf"},
    # Only its bullet: Word gives a bulleted line this font's height, and LibreOffice doesn't
    # (pages._bullets_as_in_word asks for the stand-in).
    "Symbol": {"Regular": "symbol.ttf"},
}  # fmt: skip
SYMBOLS = {0x2022: 0xF0B7}  # a character: Symbol's own code for it
OPEN = {
    "Garamond": {"Regular": "EBGaramond.ttf", "Bold": "EBGaramond.ttf",
                 "Italic": "EBGaramond-Italic.ttf"},
    "Cambria": {"Regular": "Caladea-Regular.ttf", "Bold": "Caladea-Bold.ttf",
                "Italic": "Caladea-Italic.ttf", "Bold Italic": "Caladea-BoldItalic.ttf"},
    "Georgia": {"Regular": "Gelasio.ttf", "Bold": "Gelasio.ttf", "Italic": "Gelasio-Italic.ttf",
                "Bold Italic": "Gelasio-Italic.ttf"},
    "Symbol": {"Regular": "Gelasio.ttf"},
}  # fmt: skip
# Latin letters, punctuation, currency and the arrows and signs a resume may use.
CHARACTERS = [*range(0x20, 0x7F), *range(0xA0, 0x250), *range(0x1E00, 0x1F00),
              *range(0x2010, 0x2028), *range(0x2030, 0x2040), *range(0x20A0, 0x20C0),
              *range(0x2100, 0x2300)]  # fmt: skip
# What would move a letter from its width (kerning, ligatures: Word uses neither unless told to),
# or was made for the shapes as they were.
_DROPPED = ["GPOS", "GSUB", "GDEF", "BASE", "kern", "fpgm", "prep", "cvt ", "gasp", "hdmx",
            "VDMX", "LTSH", "DSIG", "STAT", "MVAR", "HVAR", "avar", "meta"]  # fmt: skip


def measure(folder: Path) -> dict:
    found: dict = {}
    for family, styles in MICROSOFT.items():
        for style, name in styles.items():
            font = TTFont(folder / name, fontNumber=0)
            em, os2, cmap = font["head"].unitsPerEm, font["OS/2"], font.getBestCmap()
            if family == "Symbol":
                codes = font["cmap"].getcmap(3, 0).cmap
                cmap = {c: codes[code] for c, code in SYMBOLS.items()}
            found.setdefault(family, {})[style] = {
                "em": em,
                "ascent": os2.usWinAscent,
                "descent": os2.usWinDescent,
                "widths": {f"{c:04X}": font["hmtx"][cmap[c]][0] for c in CHARACTERS if c in cmap},
            }
    return found


def _stand_in(source: Path, family: str, style: str, metrics: dict) -> TTFont:
    weight, italic = STYLES[style]
    font = TTFont(source)
    if "fvar" in font:
        font = instancer.instantiateVariableFont(font, {"wght": weight})
    widths = {int(c, 16): width for c, width in metrics["widths"].items()}
    options = subset.Options(layout_features=[], hinting=False, notdef_outline=True)
    cut = subset.Subsetter(options)
    cut.populate(unicodes=widths)
    cut.subset(font)
    for tag in _DROPPED:
        if tag in font:
            del font[tag]
    scale = font["head"].unitsPerEm / metrics["em"]
    _set_widths(font, {c: round(width * scale) for c, width in widths.items()})
    ascent, descent = (round(metrics[side] * scale) for side in ("ascent", "descent"))
    hhea, os2 = font["hhea"], font["OS/2"]
    hhea.ascent, hhea.descent, hhea.lineGap = ascent, -descent, 0
    os2.sTypoAscender, os2.sTypoDescender, os2.sTypoLineGap = ascent, -descent, 0
    os2.usWinAscent, os2.usWinDescent = ascent, descent
    bold = weight == 700
    os2.usWeightClass = weight
    regular = not bold and not italic
    os2.fsSelection = italic * 1 | bold * 32 | regular * 64
    font["head"].macStyle = bold * 1 | italic * 2
    _name(font, f"Resume {family}", style)
    return font


def _set_widths(font: TTFont, widths: dict[int, int]) -> None:
    """Each character on a glyph of its own, as wide as widths says."""
    shapes, glyf, hmtx = font.getGlyphSet(), font["glyf"], font["hmtx"]
    cmap = font.getBestCmap()
    made = {}
    for c, name in cmap.items():
        old, new = hmtx[name][0], widths[c]
        drawn = DecomposingRecordingPen(shapes)
        shapes[name].draw(drawn)
        pen = TTGlyphPen(None)
        drawn.replay(TransformPen(pen, (new / old if old else 1, 0, 0, 1, 0, 0)))
        made[c] = (pen.glyph(), new)
    order = [".notdef"]
    glyphs = {".notdef": glyf[".notdef"]}
    advances = {".notdef": hmtx[".notdef"]}
    for c, (glyph, width) in sorted(made.items()):
        name = f"uni{c:04X}"
        order.append(name)
        glyphs[name] = glyph
        glyph.recalcBounds(glyf)
        advances[name] = (width, getattr(glyph, "xMin", 0))
    font.setGlyphOrder(order)
    glyf.glyphs, glyf.glyphOrder, hmtx.metrics = glyphs, order, advances
    for table in font["cmap"].tables:
        table.cmap = {c: f"uni{c:04X}" for c in table.cmap if c in made}
    font["post"].formatType = 3.0


def _name(font: TTFont, family: str, style: str) -> None:
    names = font["name"]
    keep = {i: names.getDebugName(i) for i in (0, 13, 14)}  # copyright and license
    names.names = []
    full = f"{family} {style}"
    for i, text in {**keep, 1: family, 2: style, 3: full, 4: full, 5: "Version 1.0",
                    6: full.replace(" ", "")}.items():  # fmt: skip
        if text:
            names.setName(text, i, 3, 1, 0x409)


def build(sources: Path, out: Path) -> None:
    metrics = json.loads(METRICS.read_text(encoding="utf-8"))
    out.mkdir(parents=True, exist_ok=True)
    for family, styles in OPEN.items():
        for style, name in styles.items():
            font = _stand_in(sources / name, family, style, metrics[family][style])
            font.save(out / f"Resume{family}-{style.replace(' ', '')}.ttf")


if __name__ == "__main__":
    if sys.argv[1:2] == ["build"] and len(sys.argv) == 4:
        build(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:2] == ["measure"] and len(sys.argv) == 3:
        text = json.dumps(measure(Path(sys.argv[2])), separators=(",", ":"))
        METRICS.write_text(text.replace('},"', '},\n"') + "\n", encoding="utf-8", newline="\n")
    else:
        sys.exit(__doc__)
