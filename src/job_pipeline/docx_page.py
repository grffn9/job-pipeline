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
auto spacing are worked out here. Every sheet gets the default header and footer of the body's
section. An image is drawn in its line at its size, a floating one too, and a text box's
paragraphs come after the paragraph it is anchored to: neither is placed where Word puts it.
The layout only names an image; image() reads its bytes, from word/media/ alone.
"""

from __future__ import annotations

import math
import posixpath
import re
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_PIC = "{http://schemas.openxmlformats.org/drawingml/2006/picture}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

# Word's own defaults for what a document doesn't say: a Letter page with one-inch margins,
# half-inch tab stops and 10 pt Times New Roman.
LETTER = {"width": 612, "height": 792, "top": 72, "right": 72, "bottom": 72, "left": 72}
A4 = {"width": 595.3, "height": 841.9, "top": 72, "right": 72, "bottom": 72, "left": 72}
LEGAL = {"width": 612, "height": 1008, "top": 72, "right": 72, "bottom": 72, "left": 72}
DEFAULT_TAB = 36
DEFAULT_FONT = "Times New Roman"
DEFAULT_SIZE = 10
DEFAULT_MAX_PAGES = 1
MAX_BLOCKS = 5000  # a document longer than this is cut: the review is a preview, not a reader
MAX_MARGIN_BLOCKS = 100  # the same for a header or footer, which is drawn on every sheet
MARGIN_DISTANCE = 36  # a header's or footer's distance from the page's edge, unless it says

# The most a part may unpack to: a small zip can hold gigabytes of zeros (a zip bomb).
MAX_PART = 16 * 1024 * 1024
MAX_IMAGE = 16 * 1024 * 1024
MEDIA = "word/media/"
_IMAGE_NAME = re.compile(r"\w[\w .\-]{0,127}", re.ASCII)  # a plain file name: no folders
# The images a browser draws and that can't hold script, by how their bytes start. An SVG can
# hold script, and no browser draws Word's EMF and WMF: none of those is ever served.
_IMAGE_STARTS = (
    (re.compile(rb"\x89PNG\r\n\x1a\n"), "image/png"),
    (re.compile(rb"\xff\xd8\xff"), "image/jpeg"),
    (re.compile(rb"GIF8[79]a"), "image/gif"),
    (re.compile(rb"RIFF....WEBP", re.DOTALL), "image/webp"),
    (re.compile(rb"BM"), "image/bmp"),
)
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_EMU = 12700  # the units a drawing is measured in, to a point
_MAX_SIDE = 1584  # points: 22 inches, the largest page Word allows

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
    default tab stop, blocks: [paragraph | table | {kind: "break"}], header and footer: {blocks,
    distance: from the page's edge} or None}, in points. ValueError when it isn't a Word
    document."""
    try:
        with zipfile.ZipFile(path) as z:
            z.getinfo("[Content_Types].xml")
            root = ElementTree.fromstring(_unpacked(z, "word/document.xml", MAX_PART))
            parts = {
                name: _part(z, f"word/{name}.xml")
                for name in ("styles", "numbering", "settings", "theme/theme1")
            }
            rels = _rels(z, "word/document.xml")
            margins = {
                side: _margin_part(z, root.find(f"{_W}body"), side, rels)
                for side in ("header", "footer")
            }
    except _UNREADABLE as e:
        raise ValueError(f"Not a readable .docx: {Path(path).name} ({e})") from e
    if root.tag != f"{_W}document":
        raise ValueError(f"Not a readable .docx: {Path(path).name} (no w:document)")
    body = root.find(f"{_W}body")
    doc = _Document(parts)
    doc.media = _media(rels)
    try:
        marked_blocks = doc.blocks(body, section_markers=True) if body is not None else []
        drawn_margins = {side: _margin(doc, body, side, part) for side, part in margins.items()}
    except RecursionError as e:  # nested deeper than any real document
        raise ValueError(f"Not a readable .docx: {Path(path).name} (nested too deep)") from e
    sections = _sections(body, marked_blocks)
    blocks = [block for block in marked_blocks if block["kind"] != "section"]
    page = {k: sections[0][k] for k in LETTER} if sections else dict(LETTER)
    return {
        "page": page,
        "tab": doc.default_tab,
        "blocks": blocks[:MAX_BLOCKS],
        "sections": sections,
    } | drawn_margins


