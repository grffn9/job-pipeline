"""docx_page: a .docx read into the page layout the review draws (sizes in points)."""

import zipfile

import pytest

from job_pipeline import docx_page

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
TYPES = (
    '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
    'content-types"><Default Extension="xml" ContentType="application/xml"/></Types>'
)


def docx(tmp_path, body, *, styles="", numbering="", settings="", theme="", name="d.docx"):
    """A .docx whose document body is body, with the other parts given (their inner XML)."""
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", TYPES)
        z.writestr("word/document.xml", f"<w:document {W}><w:body>{body}</w:body></w:document>")
        if styles:
            z.writestr("word/styles.xml", f"<w:styles {W}>{styles}</w:styles>")
        if numbering:
            z.writestr("word/numbering.xml", f"<w:numbering {W}>{numbering}</w:numbering>")
        if settings:
            z.writestr("word/settings.xml", f"<w:settings {W}>{settings}</w:settings>")
        if theme:
            z.writestr("word/theme/theme1.xml", f"<a:theme {A}>{theme}</a:theme>")
    return path


def para(text="", ppr="", rpr=""):
    return f"<w:p><w:pPr>{ppr}</w:pPr><w:r><w:rPr>{rpr}</w:rPr><w:t>{text}</w:t></w:r></w:p>"


def blocks(path):
    return docx_page.read(path)["blocks"]


def test_the_page_has_the_documents_size_and_margins_in_points(tmp_path):
    sect = (
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="720" w:right="1080" w:bottom="720" w:left="1440"/></w:sectPr>'
    )
    page = docx_page.read(docx(tmp_path, para("Hi") + sect))["page"]
    assert page == {"width": 612, "height": 792, "top": 36, "right": 54, "bottom": 36, "left": 72}


def test_a_document_without_a_section_is_a_letter_page_with_inch_margins(tmp_path):
    read = docx_page.read(docx(tmp_path, para("Hi")))
    assert read["page"] == {
        "width": 612, "height": 792, "top": 72, "right": 72, "bottom": 72, "left": 72
    }  # fmt: skip
    assert read["tab"] == 36  # Word's default half-inch tab stops


def test_the_default_tab_stop_comes_from_the_settings(tmp_path):
    path = docx(tmp_path, para("Hi"), settings='<w:defaultTabStop w:val="360"/>')
    assert docx_page.read(path)["tab"] == 18


def test_runs_carry_their_direct_formatting(tmp_path):
    rpr = (
        '<w:rFonts w:ascii="Garamond" w:hAnsi="Garamond"/><w:b/><w:i w:val="1"/>'
        '<w:u w:val="single"/><w:strike/><w:smallCaps/><w:caps w:val="0"/>'
        '<w:color w:val="1F4E79"/><w:sz w:val="32"/><w:vertAlign w:val="superscript"/>'
    )
    [p] = blocks(docx(tmp_path, para("Jane", rpr=rpr)))
    assert p["runs"] == [
        {"text": "Jane", "font": "Garamond", "size": 16, "bold": True, "italic": True,
         "underline": True, "strike": True, "small_caps": True, "color": "1F4E79",
         "valign": "super"}
    ]  # fmt: skip


def test_runs_inherit_from_the_defaults_and_the_paragraph_and_character_styles(tmp_path):
    styles = (
        '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Aptos"/><w:sz w:val="22"/>'
        "</w:rPr></w:rPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:styleId="Base"><w:rPr><w:color w:val="FF0000"/>'
        "</w:rPr></w:style>"
        '<w:style w:type="paragraph" w:styleId="Head"><w:basedOn w:val="Base"/>'
        '<w:pPr><w:jc w:val="center"/></w:pPr><w:rPr><w:b/><w:sz w:val="28"/></w:rPr></w:style>'
        '<w:style w:type="character" w:styleId="Em"><w:rPr><w:i/><w:b w:val="0"/></w:rPr>'
        "</w:style>"
    )
    body = (
        '<w:p><w:pPr><w:pStyle w:val="Head"/></w:pPr><w:r><w:t>Title</w:t></w:r>'
        '<w:r><w:rPr><w:rStyle w:val="Em"/></w:rPr><w:t>sub</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Plain</w:t></w:r></w:p>"
    )
    head, plain = blocks(docx(tmp_path, body, styles=styles))
    assert head["align"] == "center"
    assert head["runs"] == [
        {"text": "Title", "font": "Aptos", "size": 14, "bold": True, "color": "FF0000"},
        {"text": "sub", "font": "Aptos", "size": 14, "italic": True, "color": "FF0000"},
    ]
    assert plain["runs"] == [{"text": "Plain", "font": "Aptos", "size": 11}]


def test_the_default_paragraph_style_applies_without_a_pstyle(tmp_path):
    styles = (
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:pPr><w:spacing w:after="160"/></w:pPr><w:rPr><w:sz w:val="20"/></w:rPr></w:style>'
    )
    [p] = blocks(docx(tmp_path, para("Hi"), styles=styles))
    assert p["after"] == 8 and p["runs"][0]["size"] == 10


def test_theme_fonts_resolve_to_the_themes_typefaces(tmp_path):
    theme = (
        '<a:themeElements><a:fontScheme><a:majorFont><a:latin typeface="Calibri Light"/>'
        '</a:majorFont><a:minorFont><a:latin typeface="Calibri"/></a:minorFont>'
        "</a:fontScheme></a:themeElements>"
    )
    body = para("Body", rpr='<w:rFonts w:asciiTheme="minorHAnsi"/>') + para(
        "Head", rpr='<w:rFonts w:asciiTheme="majorHAnsi"/>'
    )
    body_p, head_p = blocks(docx(tmp_path, body, theme=theme))
    assert body_p["runs"][0]["font"] == "Calibri"
    assert head_p["runs"][0]["font"] == "Calibri Light"


