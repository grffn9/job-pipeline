"""The review's drawn Word page (app.js drawPages) in a real browser: where its pages break.

The page is served from ui_files through Playwright's request routing (no server, no network),
and each document is read with docx_page as the review reads it. The documents use exact line
spacing, so where Word breaks their pages is arithmetic, whatever fonts the browser has: a
Letter page with one-inch margins has 648 pt for text, which holds 25 lines of 25 pt (25.9).
Skipped when Playwright or a browser it can start isn't installed.
"""

import json
from pathlib import Path

import pytest
from test_docx_page import docx

from job_pipeline import docx_page, ui

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Error, sync_playwright  # noqa: E402

FILES = Path(ui.__file__).parent / "ui_files"
ORIGIN = "http://job-pipeline.test"
EXACT = '<w:spacing w:before="0" w:after="0" w:line="500" w:lineRule="exact"/>'  # 25 pt


def para(*lines, ppr=""):
    """A paragraph of the given lines, each ended by a line break but the last."""
    runs = "<w:r><w:br/></w:r>".join(f"<w:r><w:t>{line}</w:t></w:r>" for line in lines)
    return f"<w:p><w:pPr>{EXACT}{ppr}</w:pPr>{runs}</w:p>"


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Error as e:
            pytest.skip(f"no browser Playwright can start: {e}")
        tab = browser.new_page()

        def serve(route):
            path = route.request.url.removeprefix(ORIGIN)
            if path.startswith("/api/"):
                route.fulfill(status=200, content_type="application/json", body="{}")
            elif path in ("/", "/app.js", "/app.css"):
                name = "index.html" if path == "/" else path[1:]
                text = (FILES / name).read_text(encoding="utf-8").replace("{{TOKEN}}", "t")
                route.fulfill(status=200, body=text, content_type=ui.STATIC[path][1])
            else:  # onboarding.js and anything else: not needed to draw a page
                route.fulfill(status=404, body="")

        tab.route(f"{ORIGIN}/**", serve)
        tab.goto(f"{ORIGIN}/")
        tab.wait_for_function("typeof drawPages === 'function'")
        yield tab
        browser.close()


# Each sheet's shown text, top to bottom: a run's text counts when its middle is inside its
# sheet and inside the clip around it, if any.
SHEETS = """
(layout) => {
  const host = document.createElement("div");
  host.style.width = "1000px";
  document.body.replaceChildren(host);
  drawPages(host, layout);
  const inside = (r, box) => {
    const b = box.getBoundingClientRect();
    const y = (r.top + r.bottom) / 2;
    return y > b.top && y < b.bottom;
  };
  return [...host.querySelectorAll(".doc-sheet")].map((sheet) =>
    [...sheet.querySelectorAll("span")]
      .filter((s) => s.children.length === 0 && s.textContent)
      .filter((s) => {
        const r = s.getBoundingClientRect();
        const clip = s.closest(".doc-clip");
        return inside(r, sheet) && (!clip || inside(r, clip));
      })
      .map((s) => s.textContent),
  );
}
"""


def sheets(page, tmp_path, body):
    layout = docx_page.read(docx(tmp_path, body))
    return page.evaluate(SHEETS, json.loads(json.dumps(layout)))


def test_a_paragraph_two_lines_too_long_puts_those_lines_on_the_second_sheet(page, tmp_path):
    lines = [f"line {n}" for n in range(1, 28)]
    got = sheets(page, tmp_path, para(*lines))
    assert got == [lines[:25], ["line 26", "line 27"]]


def test_a_paragraph_that_keeps_its_lines_together_moves_whole(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    body += para("a", "b", "c", ppr="<w:keepLines/>")
    got = sheets(page, tmp_path, body)
    assert got == [[f"line {n}" for n in range(1, 24)], ["a", "b", "c"]]


def test_a_heading_kept_with_next_moves_with_its_paragraph(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 25))
    body += para("EXPERIENCE", ppr="<w:keepNext/>") + para("Acme", "Built agents")
    got = sheets(page, tmp_path, body)
    assert got == [[f"line {n}" for n in range(1, 25)], ["EXPERIENCE", "Acme", "Built agents"]]


