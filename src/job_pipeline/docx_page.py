"""A packet .docx read into the page layout the review draws, so the preview looks like the
document does in Word without an exporter on the server: the page's size and margins, each
paragraph's alignment, indents, spacing, tab stops, borders and list marker, and each run's
font, size and emphasis, all in points. ui_files/app.js (docxPages) lays it out as white pages.

Read with the standard library alone, like apply.docx_text. The file is the agent's work, so it
is untrusted: what goes to the page is plain data (numbers, flags, text), font names keep only
letters, digits, spaces and hyphens, and a color is six hex digits or left out. The page sets
every one of them as a style property or text, never as markup.

It is a close preview, not Word's own layout: lines break where the browser breaks them, with
the fonts the viewer has, and pages break between those lines as Word's rules say (keep with
next, keep lines together, widow control: the flags each paragraph carries; a table's header
rows and rows that can't split: the flags each row carries). Contextual and
auto spacing are worked out here. Images, text boxes, headers and footers are left out.
"""

from __future__ import annotations

import math
import re
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"

# Word's own defaults for what a document doesn't say: a Letter page with one-inch margins,
# half-inch tab stops and 10 pt Times New Roman.
LETTER = {"width": 612, "height": 792, "top": 72, "right": 72, "bottom": 72, "left": 72}
DEFAULT_TAB = 36
DEFAULT_FONT = "Times New Roman"
DEFAULT_SIZE = 10
MAX_BLOCKS = 5000  # a document longer than this is cut: the review is a preview, not a reader

# Everything a damaged or unusual zip can raise while reading (as apply.docx_text).
_UNREADABLE = (
    OSError,
    zipfile.BadZipFile,
    KeyError,
    ElementTree.ParseError,
    zlib.error,
    EOFError,
    RuntimeError,
    NotImplementedError,
)

_ALIGN = {"left": "left", "start": "left", "center": "center", "right": "right", "end": "right",
          "both": "justify", "distribute": "justify"}  # fmt: skip
_TAB_ALIGN = {"left": "left", "start": "left", "center": "center", "right": "right",
              "end": "right", "decimal": "decimal", "num": "left"}  # fmt: skip
_FLAGS = {"b": "bold", "i": "italic", "strike": "strike", "dstrike": "strike", "caps": "caps",
          "smallCaps": "small_caps", "vanish": "vanish"}  # fmt: skip
_OFF = {"0", "false", "off", "none"}
# The on/off paragraph properties pagination needs, by the key each is read into.
_SWITCHES = {"pageBreakBefore": "break_before", "keepNext": "keep_next", "keepLines": "keep_lines",
             "widowControl": "widow", "contextualSpacing": "contextual"}  # fmt: skip
AUTO_SPACING = 14  # the space Word puts before or after a paragraph whose spacing is "auto"
_HEX = re.compile(r"[0-9A-Fa-f]{6}")
_FONT_JUNK = re.compile(r"[^\w \-]+")

# Bullets drawn in a symbol font: their private-use characters, as plain text characters.
_SYMBOL_FONTS = {"symbol", "wingdings", "wingdings 2", "wingdings 3", "webdings"}
_SYMBOLS = {0xF0B7: "•", 0xF0A7: "▪", 0xF06E: "■", 0xF0A8: "□",
            0xF0FC: "✓", 0xF0D8: "➢", 0xF076: "❖", 0xF0B2: "◊",
            0x00B7: "•"}  # fmt: skip


def read(path: Path) -> dict:
    """The page layout of a .docx: {page: {width, height, top, right, bottom, left}, tab: the
    default tab stop, blocks: [paragraph | table | {kind: "break"}]}, in points. ValueError
    when it isn't a Word document."""
    try:
        with zipfile.ZipFile(path) as z:
            z.getinfo("[Content_Types].xml")
            root = ElementTree.fromstring(z.read("word/document.xml"))
            parts = {
                name: _part(z, f"word/{name}.xml")
                for name in ("styles", "numbering", "settings", "theme/theme1")
            }
    except _UNREADABLE as e:
        raise ValueError(f"Not a readable .docx: {Path(path).name} ({e})") from e
    if root.tag != f"{_W}document":
        raise ValueError(f"Not a readable .docx: {Path(path).name} (no w:document)")
    body = root.find(f"{_W}body")
    doc = _Document(parts)
    blocks = doc.blocks(body) if body is not None else []
    return {
        "page": _page(body.find(f"{_W}sectPr") if body is not None else None),
        "tab": doc.default_tab,
        "blocks": blocks[:MAX_BLOCKS],
    }