def test_a_run_without_size_or_font_gets_words_defaults(tmp_path):
    [p] = blocks(docx(tmp_path, para("Hi")))
    assert p["runs"] == [{"text": "Hi", "font": "Times New Roman", "size": 10}]
    assert (p["font"], p["size"]) == ("Times New Roman", 10)  # the paragraph mark's


def test_paragraphs_carry_alignment_indents_and_spacing(tmp_path):
    ppr = (
        '<w:jc w:val="both"/><w:ind w:left="720" w:right="360" w:hanging="360"/>'
        '<w:spacing w:before="120" w:after="60" w:line="276" w:lineRule="auto"/>'
    )
    [p] = blocks(docx(tmp_path, para("Hi", ppr=ppr)))
    assert (p["align"], p["left"], p["right"], p["first"]) == ("justify", 36, 18, -18)
    assert (p["before"], p["after"], p["line"], p["rule"]) == (6, 3, 1.15, "auto")


def test_exact_line_spacing_is_in_points(tmp_path):
    ppr = '<w:spacing w:line="252.00000000000003" w:lineRule="exact"/><w:ind w:firstLine="144"/>'
    [p] = blocks(docx(tmp_path, para("Hi", ppr=ppr)))
    assert (p["line"], p["rule"], p["first"]) == (12.6, "exact", 7.2)


def test_direct_indents_override_the_style_one_attribute_at_a_time(tmp_path):
    styles = (
        '<w:docDefaults><w:pPrDefault><w:pPr><w:ind w:left="144"/>'
        '<w:spacing w:before="120"/></w:pPr></w:pPrDefault></w:docDefaults>'
    )
    [p] = blocks(docx(tmp_path, para("Hi", ppr='<w:ind w:firstLine="144"/>'), styles=styles))
    assert (p["left"], p["first"], p["before"]) == (7.2, 7.2, 6)


def test_tabs_and_tab_stops_come_through(tmp_path):
    body = (
        '<w:p><w:pPr><w:tabs><w:tab w:val="center" w:pos="5328"/>'
        '<w:tab w:val="right" w:pos="10512"/><w:tab w:val="clear" w:pos="720"/></w:tabs></w:pPr>'
        "<w:r><w:t>Acme</w:t><w:tab/><w:t>Boston</w:t></w:r><w:r><w:tab/><w:t>2026</w:t></w:r>"
        "</w:p>"
    )
    [p] = blocks(docx(tmp_path, body))
    assert p["tabs"] == [{"pos": 266.4, "align": "center"}, {"pos": 525.6, "align": "right"}]
    assert [r.get("text", "TAB" if r.get("tab") else "?") for r in p["runs"]] == [
        "Acme", "TAB", "Boston", "TAB", "2026"
    ]  # fmt: skip


def test_line_breaks_and_hyperlinked_text_are_kept_and_deleted_text_is_not(tmp_path):
    body = (
        "<w:p><w:r><w:t>one</w:t><w:br/><w:t>two</w:t></w:r>"
        '<w:hyperlink><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>link</w:t></w:r></w:hyperlink>'
        "<w:del><w:r><w:delText>gone</w:delText></w:r></w:del>"
        "<w:ins><w:r><w:t>new</w:t></w:r></w:ins></w:p>"
    )
    [p] = blocks(docx(tmp_path, body))
    texts = [r.get("text", "BR" if r.get("br") else "?") for r in p["runs"]]
    assert texts == ["one", "BR", "two", "link", "new"]
    assert p["runs"][3]["underline"] is True


def test_hidden_text_is_left_out(tmp_path):
    body = (
        "<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>secret</w:t></w:r>"
        "<w:r><w:t>shown</w:t></w:r></w:p>"
    )
    [p] = blocks(docx(tmp_path, body))
    assert [r["text"] for r in p["runs"]] == ["shown"]


def test_a_page_break_splits_the_paragraph_and_page_break_before_is_kept(tmp_path):
    body = (
        '<w:p><w:r><w:t>end</w:t><w:br w:type="page"/><w:t>start</w:t></w:r></w:p>'
        "<w:p><w:pPr><w:pageBreakBefore/></w:pPr><w:r><w:t>next</w:t></w:r></w:p>"
        '<w:p><w:pPr><w:pageBreakBefore w:val="0"/></w:pPr><w:r><w:t>same</w:t></w:r></w:p>'
    )
    got = blocks(docx(tmp_path, body))
    assert [b["kind"] for b in got] == ["p", "break", "p", "break", "p", "p"]
    assert [b["runs"][0]["text"] for b in got if b["kind"] == "p"] == [
        "end", "start", "next", "same"
    ]  # fmt: skip


def test_a_paragraph_border_comes_through_and_nil_borders_do_not(tmp_path):
    ppr = (
        '<w:pBdr><w:top w:val="nil" w:sz="0" w:space="0"/>'
        '<w:bottom w:val="single" w:sz="6" w:space="1" w:color="000000"/></w:pBdr>'
    )
    [p] = blocks(docx(tmp_path, para("EDUCATION", ppr=ppr)))
    assert p["border"] == {"bottom": {"width": 0.75, "space": 1, "color": "000000"}}


def numbering(fmt="bullet", text="●", font="", ind='w:left="720" w:hanging="360"'):
    rpr = f'<w:rPr><w:rFonts w:ascii="{font}"/></w:rPr>' if font else ""
    return (
        f'<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/>'
        f'<w:numFmt w:val="{fmt}"/><w:lvlText w:val="{text}"/><w:pPr><w:ind {ind}/></w:pPr>'
        f"{rpr}</w:lvl>"
        f'<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/>'
        f'<w:lvlText w:val="%2)"/><w:pPr><w:ind w:left="1440" w:hanging="360"/></w:pPr></w:lvl>'
        f'</w:abstractNum><w:num w:numId="5"><w:abstractNumId w:val="0"/></w:num>'
    )