def test_widow_control_takes_a_line_over_with_the_last_one(page, tmp_path):
    lines = [f"line {n}" for n in range(1, 27)]
    got = sheets(page, tmp_path, para(*lines, ppr="<w:widowControl/>"))
    assert got == [lines[:24], ["line 25", "line 26"]]


def test_a_table_too_long_for_its_sheet_splits_between_rows(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    cell = "<w:tc>{}</w:tc>"
    rows = "".join(f"<w:tr>{cell.format(para(f'row {n}'))}</w:tr>" for n in range(1, 5))
    body += f'<w:tbl><w:tblGrid><w:gridCol w:w="4000"/></w:tblGrid>{rows}</w:tbl>'
    got = sheets(page, tmp_path, body)
    assert got == [[*(f"line {n}" for n in range(1, 24)), "row 1", "row 2"], ["row 3", "row 4"]]


def table(*rows):
    """A one-column table of rows, each (paragraph, trPr children)."""
    trs = "".join(f"<w:tr><w:trPr>{trpr}</w:trPr><w:tc>{p}</w:tc></w:tr>" for p, trpr in rows)
    return f'<w:tbl><w:tblGrid><w:gridCol w:w="4000"/></w:tblGrid>{trs}</w:tbl>'


def test_a_table_split_across_sheets_repeats_its_header_rows_atop_the_next(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    rows = [(para("head"), "<w:tblHeader/>")] + [(para(f"row {n}"), "") for n in range(1, 5)]
    got = sheets(page, tmp_path, body + table(*rows))
    assert got == [
        [*(f"line {n}" for n in range(1, 24)), "head", "row 1"],
        ["head", "row 2", "row 3", "row 4"],
    ]


def test_a_row_taller_than_the_space_left_splits_between_its_lines(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    got = sheets(page, tmp_path, body + table((para("a", "b", "c", "d"), "")))
    assert got == [[*(f"line {n}" for n in range(1, 24)), "a", "b"], ["c", "d"]]


def test_a_row_that_cannot_split_moves_whole_to_the_next_sheet(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    got = sheets(page, tmp_path, body + table((para("a", "b", "c", "d"), "<w:cantSplit/>")))
    assert got == [[f"line {n}" for n in range(1, 24)], ["a", "b", "c", "d"]]


def test_a_row_splits_only_where_no_cell_has_a_line_across_the_cut(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    tall = '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="1000" w:lineRule="exact"/>'
    tall += "</w:pPr><w:r><w:t>big</w:t></w:r><w:r><w:br/></w:r><w:r><w:t>big2</w:t></w:r></w:p>"
    cells = f"<w:tc>{para('a', 'b', 'c', 'd')}</w:tc><w:tc>{tall}</w:tc>"
    grid = '<w:tblGrid><w:gridCol w:w="3000"/><w:gridCol w:w="3000"/></w:tblGrid>'
    got = sheets(page, tmp_path, body + f"<w:tbl>{grid}<w:tr>{cells}</w:tr></w:tbl>")
    # 73 pt left: a cut at 25 pt would slice the 50 pt line "big", so it cuts at 50 pt
    assert got == [[*(f"line {n}" for n in range(1, 24)), "a", "b", "big"], ["c", "d", "big2"]]


def test_a_row_leaves_no_line_of_a_widow_controlled_cell_paragraph_alone(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    cell = para("a", "b", "c", ppr="<w:widowControl/>")
    got = sheets(page, tmp_path, body + table((cell, "")))
    assert got == [[f"line {n}" for n in range(1, 24)], ["a", "b", "c"]]


def test_a_row_does_not_split_inside_a_cell_paragraph_that_keeps_its_lines(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 24))
    cell = para("a") + para("b", "c", ppr="<w:keepLines/>")
    got = sheets(page, tmp_path, body + table((cell, "")))
    assert got == [[*(f"line {n}" for n in range(1, 24)), "a"], ["b", "c"]]


def test_a_table_whose_header_row_alone_fits_starts_on_the_next_sheet(page, tmp_path):
    body = "".join(para(f"line {n}") for n in range(1, 25))
    rows = [(para("head"), "<w:tblHeader/>"), (para("row 1"), ""), (para("row 2"), "")]
    got = sheets(page, tmp_path, body + table(*rows))
    assert got == [[f"line {n}" for n in range(1, 25)], ["head", "row 1", "row 2"]]