def _part(z: zipfile.ZipFile, name: str) -> ElementTree.Element | None:
    """An optional part of the package: None when it isn't there or can't be read."""
    try:
        return ElementTree.fromstring(z.read(name))
    except _UNREADABLE:
        return None


# --- values ---


def _attr(elem: ElementTree.Element | None, name: str) -> str | None:
    return None if elem is None else elem.get(f"{_W}{name}")


def _num(elem: ElementTree.Element | None, name: str) -> float | None:
    """A finite number attribute, or None."""
    raw = _attr(elem, name)
    try:
        value = float(raw) if raw is not None else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def _switch(elem: ElementTree.Element | None, name: str) -> bool:
    """Whether elem has the on/off property name switched on (present, val not off)."""
    child = elem.find(f"{_W}{name}") if elem is not None else None
    if child is None:
        return False
    val = _attr(child, "val")
    return val is None or val.lower() not in _OFF


def _pt(twips: float, places: int = 2) -> float:
    return round(twips / 20, places)


def _font(name: str | None) -> str | None:
    """A font name safe to hand the page: letters, digits, spaces and hyphens only."""
    if not name:
        return None
    clean = " ".join(_FONT_JUNK.sub("", name).split())[:64]
    return clean or None


def _color(value: str | None) -> str | None:
    return value if value and _HEX.fullmatch(value) else None


def _page(sect: ElementTree.Element | None) -> dict:
    page = dict(LETTER)
    size = sect.find(f"{_W}pgSz") if sect is not None else None
    margins = sect.find(f"{_W}pgMar") if sect is not None else None
    for key, elem, name in (
        ("width", size, "w"), ("height", size, "h"), ("top", margins, "top"),
        ("right", margins, "right"), ("bottom", margins, "bottom"), ("left", margins, "left"),
    ):  # fmt: skip
        value = _num(elem, name)
        if value is not None and 0 <= value <= 31680:  # at most 22 inches, as Word allows
            page[key] = _pt(abs(value))
    return page


# --- properties: each w:rPr / w:pPr read into a flat dict, merged key by key ---


def _rpr(elem: ElementTree.Element | None, theme: dict[str, str]) -> dict:
    """What a w:rPr sets, as {font, size, bold, italic, underline, strike, caps, small_caps,
    color, valign, vanish}; a key it doesn't mention is left out."""
    out: dict = {}
    if elem is None:
        return out
    for child in elem:
        tag = child.tag.removeprefix(_W)
        val = _attr(child, "val")
        if tag in _FLAGS:
            out[_FLAGS[tag]] = val is None or val.lower() not in _OFF
        elif tag == "u":
            out["underline"] = val is None or val.lower() not in _OFF
        elif tag == "rFonts":
            themed = _attr(child, "asciiTheme") or _attr(child, "hAnsiTheme")
            name = theme.get(themed[:5]) if themed else None
            name = name or _attr(child, "ascii") or _attr(child, "hAnsi")
            if name:
                out["font"] = name
        elif tag == "sz":
            size = _num(child, "val")
            if size is not None and 0 < size <= 3276:
                out["size"] = round(size / 2, 2)
        elif tag == "color":
            out["color"] = _color(val)
        elif tag == "vertAlign":
            out["valign"] = {"superscript": "super", "subscript": "sub"}.get(val or "")
    return out