def item(text, level=0, ppr=""):
    num = f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="5"/></w:numPr>'
    return para(text, ppr=num + ppr)


def test_a_bulleted_paragraph_has_its_marker_and_the_lists_indent(tmp_path):
    [p] = blocks(docx(tmp_path, item("Built agents"), numbering=numbering()))
    assert p["marker"]["text"] == "●"
    assert (p["left"], p["first"]) == (36, -18)


def test_symbol_font_bullets_become_plain_bullets(tmp_path):
    path = docx(tmp_path, item("x"), numbering=numbering(text="", font="Symbol"))
    [p] = blocks(path)
    assert p["marker"]["text"] == "•"
    assert p["marker"]["font"] != "Symbol"


def test_numbered_paragraphs_count_and_a_sublevel_restarts(tmp_path):
    body = item("a") + item("b") + item("b1", 1) + item("b2", 1) + item("c") + item("c1", 1)
    got = blocks(docx(tmp_path, body, numbering=numbering(fmt="decimal", text="%1.")))
    assert [p["marker"]["text"] for p in got] == ["1.", "2.", "a)", "b)", "3.", "a)"]


def test_a_paragraphs_own_indent_beats_the_lists(tmp_path):
    path = docx(tmp_path, item("x", ppr='<w:ind w:left="360"/>'), numbering=numbering())
    [p] = blocks(path)
    assert (p["left"], p["first"]) == (18, -18)


def test_a_paragraph_numbered_with_num_id_zero_has_no_marker(tmp_path):
    body = para("x", ppr='<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>')
    [p] = blocks(docx(tmp_path, body, numbering=numbering()))
    assert "marker" not in p


def test_a_table_has_its_column_widths_cells_and_whether_it_has_borders(tmp_path):
    body = (
        '<w:tbl><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4"/></w:tblBorders>'
        '</w:tblPr><w:tblGrid><w:gridCol w:w="2880"/><w:gridCol w:w="5760"/></w:tblGrid>'
        "<w:tr><w:tc><w:p><w:r><w:t>Skills</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Python</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>SQL</w:t></w:r></w:p></w:tc></w:tr>"
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
        "<w:p><w:r><w:t>Both</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:tbl>"
    )
    [table] = blocks(docx(tmp_path, body))
    assert table["kind"] == "table"
    assert table["cols"] == [144, 288] and table["borders"] is True
    first, second = (row["cells"] for row in table["rows"])
    assert [c["span"] for c in first] == [1, 1] and [c["span"] for c in second] == [2]
    assert [[r["text"] for b in c["blocks"] for r in b["runs"]] for c in first] == [
        ["Skills"], ["Python", "SQL"]
    ]  # fmt: skip
    assert table["rows"][0].keys() == {"cells"}  # no flags a row doesn't set


def row(text, trpr=""):
    cell = f"<w:tc><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"
    return f"<w:tr><w:trPr>{trpr}</w:trPr>{cell}</w:tr>"


def test_a_table_marks_its_leading_header_rows_and_only_those(tmp_path):
    rows = row("a", "<w:tblHeader/>") + row("b", '<w:tblHeader w:val="1"/>') + row("c")
    rows += row("d", "<w:tblHeader/>")  # not at the top: Word doesn't repeat it
    [table] = blocks(docx(tmp_path, f"<w:tbl>{rows}</w:tbl>"))
    assert [r.get("header", False) for r in table["rows"]] == [True, True, False, False]


def test_a_header_row_switched_off_is_not_a_header(tmp_path):
    rows = row("a", '<w:tblHeader w:val="0"/>') + row("b")
    [table] = blocks(docx(tmp_path, f"<w:tbl>{rows}</w:tbl>"))
    assert [r.get("header", False) for r in table["rows"]] == [False, False]


def test_a_table_marks_the_rows_that_cannot_split(tmp_path):
    rows = row("a", "<w:cantSplit/>") + row("b") + row("c", '<w:cantSplit w:val="false"/>')
    [table] = blocks(docx(tmp_path, f"<w:tbl>{rows}</w:tbl>"))
    assert [r.get("cant_split", False) for r in table["rows"]] == [True, False, False]


def test_untrusted_font_names_and_colors_are_cleaned(tmp_path):
    rpr = '<w:rFonts w:ascii="Evil&quot;;} body{x:url(y)"/><w:color w:val="red;background:url(x)"/>'
    [p] = blocks(docx(tmp_path, para("x", rpr=rpr)))
    run = p["runs"][0]
    assert run["font"] == "Evil bodyxurly"
    assert "color" not in run


def test_auto_color_is_left_to_the_page(tmp_path):
    [p] = blocks(docx(tmp_path, para("x", rpr='<w:color w:val="auto"/>')))
    assert "color" not in p["runs"][0]


@pytest.mark.parametrize("content", [b"not a zip", None])
def test_a_file_that_is_not_a_word_document_is_refused(tmp_path, content):
    path = tmp_path / "bad.docx"
    if content is None:
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("[Content_Types].xml", TYPES)
            z.writestr("word/document.xml", "<nope/>")
    else:
        path.write_bytes(content)
    with pytest.raises(ValueError):
        docx_page.read(path)


# --- what pagination needs: keeping lines and paragraphs together, and spacing as Word does ---


def test_keep_with_next_keep_lines_and_widow_control_come_through(tmp_path):
    ppr = "<w:keepNext/><w:keepLines/><w:widowControl/>"
    [p] = blocks(docx(tmp_path, para("Heading", ppr=ppr)))
    assert (p["keep_next"], p["keep_lines"], p["widow"]) == (True, True, True)