def image(path: Path, name: str) -> tuple[bytes, str]:
    """The bytes and content type of the image called name in a .docx's word/media/: a type a
    browser draws and can't run, told from the bytes, whatever the name says. ValueError when
    it has no such image, or one too big to show."""
    if not _IMAGE_NAME.fullmatch(name):
        raise ValueError("no such image in the document")
    try:
        with zipfile.ZipFile(path) as z:
            data = _unpacked(z, MEDIA + name, MAX_IMAGE)
    except _UNREADABLE as e:
        raise ValueError("no such image in the document") from e
    for start, kind in _IMAGE_STARTS:
        if start.match(data):
            return data, kind
    raise ValueError("not an image the page can show")


def _unpacked(z: zipfile.ZipFile, name: str, limit: int) -> bytes:
    """A part's bytes. BadZipFile when it unpacks to more than limit, whatever size the zip
    says it has, or is packed in a way no .docx is."""
    info = z.getinfo(name)
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise zipfile.BadZipFile(f"{name} is packed in an unknown way")
    if info.file_size <= limit:
        with z.open(info) as part:
            data = part.read(limit + 1)
        if len(data) <= limit:
            return data
    raise zipfile.BadZipFile(f"{name} is too big")


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    """The parts of the package that part refers to, by relationship id; never a link outside."""
    folder, name = posixpath.split(part)
    root = _part(z, f"{folder}/_rels/{name}.rels")
    found = {}
    for rel in root.findall(f"{_REL}Relationship") if root is not None else ():
        rid, target = rel.get("Id"), rel.get("Target")
        if rid and target and rel.get("TargetMode", "Internal") == "Internal":
            found[rid] = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
    return found


def _media(rels: dict[str, str]) -> dict[str, str]:
    """The names in word/media/ of the images rels refers to that image() may serve, by id."""
    names = {rid: part.removeprefix(MEDIA) for rid, part in rels.items() if part.startswith(MEDIA)}
    return {
        rid: name
        for rid, name in names.items()
        if _IMAGE_NAME.fullmatch(name) and name.lower().endswith(_IMAGE_SUFFIXES)
    }


def _margin_part(
    z: zipfile.ZipFile, body: ElementTree.Element | None, side: str, rels: dict[str, str]
) -> tuple[ElementTree.Element, dict[str, str]] | None:
    """The default header (or footer: side) of the body's section and the images it refers to.
    A section that names none has the one of the section before it, as in Word."""
    for sect in reversed(_section_properties(body)):
        for ref in sect.findall(f"{_W}{side}Reference"):
            if (_attr(ref, "type") or "default") == "default":
                name = rels.get(ref.get(f"{_R}id") or "", "")
                root = _part(z, name) if name else None
                return None if root is None else (root, _media(_rels(z, name)))
    return None


def _section_properties(body: ElementTree.Element | None) -> list[ElementTree.Element]:
    """Each section's w:sectPr in order, the body's own last."""
    if body is None:
        return []
    return [*body.findall(f"{_W}p/{_W}pPr/{_W}sectPr"), *body.findall(f"{_W}sectPr")]


def _margin(
    doc: _Document,
    body: ElementTree.Element | None,
    side: str,
    part: tuple[ElementTree.Element, dict[str, str]] | None,
) -> dict | None:
    """What the page draws in each sheet's top (or bottom) margin: {blocks, distance}."""
    if part is None:
        return None
    root, doc.media = part
    distance = _num(_section_properties(body)[-1].find(f"{_W}pgMar"), side)
    return {
        "blocks": doc.blocks(root)[:MAX_MARGIN_BLOCKS],
        "distance": _pt(distance)
        if distance is not None and 0 <= distance <= 31680
        else MARGIN_DISTANCE,
    }


def _part(z: zipfile.ZipFile, name: str) -> ElementTree.Element | None:
    """An optional part of the package: None when it isn't there or can't be read."""
    try:
        return ElementTree.fromstring(_unpacked(z, name, MAX_PART))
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