def _ppr(elem: ElementTree.Element | None) -> dict:
    """What a w:pPr sets: align, left, right, first, before, after, line, rule, tabs ({pos:
    align, "clear" to take one away}), border ({side: {...} or None}), num ((numId, ilvl)),
    style, and the switches: break_before, keep_next, keep_lines, widow and contextual."""
    out: dict = {}
    if elem is None:
        return out
    for child in elem:
        tag = child.tag.removeprefix(_W)
        if tag == "pStyle":
            out["style"] = _attr(child, "val")
        elif tag == "jc":
            if (align := _ALIGN.get(_attr(child, "val") or "")) is not None:
                out["align"] = align
        elif tag == "ind":
            for key, names in (("left", ("left", "start")), ("right", ("right", "end"))):
                for name in names:
                    if (value := _num(child, name)) is not None:
                        out[key] = _pt(value)
                        break
            if (hanging := _num(child, "hanging")) is not None:
                out["first"] = -_pt(hanging)
            elif (first := _num(child, "firstLine")) is not None:
                out["first"] = _pt(first)
        elif tag == "spacing":
            for key in ("before", "after"):
                auto = _attr(child, f"{key}Autospacing")
                if auto is not None and auto.lower() not in _OFF:
                    out[key] = AUTO_SPACING
                elif (value := _num(child, key)) is not None and value >= 0:
                    out[key] = _pt(value)
            line, rule = _num(child, "line"), _attr(child, "lineRule") or "auto"
            if line is not None and line > 0:
                if rule == "auto":
                    out["line"], out["rule"] = round(line / 240, 3), "auto"
                else:
                    out["line"] = _pt(line)
                    out["rule"] = "exact" if rule == "exact" else "atLeast"
        elif tag == "tabs":
            tabs = out.setdefault("tabs", {})
            for tab in child.findall(f"{_W}tab"):
                pos, kind = _num(tab, "pos"), _attr(tab, "val") or "left"
                if pos is not None:
                    tabs[_pt(pos)] = "clear" if kind == "clear" else _TAB_ALIGN.get(kind)
        elif tag == "pBdr":
            border = out.setdefault("border", {})
            for side in ("top", "bottom"):
                edge = child.find(f"{_W}{side}")
                if edge is not None:
                    border[side] = _edge(edge)
        elif tag == "numPr":
            num_id = _attr(child.find(f"{_W}numId"), "val")
            level = _num(child.find(f"{_W}ilvl"), "val")
            out["num"] = (num_id, int(level) if level is not None else 0)
        elif tag in _SWITCHES:
            val = _attr(child, "val")
            out[_SWITCHES[tag]] = val is None or val.lower() not in _OFF
    return out


def _edge(edge: ElementTree.Element) -> dict | None:
    kind = (_attr(edge, "val") or "").lower()
    if kind in ("", "nil", "none"):
        return None
    size = _num(edge, "sz") or 4
    return {
        "width": round(max(size, 2) / 8, 2),
        "space": _num(edge, "space") or 0,
        "color": _color(_attr(edge, "color")) or "000000",
    }


def _merge_ppr(base: dict, over: dict) -> dict:
    """base with over's settings on top; tab stops and borders merge stop by stop."""
    out = {**base, **over}
    if "tabs" in base and "tabs" in over:
        out["tabs"] = {**base["tabs"], **over["tabs"]}
    if "border" in base and "border" in over:
        out["border"] = {**base["border"], **over["border"]}
    return out


# --- the document ---