def test_pagination_flags_come_from_the_style_and_can_be_turned_off(tmp_path):
    styles = (
        '<w:style w:type="paragraph" w:styleId="H"><w:pPr><w:keepNext/><w:keepLines/>'
        "<w:widowControl/></w:pPr></w:style>"
    )
    body = para("Heading", ppr='<w:pStyle w:val="H"/><w:keepLines w:val="0"/>')
    [p] = blocks(docx(tmp_path, body, styles=styles))
    assert (p.get("keep_next"), p.get("keep_lines"), p.get("widow")) == (True, None, True)


def test_a_paragraph_without_pagination_flags_carries_none(tmp_path):
    [p] = blocks(docx(tmp_path, para("Hi")))
    assert not {"keep_next", "keep_lines", "widow", "contextual"} & p.keys()


def test_contextual_spacing_drops_the_space_between_paragraphs_of_the_same_style(tmp_path):
    styles = (
        '<w:style w:type="paragraph" w:styleId="Bullet"><w:pPr><w:contextualSpacing/>'
        '<w:spacing w:before="120" w:after="240"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Body"><w:pPr>'
        '<w:spacing w:before="120" w:after="240"/></w:pPr></w:style>'
    )
    bullet, body = '<w:pStyle w:val="Bullet"/>', '<w:pStyle w:val="Body"/>'
    doc = (
        para("a", ppr=bullet) + para("b", ppr=bullet) + para("c", ppr=bullet) + para("d", ppr=body)
    )
    got = blocks(docx(tmp_path, doc, styles=styles))
    assert [(p["before"], p["after"]) for p in got] == [(6, 0), (0, 0), (0, 12), (6, 12)]


def test_contextual_spacing_only_drops_a_paragraphs_own_space(tmp_path):
    styles = (
        '<w:style w:type="paragraph" w:styleId="S"><w:pPr>'
        '<w:spacing w:before="120" w:after="240"/></w:pPr></w:style>'
    )
    ppr = '<w:pStyle w:val="S"/>'
    doc = para("a", ppr=ppr) + para("b", ppr=ppr + "<w:contextualSpacing/>")
    got = blocks(docx(tmp_path, doc, styles=styles))
    assert [(p["before"], p["after"]) for p in got] == [(6, 12), (0, 12)]


def test_contextual_spacing_does_not_reach_across_a_table(tmp_path):
    ppr = "<w:contextualSpacing/>" + '<w:spacing w:before="120" w:after="240"/>'
    table = "<w:tbl><w:tr><w:tc>" + para("cell") + "</w:tc></w:tr></w:tbl>"
    got = blocks(docx(tmp_path, para("a", ppr=ppr) + table + para("b", ppr=ppr)))
    assert [(b["before"], b["after"]) for b in got if b["kind"] == "p"] == [(6, 12), (6, 12)]


def test_auto_spacing_is_fourteen_points_as_in_word(tmp_path):
    ppr = '<w:spacing w:before="0" w:beforeAutospacing="1" w:after="60" w:afterAutospacing="1"/>'
    [p] = blocks(docx(tmp_path, para("Hi", ppr=ppr)))
    assert (p["before"], p["after"]) == (14, 14)


def test_a_paragraph_split_by_a_page_break_keeps_its_spacing_at_its_ends(tmp_path):
    body = (
        '<w:p><w:pPr><w:spacing w:before="120" w:after="240"/></w:pPr>'
        '<w:r><w:t>end</w:t><w:br w:type="page"/><w:t>start</w:t></w:r></w:p>'
    )
    first, _, second = blocks(docx(tmp_path, body))
    assert (first["before"], first["after"]) == (6, 0)
    assert (second["before"], second["after"]) == (0, 12)


# --- sections ---


def test_non_standard_layouts_read_sections_columns_and_landscape(tmp_path):
    sect1 = (
        '<w:p><w:pPr><w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:cols w:num="2" w:space="720"/></w:sectPr></w:pPr>'
        "<w:r><w:t>Two columns A4</w:t></w:r></w:p>"
    )
    sect2 = (
        "<w:p><w:r><w:t>Landscape appendix</w:t></w:r></w:p>"
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840" w:orient="landscape"/></w:sectPr>'
    )
    path = docx(tmp_path, sect1 + sect2, name="nonstd.docx")
    layout = docx_page.read(path)
    assert len(layout["sections"]) == 2
    s1, s2 = layout["sections"]
    assert s1["columns"] == 2 and s1["column_space"] == 36
    assert s1["width"] == pytest.approx(595.3)
    assert s2["orientation"] == "landscape" and s2["width"] == 792 and s2["height"] == 612


def test_each_section_has_its_span_of_blocks(tmp_path):
    def section(text, break_type=""):
        type_xml = f'<w:type w:val="{break_type}"/>' if break_type else ""
        return para(text, ppr=f"<w:sectPr>{type_xml}</w:sectPr>")

    path = docx(
        tmp_path,
        section("First page") + section("Second page") + para("Third page"),
        name="sectioned.docx",
    )
    layout = docx_page.read(path)
    assert [(s["block_start"], s["block_end"]) for s in layout["sections"]] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]


def test_the_final_section_keeps_its_odd_page_start(tmp_path):
    path = docx(
        tmp_path,
        para("First", ppr="<w:sectPr/>")
        + para("Second")
        + '<w:sectPr><w:type w:val="oddPage"/></w:sectPr>',
    )
    layout = docx_page.read(path)
    assert layout["sections"][-1]["break_type"] == "oddPage"


# --- headers and footers, images and text boxes ---

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)
PNG = b"\x89PNG\r\n\x1a\npixels"


def rels(**targets):
    """A part's relationships, by id; a target that starts http is outside the document."""
    return (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="{rid}" Target="{target}" Type="t"'
            + (' TargetMode="External"/>' if target.startswith("http") else "/>")
            for rid, target in targets.items()
        )
        + "</Relationships>"
    )


