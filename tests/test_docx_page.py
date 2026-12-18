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


# --- multi-page CVs and non-standard layouts requested by field conventions ---


def test_single_page_defaults_are_preserved(tmp_path):
    policy = docx_page.resolve_layout()
    assert policy["max_pages"] == 1
    assert policy["allow_multipage"] is False
    assert policy["allow_nonstandard"] is False

    one_page = docx(tmp_path, para("Short resume"), name="one.docx")
    assert docx_page.check_layout(one_page)["ok"] is True

    two_pages = docx(
        tmp_path,
        '<w:p><w:r><w:t>Page 1</w:t><w:br w:type="page"/><w:t>Page 2</w:t></w:r></w:p>',
        name="two.docx",
    )
    checked = docx_page.check_layout(two_pages)
    assert checked["ok"] is False
    assert checked["pages"] == 2
    assert checked["max_pages"] == 1


@pytest.mark.parametrize("convention", ["academic", "cv", "federal", "design", "europass"])
def test_field_conventions_allow_multipage_cvs(tmp_path, convention):
    three_pages = docx(
        tmp_path,
        para("Page 1")
        + "<w:p><w:pPr><w:pageBreakBefore/></w:pPr><w:r><w:t>Page 2</w:t></w:r></w:p>"
        + "<w:p><w:pPr><w:pageBreakBefore/></w:pPr><w:r><w:t>Page 3</w:t></w:r></w:p>",
        name=f"{convention}.docx",
    )
    checked = docx_page.check_layout(three_pages, convention=convention)
    assert checked["ok"] is True
    assert checked["pages"] == 3
    assert checked["allow_multipage"] is True


def test_eu_convention_sets_a4_and_two_page_default(tmp_path):
    policy = docx_page.resolve_layout("eu")
    assert policy["max_pages"] == 2
    assert policy["allow_multipage"] is True
    assert policy["allow_nonstandard"] is True
    assert policy["page"]["width"] == pytest.approx(docx_page.A4["width"])
    assert policy["page"]["height"] == pytest.approx(docx_page.A4["height"])

    three_pages = docx(
        tmp_path,
        '<w:p><w:r><w:t>1</w:t><w:br w:type="page"/><w:t>2</w:t>'
        '<w:br w:type="page"/><w:t>3</w:t></w:r></w:p>',
        name="eu3.docx",
    )
    assert docx_page.check_layout(three_pages, convention="eu")["ok"] is False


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

    assert docx_page.check_layout(path)["ok"] is False
    assert docx_page.check_layout(path, convention="design")["ok"] is True
    custom = {"non_standard": True, "multipage": True}
    assert docx_page.check_layout(path, convention=custom)["ok"] is True


def test_section_breaks_count_toward_a_cvs_page_limit(tmp_path):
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
    checked = docx_page.check_layout(layout, convention="eu")
    assert checked["pages"] == 3
    assert checked["ok"] is False


def test_continuous_section_break_does_not_start_another_page(tmp_path):
    path = docx(
        tmp_path,
        para("First", ppr="<w:sectPr/>") + para("Second") + '<w:sectPr><w:type w:val="continuous"/>'
        '<w:pgSz w:w="11906" w:h="16838"/></w:sectPr>',
    )
    layout = docx_page.read(path)
    assert docx_page.estimate_pages(layout) == 1


def test_section_uses_its_own_page_height_for_estimation(tmp_path):
    # The first section fits its short content; the second has much less room.
    path = docx(
        tmp_path,
        para("First", ppr="<w:sectPr/>")
        + para("Second") * 8
        + '<w:sectPr><w:type w:val="continuous"/><w:pgSz w:w="12240" w:h="2880"/>'
        '<w:pgMar w:top="1320" w:bottom="1320"/></w:sectPr>',
    )
    assert docx_page.estimate_pages(docx_page.read(path)) == 2


def test_final_sections_odd_page_start_counts_the_skipped_page(tmp_path):
    path = docx(
        tmp_path,
        para("First", ppr="<w:sectPr/>")
        + para("Second")
        + '<w:sectPr><w:type w:val="oddPage"/></w:sectPr>',
    )
    layout = docx_page.read(path)
    assert layout["sections"][-1]["break_type"] == "oddPage"
    checked = docx_page.check_layout(layout, convention="eu")
    assert checked["pages"] == 3
    assert checked["ok"] is False


def test_three_columns_of_content_fit_on_two_physical_pages(tmp_path):
    tall = '<w:spacing w:line="10000" w:lineRule="exact"/>'
    path = docx(
        tmp_path,
        para("One", ppr=tall)
        + para("Two", ppr=tall)
        + para("Three", ppr=tall)
        + '<w:sectPr><w:cols w:num="2"/></w:sectPr>',
    )
    checked = docx_page.check_layout(path, convention="eu")
    assert checked["pages"] == 2
    assert checked["ok"] is True