class _Document:
    """A document's styles, list definitions and theme fonts, and the counters of its lists."""

    def __init__(self, parts: dict[str, ElementTree.Element | None]):
        theme = parts["theme/theme1"]
        self.theme = {}
        if theme is not None:
            for kind in ("major", "minor"):
                latin = theme.find(f".//{_A}{kind}Font/{_A}latin")
                if latin is not None and latin.get("typeface"):
                    self.theme[kind] = latin.get("typeface")
        settings = parts["settings"]
        tab = _num(settings.find(f"{_W}defaultTabStop"), "val") if settings is not None else None
        self.default_tab = _pt(tab) if tab and tab > 0 else DEFAULT_TAB
        self._styles(parts["styles"])
        self._numbering(parts["numbering"])
        self.counts: dict[str, dict[int, int]] = {}

    def _styles(self, styles: ElementTree.Element | None) -> None:
        self.styles: dict[str, ElementTree.Element] = {}
        self.default_style = None
        self.base_ppr: dict = {}
        self.base_rpr: dict = {"font": DEFAULT_FONT, "size": DEFAULT_SIZE}
        if styles is None:
            return
        defaults = styles.find(f"{_W}docDefaults")
        if defaults is not None:
            self.base_rpr |= _rpr(defaults.find(f"{_W}rPrDefault/{_W}rPr"), self.theme)
            self.base_ppr = _ppr(defaults.find(f"{_W}pPrDefault/{_W}pPr"))
        for style in styles.findall(f"{_W}style"):
            sid = _attr(style, "styleId")
            if sid:
                self.styles[sid] = style
                if _attr(style, "type") == "paragraph" and _attr(style, "default") in ("1", "true"):
                    self.default_style = sid

    def _chain(self, sid: str | None) -> list[ElementTree.Element]:
        """The style and those it's based on, base first."""
        chain: list[ElementTree.Element] = []
        while sid and sid in self.styles and len(chain) < 20:
            style = self.styles[sid]
            if style in chain:
                break
            chain.append(style)
            sid = _attr(style.find(f"{_W}basedOn"), "val")
        return chain[::-1]

    def _style(self, sid: str | None) -> tuple[dict, dict]:
        """A paragraph or character style's (pPr, rPr), with what it's based on."""
        ppr: dict = {}
        rpr: dict = {}
        for style in self._chain(sid):
            ppr = _merge_ppr(ppr, _ppr(style.find(f"{_W}pPr")))
            rpr |= _rpr(style.find(f"{_W}rPr"), self.theme)
        return ppr, rpr

    def _numbering(self, numbering: ElementTree.Element | None) -> None:
        self.levels: dict[str, dict[int, ElementTree.Element]] = {}
        if numbering is None:
            return
        abstract = {}
        for definition in numbering.findall(f"{_W}abstractNum"):
            levels = {}
            for lvl in definition.findall(f"{_W}lvl"):
                level = _num(lvl, "ilvl")
                if level is not None:
                    levels[int(level)] = lvl
            abstract[_attr(definition, "abstractNumId")] = levels
        for num in numbering.findall(f"{_W}num"):
            ref = _attr(num.find(f"{_W}abstractNumId"), "val")
            if ref in abstract:
                self.levels[_attr(num, "numId")] = abstract[ref]

    # blocks

    def blocks(self, parent: ElementTree.Element) -> list[dict]:
        """The paragraphs, tables and page breaks in parent, with contextual spacing applied:
        a paragraph that has it loses its space before (after) when the paragraph before
        (after) it has the same style, as in Word. A table between them ends the run."""
        out = list(self._blocks(parent))
        last: dict | None = None
        for block in out:
            if block["kind"] == "table":
                last = None
            if block["kind"] != "p":
                continue
            style, contextual = block.pop("_style"), block.pop("_contextual")
            if last is not None and last[0] == style:
                if last[1]:
                    last[2]["after"] = 0
                if contextual:
                    block["before"] = 0
            last = (style, contextual, block)
        return out

    def _blocks(self, parent: ElementTree.Element) -> Iterator[dict]:
        for child in parent:
            if child.tag == f"{_W}p":
                yield from self.paragraph(child)
            elif child.tag == f"{_W}tbl":
                yield self.table(child)
            elif child.tag in (f"{_W}sdt", f"{_W}sdtContent", f"{_W}customXml"):
                yield from self._blocks(child)

    def paragraph(self, p: ElementTree.Element) -> Iterator[dict]:
        direct_elem = p.find(f"{_W}pPr")
        direct = _ppr(direct_elem)
        style_ppr, style_rpr = self._style(direct.get("style") or self.default_style)
        ppr = _merge_ppr(self.base_ppr, style_ppr)
        num = direct.get("num") or ppr.get("num")
        lvl = self.levels.get(num[0], {}).get(num[1]) if num else None
        if lvl is not None:
            ppr = _merge_ppr(ppr, _ppr(lvl.find(f"{_W}pPr")))
        ppr = _merge_ppr(ppr, direct)
        mark_elem = direct_elem.find(f"{_W}rPr") if direct_elem is not None else None
        mark = self.base_rpr | style_rpr | _rpr(mark_elem, self.theme)
        shape = _shape(ppr, mark)
        if lvl is not None:
            shape["marker"] = self.marker(num, lvl, mark)
        # for blocks(): the style contextual spacing compares, taken off before the page
        shape["_style"] = direct.get("style") or self.default_style
        shape["_contextual"] = bool(ppr.get("contextual"))
        if ppr.get("break_before"):
            yield {"kind": "break"}
        runs: list[dict] = []
        for run in self.runs(p, self.base_rpr | style_rpr):
            if run is _PAGE_BREAK:  # one paragraph: its space before and after stay at its ends
                yield shape | {"runs": _joined(runs), "after": 0}
                yield {"kind": "break"}
                shape = {k: v for k, v in shape.items() if k != "marker"} | {"before": 0}
                runs = []
            else:
                runs.append(run)
        yield shape | {"runs": _joined(runs)}

    def runs(self, parent: ElementTree.Element, base: dict) -> Iterator[dict | object]:
        for child in parent:
            tag = child.tag
            if tag == f"{_W}r":
                yield from self.run(child, base)
            elif tag in (f"{_W}del", f"{_W}moveFrom", f"{_W}pPr", f"{_MC}Fallback"):
                continue
            else:  # hyperlinks, insertions, fields, content controls: their runs
                yield from self.runs(child, base)

    def run(self, r: ElementTree.Element, base: dict) -> Iterator[dict | object]:
        direct = r.find(f"{_W}rPr")
        rstyle = _attr(direct.find(f"{_W}rStyle"), "val") if direct is not None else None
        props = base | self._style(rstyle)[1] | _rpr(direct, self.theme)
        if props.get("vanish"):
            return
        style = _run_style(props)
        for child in r:
            tag = child.tag.removeprefix(_W)
            if tag == "t":
                yield {"text": child.text or ""} | style
            elif tag == "tab":
                yield {"tab": True}
            elif tag in ("br", "cr"):
                yield _PAGE_BREAK if _attr(child, "type") == "page" else {"br": True}
            elif tag == "noBreakHyphen":
                yield {"text": "‑"} | style
            elif tag == "sym":
                char = _symbol(_attr(child, "char"))
                if char:
                    yield {"text": char} | style

    def marker(self, num: tuple, lvl: ElementTree.Element, mark: dict) -> dict:
        """A list paragraph's number or bullet, counted from the ones before it."""
        num_id, level = num
        counts = self.counts.setdefault(num_id, {})
        start = _num(lvl.find(f"{_W}start"), "val")
        counts[level] = counts.get(level, int(start if start is not None else 1) - 1) + 1
        for deeper in [k for k in counts if k > level]:
            del counts[deeper]
        fmt = _attr(lvl.find(f"{_W}numFmt"), "val") or "decimal"
        text = _attr(lvl.find(f"{_W}lvlText"), "val") or ""
        props = mark | _rpr(lvl.find(f"{_W}rPr"), self.theme)
        if fmt == "bullet":
            font = (props.get("font") or "").lower()
            if font in _SYMBOL_FONTS or any(0xF000 <= ord(c) <= 0xF0FF for c in text):
                text = "".join(_SYMBOLS.get(ord(c), "•") for c in text) or "•"
                props = props | {"font": mark.get("font")}
        else:
            levels = self.levels.get(num_id, {})

            def number(m: re.Match) -> str:
                at = int(m.group(1)) - 1
                other = levels.get(at)
                kind = _attr(other.find(f"{_W}numFmt"), "val") if other is not None else fmt
                return _format(counts.get(at, 1), kind or "decimal")

            text = re.sub(r"%([1-9])", number, text)
        suffix = _attr(lvl.find(f"{_W}suff"), "val") or "tab"
        return {"text": text, "suffix": suffix} | _run_style(props)

    def table(self, tbl: ElementTree.Element) -> dict:
        """{kind: "table", cols: widths, borders, rows: [{cells: [{span, blocks}], header,
        cant_split}]}: header marks the rows Word repeats atop each page the table runs onto
        (those marked from the first row on), cant_split a row Word keeps whole on one page;
        each flag only when on."""
        props = tbl.find(f"{_W}tblPr")
        sid = _attr(props.find(f"{_W}tblStyle"), "val") if props is not None else None
        borders = None
        for source in [props, *[s.find(f"{_W}tblPr") for s in self._chain(sid)][::-1]]:
            edges = source.find(f"{_W}tblBorders") if source is not None else None
            if edges is not None:
                borders = any(_edge(edge) for edge in edges)
                break
        cols = [_pt(_num(col, "w") or 0) for col in tbl.findall(f"{_W}tblGrid/{_W}gridCol")]
        rows = []
        heading = True  # header rows repeat only while they run on from the table's top
        for tr in tbl.findall(f"{_W}tr"):
            cells = []
            for tc in tr.findall(f"{_W}tc"):
                span = _num(tc.find(f"{_W}tcPr/{_W}gridSpan"), "val")
                cells.append(
                    {"span": max(1, int(span or 1)), "blocks": self.blocks(tc)[:MAX_BLOCKS]}
                )
            row: dict = {"cells": cells}
            trpr = tr.find(f"{_W}trPr")
            heading = heading and _switch(trpr, "tblHeader")
            if heading:
                row["header"] = True
            if _switch(trpr, "cantSplit"):
                row["cant_split"] = True
            rows.append(row)
        return {"kind": "table", "cols": cols, "borders": bool(borders), "rows": rows}