def package(tmp_path, body, **parts):
    """A .docx of that body with other parts: path with "/" as "__" and no "word/" -> content."""
    path = tmp_path / "d.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", TYPES)
        z.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}</w:body></w:document>")
        for name, content in parts.items():
            z.writestr(f"word/{name.replace('__', '/')}", content)
    return path


def picture(rid="rId1", cx=914400, cy=457200, frame="inline", attrs="", descr=""):
    """A run holding an image, one inch by half an inch unless it says."""
    return (
        f'<w:r><w:drawing><wp:{frame} {attrs}><wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:docPr id="1" name="p" descr="{descr}"/><a:graphic><a:graphicData><pic:pic>'
        f'<pic:blipFill><a:blip r:embed="{rid}"/></pic:blipFill></pic:pic></a:graphicData>'
        f"</a:graphic></wp:{frame}></w:drawing></w:r>"
    )


def text_box(content):
    """A run holding a text box as Word saves one: a drawing, and the same again as VML."""
    return (
        '<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic>'
        f"<a:graphicData><wps:wsp><wps:txbx><w:txbxContent>{content}</w:txbxContent></wps:txbx>"
        "</wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict><v:textbox><w:txbxContent>{content}</w:txbxContent></v:textbox>"
        "</w:pict></mc:Fallback></mc:AlternateContent></w:r>"
    )


def texts(blocks):
    return ["".join(r.get("text", "") for r in b["runs"]) for b in blocks if b["kind"] == "p"]


def margin_xml(tag, content):
    return f"<w:{tag} {NS}>{content}</w:{tag}>"


def test_the_default_header_and_footer_of_the_bodys_section_are_read(tmp_path):
    body = para("Body") + (
        '<w:sectPr><w:headerReference w:type="first" r:id="r1"/>'
        '<w:headerReference w:type="default" r:id="r2"/><w:footerReference r:id="r3"/>'
        '<w:pgMar w:header="360"/></w:sectPr>'
    )
    layout = docx_page.read(
        package(
            tmp_path, body,
            **{
                "_rels__document.xml.rels": rels(r1="h1.xml", r2="h2.xml", r3="/word/f1.xml"),
                "h1.xml": margin_xml("hdr", para("First page")),
                "h2.xml": margin_xml("hdr", para("Jane Doe")),
                "f1.xml": margin_xml("ftr", para("Page 1")),
            },
        )
    )  # fmt: skip
    assert texts(layout["header"]["blocks"]) == ["Jane Doe"]
    assert texts(layout["footer"]["blocks"]) == ["Page 1"]
    assert (layout["header"]["distance"], layout["footer"]["distance"]) == (18, 36)
    assert texts(layout["blocks"]) == ["Body"]


def test_a_section_without_a_header_has_the_one_before_it(tmp_path):
    first = '<w:sectPr><w:headerReference w:type="default" r:id="r1"/></w:sectPr>'
    body = para("One", ppr=first) + para("Two") + "<w:sectPr/>"
    parts = {
        "_rels__document.xml.rels": rels(r1="h1.xml"),
        "h1.xml": margin_xml("hdr", para("Jane Doe")),
    }
    layout = docx_page.read(package(tmp_path, body, **parts))
    assert texts(layout["header"]["blocks"]) == ["Jane Doe"]
    assert layout["footer"] is None


def test_a_header_that_is_missing_or_damaged_is_left_out(tmp_path):
    body = para("Body") + (
        '<w:sectPr><w:headerReference w:type="default" r:id="r1"/>'
        '<w:footerReference w:type="default" r:id="r2"/></w:sectPr>'
    )
    parts = {"_rels__document.xml.rels": rels(r1="gone.xml", r2="f.xml"), "f.xml": "<nope"}
    layout = docx_page.read(package(tmp_path, body, **parts))
    assert (layout["header"], layout["footer"]) == (None, None)


def test_an_inline_image_is_a_run_of_its_size_in_points(tmp_path):
    body = f"<w:p>{picture(descr='My  photo')}<w:r><w:t>Jane</w:t></w:r></w:p>"
    path = package(tmp_path, body, **{"_rels__document.xml.rels": rels(rId1="media/image1.png")})
    [p] = blocks(path)
    assert p["runs"][0] == {"image": "image1.png", "width": 72, "height": 36, "alt": "My photo"}
    assert p["runs"][1]["text"] == "Jane"


def test_a_headers_image_is_found_through_the_headers_own_relationships(tmp_path):
    body = para("x") + '<w:sectPr><w:headerReference r:id="rId1"/></w:sectPr>'
    parts = {
        "_rels__document.xml.rels": rels(rId1="h.xml"),
        "_rels__h.xml.rels": rels(rId1="media/logo.png"),
        "h.xml": margin_xml("hdr", f"<w:p>{picture()}</w:p>"),
    }
    [p] = docx_page.read(package(tmp_path, body, **parts))["header"]["blocks"]
    assert p["runs"][0]["image"] == "logo.png"


@pytest.mark.parametrize(
    "target",
    [
        "http://evil.example/track.png",
        "../docProps/thumbnail.png",
        "media/../document.xml",
        "media/deeper/image1.png",
        "media/image1.svg",
        "media/image1.emf",
        "media/a&quot;onerror=x.png",
    ],
)
def test_an_image_the_page_may_not_fetch_only_keeps_its_place(tmp_path, target):
    parts = {"_rels__document.xml.rels": rels(rId1=target)}
    [p] = blocks(package(tmp_path, f"<w:p>{picture()}</w:p>", **parts))
    assert p["runs"] == [{"image": None, "width": 72, "height": 36, "alt": ""}]