def _section(sect: ElementTree.Element | None) -> dict:
    """One section's page size, margins, orientation, and column layout in points."""
    sec: dict = dict(LETTER)
    size = sect.find(f"{_W}pgSz") if sect is not None else None
    margins = sect.find(f"{_W}pgMar") if sect is not None else None
    for key, elem, name in (
        ("width", size, "w"), ("height", size, "h"), ("top", margins, "top"),
        ("right", margins, "right"), ("bottom", margins, "bottom"), ("left", margins, "left"),
    ):  # fmt: skip
        value = _num(elem, name)
        if value is not None and 0 <= value <= 31680:  # at most 22 inches, as Word allows
            sec[key] = _pt(abs(value))
    orient = (_attr(size, "orient") or "").lower()
    if orient == "landscape" and sec["width"] < sec["height"]:
        sec["width"], sec["height"] = sec["height"], sec["width"]
    sec["orientation"] = "landscape" if sec["width"] > sec["height"] else "portrait"
    cols = sect.find(f"{_W}cols") if sect is not None else None
    col_num = _num(cols, "num")
    col_space = _num(cols, "space")
    sec["columns"] = max(1, int(col_num)) if col_num is not None and col_num >= 1 else 1
    sec["column_space"] = _pt(col_space) if col_space is not None and col_space >= 0 else 36.0
    return sec


def _page(sect: ElementTree.Element | None) -> dict:
    sec = _section(sect)
    return {k: sec[k] for k in LETTER}


def _sections(body: ElementTree.Element | None, blocks: list[dict]) -> list[dict]:
    """Section layouts, their block spans, and how each section starts."""
    found: list[dict] = []
    start = 0
    offset = 0
    for block in blocks:
        if block["kind"] == "section":
            found.append(
                _section(block["properties"])
                | {"block_start": start, "block_end": offset, "break_type": block["break_type"]}
            )
            start = offset
        else:
            offset += 1
    body_sect = body.find(f"{_W}sectPr") if body is not None else None
    if body_sect is not None or not found or start < offset:
        break_type = _attr(body_sect.find(f"{_W}type"), "val") if body_sect is not None else None
        found.append(
            _section(body_sect)
            | {"block_start": start, "block_end": offset, "break_type": break_type}
        )
    return found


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
        self.media: dict[str, str] = {}  # the images of the part being read (_media)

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

    def blocks(self, parent: ElementTree.Element, *, section_markers: bool = False) -> list[dict]:
        """The paragraphs, tables and page breaks in parent, with contextual spacing applied:
        a paragraph that has it loses its space before (after) when the paragraph before
        (after) it has the same style, as in Word. A table between them ends the run."""
        out = list(self._blocks(parent, section_markers=section_markers))
        last: dict | None = None
        for block in out:
            if block["kind"] == "table" and not block.get("box"):
                last = None
            if block["kind"] != "p":
                continue
            style, contextual = block.pop("_style"), block.pop("_contextual")
            if block.get("box"):  # a text box stands apart from the paragraphs around it
                continue
            if last is not None and last[0] == style:
                if last[1]:
                    last[2]["after"] = 0
                if contextual:
                    block["before"] = 0
            last = (style, contextual, block)
        return out

    def _blocks(
        self, parent: ElementTree.Element, *, section_markers: bool = False
    ) -> Iterator[dict]:
        for child in parent:
            if child.tag == f"{_W}p":
                yield from self.paragraph(child)
                sect = child.find(f"{_W}pPr/{_W}sectPr")
                if section_markers and sect is not None:
                    kind = _attr(sect.find(f"{_W}type"), "val") or "nextPage"
                    yield {"kind": "section", "properties": sect, "break_type": kind}
            elif child.tag == f"{_W}tbl":
                yield self.table(child)
            elif child.tag in (f"{_W}sdt", f"{_W}sdtContent", f"{_W}customXml"):
                yield from self._blocks(child, section_markers=section_markers)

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
        boxes: list[_TextBox] = []
        for run in self.runs(p, self.base_rpr | style_rpr):
            if isinstance(run, _TextBox):
                boxes.append(run)
            elif run is _PAGE_BREAK:  # one paragraph: its space before and after stay at its ends
                yield shape | {"runs": _joined(runs), "after": 0}
                yield {"kind": "break"}
                shape = {k: v for k, v in shape.items() if k != "marker"} | {"before": 0}
                runs = []
            else:
                runs.append(run)
        yield shape | {"runs": _joined(runs)}
        for box in boxes:
            for block in self._blocks(box.content):
                if block["kind"] != "break":  # one in a text box doesn't break the page
                    yield block | {"box": True}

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
        for child in _known(r):
            tag = child.tag.removeprefix(_W)
            if tag in ("drawing", "pict"):
                yield from self.drawing(child)
            elif tag == "t":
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

    def drawing(self, elem: ElementTree.Element) -> Iterator[dict | object]:
        """A w:drawing's picture (or a w:pict's nothing), then each text box in it. A picture
        behind the text (a background, a watermark) would push the text down, so it is left
        out."""
        for frame in elem:
            pic = frame.find(f"{_A}graphic/{_A}graphicData/{_PIC}pic")
            if pic is None or (frame.get("behindDoc") or "0").lower() not in _OFF:
                continue
            extent = frame.find(f"{_WP}extent")
            width, height = (_side(extent, name) for name in ("cx", "cy"))
            if width and height:
                blip = pic.find(f"{_PIC}blipFill/{_A}blip")
                rid = blip.get(f"{_R}embed") if blip is not None else None
                about = frame.find(f"{_WP}docPr")
                alt = " ".join((about.get("descr") or "").split()) if about is not None else ""
                yield {
                    "image": self.media.get(rid or ""),  # None: a type the page can't show
                    "width": width,
                    "height": height,
                    "alt": alt[:300],
                }
        for content in _text_boxes(elem):
            yield _TextBox(content)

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


