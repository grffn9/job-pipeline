"""margins.py: a resume's top and bottom margins, set in the file without touching the rest."""

import zipfile

import pytest

from job_pipeline import margins

SECTION = (
    '<w:sectPr><w:pgSz w:h="15840" w:w="12240"/>'
    '<w:pgMar w:bottom="720" w:top="720" w:left="720" w:right="720" w:header="720"/></w:sectPr>'
)


def docx(path, sections=SECTION):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f"<w:document><w:body>{sections}</w:body></w:document>")
        z.writestr("word/fonts/a.ttf", b"\0font")
    return path


def test_only_the_top_and_bottom_margins_change(tmp_path):
    src = docx(tmp_path / "a.docx")
    assert margins.read(src) == (0.5, 0.5)
    margins.write(src, (0.65, 0.75))
    assert margins.read(src) == (0.65, 0.75)
    with zipfile.ZipFile(src) as z:
        xml = z.read("word/document.xml").decode()
        assert z.read("word/fonts/a.ttf") == b"\0font"
    changed = SECTION.replace('w:bottom="720"', 'w:bottom="1080"')
    assert changed.replace('w:top="720"', 'w:top="936"') in xml


@pytest.mark.parametrize("sections", ["", SECTION * 2, "<w:pgMar w:top='1in'/>"])
def test_margins_not_given_as_one_plain_pair_are_left_alone(tmp_path, sections):
    assert margins.read(docx(tmp_path / "a.docx", sections)) is None


def test_a_file_that_cannot_be_read_is_left_as_it_was(tmp_path):
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"PK no")
    assert margins.read(bad) is None
    with pytest.raises(ValueError, match="couldn't set the margins"):
        margins.write(bad, (0.5, 0.5))
    assert bad.read_bytes() == b"PK no"


@pytest.mark.parametrize(
    "now, space, to",
    [
        ((0.5, 0.5), 0.55, (0.7, 0.7)),
        ((0.5, 0.5), 3.0, (0.85, 0.85)),
        ((0.5, 1.0), 3.0, (0.85, 1.0)),  # one already past the widest stays
        ((0.5, 0.5), 0.15, None),
        ((1.0, 1.0), 2.0, None),
    ],
)
def test_widened_shares_the_space_out_within_the_limit(now, space, to):
    assert margins.widened(now, space) == (to and pytest.approx(to))


def test_narrowed_goes_to_the_narrowest_and_never_wider():
    assert margins.narrowed((0.85, 0.7)) == (0.5, 0.5)
    assert margins.narrowed((0.4, 0.7)) == (0.4, 0.5)
    assert margins.narrowed((0.5, 0.5)) is None