@pytest.mark.parametrize(("cx", "size"), [(-5, None), ("nan", None), ("x", None), (10**12, 1584)])
def test_an_images_size_is_a_number_a_page_can_hold(tmp_path, cx, size):
    [p] = blocks(package(tmp_path, f"<w:p>{picture(cx=cx)}</w:p>"))
    assert [r["width"] for r in p["runs"]] == ([size] if size else [])


def test_a_floating_image_is_drawn_in_its_line_unless_it_is_behind_the_text(tmp_path):
    drawn, behind = (
        f"<w:p>{picture(frame='anchor', attrs=f'behindDoc={quoted}')}</w:p>"
        for quoted in ("'0'", "'1'")
    )
    first, second = blocks(package(tmp_path, drawn + behind))
    assert len(first["runs"]) == 1 and second["runs"] == []


def test_a_text_boxs_paragraphs_follow_the_paragraph_that_holds_it_once(tmp_path):
    box = text_box(para("Skills") + para("Python"))
    body = f"<w:p><w:r><w:t>Jane Doe</w:t></w:r>{box}</w:p>" + para("Experience")
    got = blocks(package(tmp_path, body))
    assert texts(got) == ["Jane Doe", "Skills", "Python", "Experience"]
    assert [b.get("box", False) for b in got] == [False, True, True, False]


def test_an_older_text_box_and_one_inside_another_keep_their_text(tmp_path):
    def vml(content):
        return (
            "<w:r><w:pict><v:shape><v:textbox><w:txbxContent>"
            f"{content}</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
        )

    inner = f"<w:p><w:r><w:t>outer</w:t></w:r>{vml(para('inner'))}</w:p>"
    assert texts(blocks(package(tmp_path, f"<w:p>{vml(inner)}</w:p>"))) == ["", "outer", "inner"]


def test_a_text_box_leaves_the_spacing_around_it_alone(tmp_path):
    ppr = '<w:contextualSpacing/><w:spacing w:before="120" w:after="240"/>'
    holder = f"<w:p><w:pPr>{ppr}</w:pPr>{text_box(para('side', ppr=ppr) * 200)}</w:p>"
    layout = docx_page.read(package(tmp_path, holder + para("b", ppr=ppr)))
    first, *_, last = layout["blocks"]
    assert (first["after"], last["before"]) == (0, 0)


def test_markup_in_a_document_stays_text(tmp_path):
    evil = "&lt;script&gt;alert(1)&lt;/script&gt;"
    body = f"<w:p>{picture(descr=evil)}{text_box(para(evil))}</w:p>"
    first, second = blocks(package(tmp_path, body))
    assert first["runs"][0]["alt"] == second["runs"][0]["text"] == "<script>alert(1)</script>"


def test_a_document_nested_too_deep_is_refused(tmp_path):
    body = "<w:p>" + "<w:ins>" * 5000 + "</w:ins>" * 5000 + "</w:p>"
    with pytest.raises(ValueError):
        docx_page.read(package(tmp_path, body))


def test_a_part_that_unpacks_to_too_much_is_not_read(tmp_path):
    body = para("x") + '<w:sectPr><w:headerReference r:id="r1"/></w:sectPr>'
    huge = margin_xml("hdr", para("big") + " " * docx_page.MAX_PART)
    parts = {"_rels__document.xml.rels": rels(r1="h.xml"), "h.xml": huge}
    path = package(tmp_path, body, **parts)
    assert path.stat().st_size < 100_000
    assert docx_page.read(path)["header"] is None
    with pytest.raises(ValueError):
        docx_page.read(package(tmp_path, para("x") + " " * docx_page.MAX_PART))


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0jfif", "image/jpeg"),
        (b"GIF89a...", "image/gif"),
        (b"RIFF\x0a\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"BM......", "image/bmp"),
    ],
)
def test_an_images_type_comes_from_its_bytes(tmp_path, data, kind):
    path = package(tmp_path, para("x"), **{"media__image1.png": data})
    assert docx_page.image(path, "image1.png") == (data, kind)


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "gone.png", "../document.xml", "/etc/passwd", "..\\document.xml",
     "sub/image1.png", "image1.png\n", "page.png", "drawing.svg", "bomb.png"],
)  # fmt: skip
def test_nothing_but_a_media_image_is_served(tmp_path, name):
    parts = {
        "media__image1.png": PNG,
        "media__sub__image1.png": PNG,
        "media__page.png": b"<html><script>alert(1)</script>",
        "media__drawing.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        "media__bomb.png": PNG + bytes(docx_page.MAX_IMAGE),
    }
    with pytest.raises(ValueError):
        docx_page.image(package(tmp_path, para("x"), **parts), name)


def test_an_image_whose_zip_entry_lies_about_its_size_is_not_served_whole(tmp_path):
    data = PNG + bytes(docx_page.MAX_IMAGE)
    path = package(tmp_path, para("x"), **{"media__image1.png": data})
    size = len(data).to_bytes(4, "little")
    path.write_bytes(path.read_bytes().replace(size, (64).to_bytes(4, "little")))
    with pytest.raises(ValueError):
        docx_page.image(path, "image1.png")


def test_an_image_packed_in_a_way_word_never_uses_is_not_served(tmp_path):
    path = package(tmp_path, para("x"))
    with zipfile.ZipFile(path, "a", zipfile.ZIP_LZMA) as z:
        z.writestr("word/media/image1.png", PNG)
    with pytest.raises(ValueError):
        docx_page.image(path, "image1.png")


# --- all of a document's text is drawn, or said not to be ---

M = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'


def sdt(content):
    return f"<w:sdt><w:sdtPr/><w:sdtContent>{content}</w:sdtContent></w:sdt>"


def table(*rows):
    return f"<w:tbl><w:tblGrid/>{''.join(rows)}</w:tbl>"