_PAGE_BREAK = object()


def _shape(ppr: dict, mark: dict) -> dict:
    """A paragraph's own layout, as the page draws it."""
    tabs = sorted((pos, kind) for pos, kind in ppr.get("tabs", {}).items() if kind != "clear")
    shape = {
        "kind": "p",
        "align": ppr.get("align", "left"),
        "left": ppr.get("left", 0),
        "right": ppr.get("right", 0),
        "first": ppr.get("first", 0),
        "before": ppr.get("before", 0),
        "after": ppr.get("after", 0),
        "line": ppr.get("line", 1),
        "rule": ppr.get("rule", "auto"),
        "tabs": [{"pos": pos, "align": kind} for pos, kind in tabs if kind],
        "font": _font(mark.get("font")) or DEFAULT_FONT,
        "size": mark.get("size", DEFAULT_SIZE),
    }
    border = {side: edge for side, edge in ppr.get("border", {}).items() if edge}
    if border:
        shape["border"] = border
    for key in ("keep_next", "keep_lines", "widow"):  # only when on, as the page reads them
        if ppr.get(key):
            shape[key] = True
    return shape


def _run_style(props: dict) -> dict:
    """A run's look as the page gets it: font and size always, the rest only when set."""
    style = {"font": _font(props.get("font")) or DEFAULT_FONT,
             "size": props.get("size", DEFAULT_SIZE)}  # fmt: skip
    for key in ("bold", "italic", "underline", "strike", "caps", "small_caps"):
        if props.get(key):
            style[key] = True
    if color := _color(props.get("color")):
        style["color"] = color
    if props.get("valign"):
        style["valign"] = props["valign"]
    return style