@dataclass
class _TextBox:
    """A text box met in a paragraph's runs: its content is drawn after the paragraph."""

    content: ElementTree.Element


def _known(parent: ElementTree.Element) -> Iterator[ElementTree.Element]:
    """parent's children, with each mc:AlternateContent replaced by what is in its first
    choice, or in its fallback when it has none: never both, which say the same thing twice."""
    for child in parent:
        if child.tag == f"{_MC}AlternateContent":
            chosen = child.find(f"{_MC}Choice")
            if chosen is None:
                chosen = child.find(f"{_MC}Fallback")
            if chosen is not None:
                yield from _known(chosen)
        else:
            yield child


def _text_boxes(elem: ElementTree.Element) -> Iterator[ElementTree.Element]:
    """The content of each text box in a drawing, but not of those inside another's."""
    for child in _known(elem):
        if child.tag == f"{_W}txbxContent":
            yield child
        else:
            yield from _text_boxes(child)


def _side(extent: ElementTree.Element | None, name: str) -> float:
    """A drawing's width or height in points, at most a page's; 0 when it has none."""
    try:
        value = float(extent.get(name) or 0) / _EMU if extent is not None else 0
    except ValueError:
        return 0
    return round(min(value, _MAX_SIDE), 2) if value > 0 else 0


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


# --- field conventions & multi-page / non-standard layout support ---

_PAGE_SIZES = {"letter": LETTER, "a4": A4, "legal": LEGAL}

_FIELD_CONVENTIONS: dict[str, dict] = {
    "academic": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "academia": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "academic_cv": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "cv": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "research": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "faculty": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "medical": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "federal": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "government": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "usajobs": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "eu": {
        "allow_multipage": True,
        "max_pages": 2,
        "allow_nonstandard": True,
        "page_size": "a4",
    },
    "european": {
        "allow_multipage": True,
        "max_pages": 2,
        "allow_nonstandard": True,
        "page_size": "a4",
    },
    "uk": {
        "allow_multipage": True,
        "max_pages": 2,
        "allow_nonstandard": True,
        "page_size": "a4",
    },
    "international": {
        "allow_multipage": True,
        "max_pages": 2,
        "allow_nonstandard": True,
        "page_size": "a4",
    },
    "europass": {
        "allow_multipage": True,
        "max_pages": None,
        "allow_nonstandard": True,
        "page_size": "a4",
    },
    "design": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "creative": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "portfolio": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "architecture": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "non_standard": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "nonstandard": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "multi_column": {"allow_multipage": True, "max_pages": None, "allow_nonstandard": True},
    "landscape": {
        "allow_multipage": True,
        "max_pages": None,
        "allow_nonstandard": True,
        "orientation": "landscape",
    },
}