def notes_part(kind, **texts):
    """A footnotes (or endnotes) part with a note of each text, by id ("n1": id 1)."""
    own = "".join(
        f'<w:{kind} w:id="{key[1:]}"><w:p><w:r><w:{kind}Ref/></w:r><w:r><w:t>{text}</w:t></w:r>'
        f"</w:p></w:{kind}>"
        for key, text in texts.items()
    )
    return margin_xml(f"{kind}s", own)


def reference(kind, note_id, attrs=""):
    return f'<w:r><w:{kind}Reference w:id="{note_id}" {attrs}/></w:r>'


def test_rows_and_cells_in_content_controls_are_in_the_table_in_order(tmp_path):
    cell = "<w:tc>{}</w:tc>".format
    wrapped = f"<w:tr>{cell(para('b1'))}{sdt(cell(para('b2')))}</w:tr>"
    body = table(row("a"), sdt(wrapped), f"<w:customXml>{row('c')}</w:customXml>", row("d"))
    layout = docx_page.read(docx(tmp_path, body))
    cells = [[texts(c["blocks"]) for c in r["cells"]] for r in layout["blocks"][0]["rows"]]
    assert cells == [[["a"]], [["b1"], ["b2"]], [["c"]], [["d"]]]
    assert docx_page.text(layout) == "a\nb1 | b2\nc\nd"


def test_the_text_has_headers_footers_nested_tables_and_list_numbers(tmp_path):
    nested = f"<w:tr><w:tc>{para('out')}{table(row('in 1'), row('in 2'))}{para('')}</w:tc></w:tr>"
    body = item("First") + item("Second") + table(nested) + (
        '<w:sectPr><w:headerReference r:id="r1"/><w:footerReference r:id="r2"/></w:sectPr>'
    )  # fmt: skip
    path = package(
        tmp_path, body,
        **{"numbering.xml": margin_xml("numbering", numbering(fmt="decimal", text="%1."))},
        **{"header1.xml": margin_xml("hdr", para("Jane Doe"))},
        **{"footer1.xml": margin_xml("ftr", para("Page foot"))},
        **{"_rels/document.xml.rels": rels(r1="header1.xml", r2="footer1.xml")},
    )  # fmt: skip
    layout = docx_page.read(path)
    assert docx_page.text(layout).split("\n") == [
        "Jane Doe", "1. First", "2. Second", "out in 1 in 2", "Page foot"
    ]  # fmt: skip
    assert layout["notes"] == []


def test_footnotes_and_endnotes_follow_the_document_under_their_numbers(tmp_path):
    body = (
        f"<w:p><w:r><w:t>Grew 5</w:t></w:r>{reference('footnote', 7)}{reference('footnote', 3)}"
        f"{reference('endnote', 1)}</w:p>" + para("Last")
    )
    path = package(
        tmp_path, body,
        **{"footnotes.xml": notes_part("footnote", n3="second [metric]", n7="first", n9="unused")},
        **{"endnotes.xml": notes_part("endnote", n1="at the end")},
    )  # fmt: skip
    layout = docx_page.read(path)
    assert texts(layout["blocks"]) == [
        "Grew 512i", "Last", "1first", "2second [metric]", "iat the end"
    ]  # fmt: skip
    assert all(r["valign"] == "super" for r in layout["blocks"][0]["runs"][1:])
    assert "top" in layout["blocks"][2]["border"]
    assert layout["sections"][-1]["block_end"] == 5
    assert docx_page.text(layout).split("\n") == [
        "Grew 5(note 1)(note 2)(note i)", "Last", "(note 1)first", "(note 2)second [metric]",
        "(note i)at the end",
    ]  # fmt: skip


def test_a_footnote_with_a_sign_of_its_own_takes_no_number(tmp_path):
    own = '<w:r><w:footnoteReference w:customMarkFollows="1" w:id="1"/><w:t>*</w:t></w:r>'
    path = package(
        tmp_path, f"<w:p>{own}{reference('footnote', 2)}</w:p>",
        **{"footnotes.xml": notes_part("footnote", n1="* starred", n2="counted")},
    )  # fmt: skip
    assert texts(blocks(path)) == ["*1", "* starred", "1counted"]


def test_a_footnote_that_refers_to_another_or_itself_is_read_once(tmp_path):
    inner = "x</w:t></w:r>" + "".join(reference("footnote", n) for n in (1, 2)) + "<w:r><w:t>"
    parts = {"footnotes.xml": notes_part("footnote", n1=inner, n2="y")}
    path = package(tmp_path, f"<w:p>{reference('footnote', 1)}</w:p>", **parts)
    assert texts(blocks(path)) == ["1", "1x12", "2y"]


def test_a_footnote_whose_text_is_missing_is_noted(tmp_path):
    path = package(tmp_path, f"<w:p>{reference('footnote', 1)}</w:p>")
    assert docx_page.read(path)["notes"] == ["The text of footnote 1 is missing."]


def test_an_equations_text_is_shown_and_noted_in_a_paragraph_or_out_of_one(tmp_path):
    def math(*said):
        return f"<m:oMath {M}>" + "".join(f"<m:r><m:t>{t}</m:t></m:r>" for t in said) + "</m:oMath>"

    body = f"<w:p>{math('x', '=', '2')}</w:p><m:oMathPara {M}>{math('y')}</m:oMathPara>"
    layout = docx_page.read(package(tmp_path, body))
    assert texts(layout["blocks"]) == ["x = 2", "y"]
    [note] = layout["notes"]
    assert "Equations" in note and docx_page.text(layout).endswith(f"\nNote: {note}")


def test_ruby_text_follows_what_it_is_set_above_in_brackets(tmp_path):
    ruby = (
        "<w:r><w:ruby><w:rubyPr/><w:rt><w:r><w:t>reading</w:t></w:r></w:rt>"
        "<w:rubyBase><w:r><w:t>base</w:t></w:r></w:rubyBase></w:ruby></w:r>"
    )
    assert texts(blocks(docx(tmp_path, f"<w:p>{ruby}</w:p>"))) == ["base(reading)"]