def _joined(runs: list[dict]) -> list[dict]:
    """Runs with adjacent text of the same look joined into one."""
    out: list[dict] = []
    for run in runs:
        last = out[-1] if out else None
        if (
            last is not None
            and "text" in run
            and "text" in last
            and {k: v for k, v in run.items() if k != "text"}
            == {k: v for k, v in last.items() if k != "text"}
        ):
            out[-1] = last | {"text": last["text"] + run["text"]}
        else:
            out.append(run)
    return out


def _symbol(code: str | None) -> str:
    try:
        point = int(code or "", 16)
    except ValueError:
        return ""
    return _SYMBOLS.get(point, "•") if 0xF000 <= point <= 0xF0FF else chr(point)


_ROMAN = [(1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
          (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]  # fmt: skip


def _format(n: int, kind: str) -> str:
    """A list number in its format: 3 as "3", "c", "C", "iii" or "III"."""
    if kind in ("lowerLetter", "upperLetter") and n > 0:
        letter = chr(ord("a") + (n - 1) % 26) * ((n - 1) // 26 + 1)
        return letter.upper() if kind == "upperLetter" else letter
    if kind in ("lowerRoman", "upperRoman") and 0 < n < 4000:
        out, rest = "", n
        for value, numeral in _ROMAN:
            while rest >= value:
                out, rest = out + numeral, rest - value
        return out.upper() if kind == "upperRoman" else out
    if kind == "decimalZero":
        return f"{n:02d}"
    return str(n)