def resolve_layout(
    convention: str | Mapping | None = None,
    *,
    kind: str = "resume",
    max_pages: int | None = None,
) -> dict:
    """Resolve page-count and layout policy for a document, preserving single-page defaults
    unless a field convention or explicit option requests a multi-page CV or non-standard layout."""
    policy: dict = {
        "convention": convention if isinstance(convention, str) else "custom" if convention else "",
        "kind": kind,
        "max_pages": DEFAULT_MAX_PAGES,
        "allow_multipage": False,
        "allow_nonstandard": False,
        "page": dict(LETTER),
        "columns": 1,
        "orientation": "portrait",
    }
    if isinstance(convention, str):
        key = convention.strip().lower().replace("-", "_").replace(" ", "_")
        preset = _FIELD_CONVENTIONS.get(key)
        if preset:
            policy["allow_multipage"] = bool(preset.get("allow_multipage", False))
            policy["max_pages"] = preset.get("max_pages", DEFAULT_MAX_PAGES)
            policy["allow_nonstandard"] = bool(preset.get("allow_nonstandard", False))
            if size_name := preset.get("page_size"):
                policy["page"] = dict(_PAGE_SIZES.get(size_name, LETTER))
            if orient := preset.get("orientation"):
                policy["orientation"] = orient
                if orient == "landscape" and policy["page"]["width"] < policy["page"]["height"]:
                    policy["page"]["width"], policy["page"]["height"] = (
                        policy["page"]["height"],
                        policy["page"]["width"],
                    )
    elif isinstance(convention, Mapping):
        if "multipage" in convention or "allow_multipage" in convention:
            allow = bool(convention.get("allow_multipage", convention.get("multipage")))
            policy["allow_multipage"] = allow
            if allow and "max_pages" not in convention:
                policy["max_pages"] = None
        if "max_pages" in convention:
            limit = convention["max_pages"]
            policy["max_pages"] = None if limit is None else max(1, int(limit))
            if policy["max_pages"] is None or policy["max_pages"] > 1:
                policy["allow_multipage"] = True
        if "non_standard" in convention or "allow_nonstandard" in convention:
            policy["allow_nonstandard"] = bool(
                convention.get("allow_nonstandard", convention.get("non_standard"))
            )
        if size_name := str(convention.get("page_size") or "").lower():
            if size_name in _PAGE_SIZES:
                policy["page"] = dict(_PAGE_SIZES[size_name])
                if size_name != "letter":
                    policy["allow_nonstandard"] = True
        if "columns" in convention:
            policy["columns"] = max(1, int(convention["columns"]))
            if policy["columns"] > 1:
                policy["allow_nonstandard"] = True
        if orient := str(convention.get("orientation") or "").lower():
            if orient in ("portrait", "landscape"):
                policy["orientation"] = orient
                if orient == "landscape":
                    policy["allow_nonstandard"] = True
                    if policy["page"]["width"] < policy["page"]["height"]:
                        policy["page"]["width"], policy["page"]["height"] = (
                            policy["page"]["height"],
                            policy["page"]["width"],
                        )

    if max_pages is not None:
        policy["max_pages"] = max(1, int(max_pages))
        if policy["max_pages"] > 1:
            policy["allow_multipage"] = True
    elif convention is None and kind.strip().lower() == "cv":
        policy["allow_multipage"] = True
        policy["max_pages"] = None
        policy["allow_nonstandard"] = True

    return policy