@pytest.mark.parametrize(
    "wrap",
    [
        "<mc:AlternateContent><mc:Choice Requires='w14'>{}</mc:Choice><mc:Fallback><w:p/>"
        "</mc:Fallback></mc:AlternateContent>",
        "<mc:AlternateContent><mc:Fallback>{}</mc:Fallback></mc:AlternateContent>",
    ],
)
def test_alternate_content_around_blocks_and_rows_is_read(tmp_path, wrap):
    body = wrap.format(para("a")) + table(wrap.format(row("b")))
    assert docx_page.text(docx_page.read(package(tmp_path, body))) == "a\nb"


def test_alternate_content_in_a_paragraph_with_only_a_fallback_is_read(tmp_path):
    run = "<w:r><w:t>kept</w:t></w:r>"
    alt = f"<mc:AlternateContent><mc:Fallback>{run}</mc:Fallback></mc:AlternateContent>"
    assert texts(blocks(package(tmp_path, f"<w:p>{alt}</w:p>"))) == ["kept"]


@pytest.mark.parametrize(
    "content",
    [
        '<w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData uri="http://schemas.'
        'openxmlformats.org/drawingml/2006/chart"/></a:graphic></wp:inline></w:drawing></w:r></w:p>',
        '<w:p><w:r><w:pict><v:shape><v:textpath string="DRAFT"/></v:shape></w:pict></w:r></w:p>',
        "<w:p><w:r><w:object/></w:r></w:p>",
        '<w:altChunk r:id="r1"/>',
    ],
    ids=["chart", "WordArt", "embedded file", "inserted file"],
)
def test_what_cannot_be_shown_is_noted_once(tmp_path, content):
    [note] = docx_page.read(package(tmp_path, content * 2))["notes"]
    assert "shown" in note


def test_headers_and_footers_that_are_not_drawn_are_noted_with_their_text(tmp_path):
    body = para("Body") + (
        '<w:sectPr><w:headerReference w:type="first" r:id="r1"/>'
        '<w:headerReference r:id="r2"/><w:headerReference w:type="even" r:id="r3"/>'
        '<w:footerReference w:type="first" r:id="gone"/><w:titlePg/></w:sectPr>'
    )
    layout = docx_page.read(
        package(
            tmp_path, body,
            **{"header1.xml": margin_xml("hdr", para("Jane Doe") + para("[phone]"))},
            **{"header2.xml": margin_xml("hdr", para("Page two"))},
            **{"header3.xml": margin_xml("hdr", para("never shown"))},
            **{
                "_rels/document.xml.rels": rels(
                    r1="header1.xml", r2="header2.xml", r3="header3.xml"
                )
            },
        )
    )  # fmt: skip
    assert layout["notes"] == [
        "The first page's header isn't drawn. It says: Jane Doe / [phone]",
        "The first page's footer couldn't be read.",
    ]


def test_a_document_cut_for_its_length_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(docx_page, "MAX_BLOCKS", 2)
    path = docx(tmp_path, para("a") * 3)
    layout = docx_page.read(path)
    assert len(layout["blocks"]) == 2 and "too long" in layout["notes"][0]


def overridden(*overrides, start=1):
    return numbering(fmt="decimal", text="%1.").replace(
        "</w:num>", f'<w:lvlOverride w:ilvl="0">{"".join(overrides)}</w:lvlOverride></w:num>'
    ).replace('<w:start w:val="1"/>', f'<w:start w:val="{start}"/>', 1)  # fmt: skip


LEVEL = (
    '<w:lvl w:ilvl="0"><w:start w:val="3"/><w:numFmt w:val="upperRoman"/>'
    '<w:lvlText w:val="(%1)"/></w:lvl>'
)


@pytest.mark.parametrize(
    "given,markers",
    [
        (overridden('<w:startOverride w:val="5"/>'), ["5.", "6."]),
        (overridden(LEVEL), ["(III)", "(IV)"]),
        (overridden('<w:startOverride w:val="5"/>', LEVEL), ["(V)", "(VI)"]),
        (overridden('<w:startOverride w:val="1e300"/>'), ["1.", "2."]),
    ],
    ids=["start", "format", "both", "absurd"],
)
def test_a_lists_own_start_and_format_are_followed(tmp_path, given, markers):
    got = blocks(docx(tmp_path, item("a") + item("b"), numbering=given))
    assert [p["marker"]["text"] for p in got] == markers


def test_a_sublevel_before_any_item_of_the_level_above_has_that_levels_start(tmp_path):
    given = overridden(start=5).replace('w:val="%2)"', 'w:val="%1.%2"')
    [p] = blocks(docx(tmp_path, item("a", 1), numbering=given))
    assert p["marker"]["text"] == "5.a"


@pytest.mark.parametrize("code", ["D83D", "1", "-5", "110000", "F" * 30, "x"])
def test_a_symbol_that_is_no_character_is_left_out(tmp_path, code):
    run = f'<w:r><w:t>Jane</w:t><w:sym w:font="Arial" w:char="{code}"/><w:t> Doe</w:t></w:r>'
    (p,) = blocks(docx(tmp_path, f"<w:p>{run}</w:p>"))
    assert [r["text"] for r in p["runs"]] == ["Jane Doe"]


def test_fonts_counts_the_characters_each_font_sets(tmp_path):
    def rpr(font):
        return f'<w:rFonts w:ascii="{font}"/>'

    cell = para("In a cell", rpr=rpr("Arial"))
    body = (
        para("Jane Doe", rpr=rpr("Garamond"))
        + para(" ", rpr=rpr("Unused"))
        + f"<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>"
    )
    assert docx_page.fonts(docx(tmp_path, body)) == {"Garamond": 7, "Arial": 7}