def _block_height(block: Mapping, page_width: float) -> float:
    """Rough vertical height of a single block in points for page-count estimation."""
    if block.get("box"):  # a text box floats beside the text: it takes no room of its own
        return 0.0
    if block.get("kind") == "table":
        total = 0.0
        for row in block.get("rows", []):
            cell_heights = [
                sum(_block_height(b, page_width) for b in cell.get("blocks", []))
                for cell in row.get("cells", [])
            ]
            total += max(cell_heights, default=14.0) + 4.0
        return total
    size = float(block.get("size") or DEFAULT_SIZE)
    rule = block.get("rule", "auto")
    line = float(block.get("line") or 1.0)
    line_pt = line if rule in ("exact", "atLeast") else size * max(line, 1.0) * 1.15
    text = "".join(r.get("text", "") for r in block.get("runs", []) if "text" in r)
    breaks = sum(1 for r in block.get("runs", []) if r.get("br"))
    usable = max(72.0, page_width - float(block.get("left", 0)) - float(block.get("right", 0)))
    chars_per_line = max(10.0, usable / max(size * 0.5, 1.0))
    lines = max(1, math.ceil(len(text) / chars_per_line)) + breaks
    return float(block.get("before", 0)) + lines * line_pt + float(block.get("after", 0))


def estimate_pages(layout: Mapping) -> int:
    """Estimate pages using each section's size, block span, and section break."""
    blocks = layout.get("blocks", [])
    sections = layout.get("sections") or [
        (layout.get("page") or LETTER) | {"block_start": 0, "block_end": len(blocks)}
    ]
    pages_used = 1
    y = 0.0
    for index, sec in enumerate(sections):
        if index:
            break_type = str(sec.get("break_type") or "nextPage").lower()
            if break_type != "continuous":
                pages_used += 1
                if break_type == "oddpage" and pages_used % 2 == 0:
                    pages_used += 1
                elif break_type == "evenpage" and pages_used % 2:
                    pages_used += 1
                y = 0.0
        column = 0
        room = max(72.0, float(sec["height"]) - float(sec["top"]) - float(sec["bottom"]))
        available_width = float(sec["width"]) - float(sec["left"]) - float(sec["right"])
        columns = max(1, int(sec.get("columns", 1)))
        width = max(
            72.0,
            (available_width - (columns - 1) * float(sec.get("column_space", 36))) / columns,
        )
        start = max(0, int(sec.get("block_start", 0)))
        end = max(start, int(sec.get("block_end", len(blocks))))
        for block in blocks[start:end]:
            if block.get("kind") == "break":
                pages_used += 1
                column = 0
                y = 0.0
                continue
            h = _block_height(block, width)
            if y > 0 and y + h > room:
                column += 1
                if column == columns:
                    pages_used += 1
                    column = 0
                y = 0.0
            while h > room:
                h -= room
                column += 1
                if column == columns:
                    pages_used += 1
                    column = 0
            y += h
    return pages_used


def _is_nonstandard_section(sec: Mapping) -> bool:
    standard_size = (
        abs(sec["width"] - LETTER["width"]) < 1 and abs(sec["height"] - LETTER["height"]) < 1
    )
    return (
        not standard_size or sec.get("orientation") == "landscape" or int(sec.get("columns", 1)) > 1
    )


def check_layout(
    path_or_layout: Path | Mapping,
    *,
    convention: str | Mapping | None = None,
    kind: str = "resume",
    max_pages: int | None = None,
    page_count: int | None = None,
) -> dict:
    """Check whether a .docx (or read() layout) satisfies the resolved field-convention policy."""
    layout = (
        read(path_or_layout) if isinstance(path_or_layout, (str, Path)) else dict(path_or_layout)
    )
    policy = resolve_layout(convention, kind=kind, max_pages=max_pages)
    pages_used = page_count if page_count is not None else estimate_pages(layout)
    sections = layout.get("sections") or [layout.get("page") or LETTER]

    violations: list[str] = []
    limit = policy["max_pages"]
    if limit is not None and pages_used > limit:
        violations.append(f"page count {pages_used} exceeds limit of {limit}")
    if not policy["allow_nonstandard"] and (
        len(sections) > 1 or any(_is_nonstandard_section(sec) for sec in sections)
    ):
        violations.append("non-standard layout is not allowed under single-page default")

    return {
        "ok": not violations,
        "pages": pages_used,
        "max_pages": limit,
        "allow_multipage": policy["allow_multipage"],
        "allow_nonstandard": policy["allow_nonstandard"],
        "violations": violations,
        "layout": layout,
    }
