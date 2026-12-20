import pytest

from job_pipeline import culture


@pytest.mark.parametrize("answer, score", [(1, 1), (2, 2), (3, 3), ("3", 3), (" 2 ", 2), (0, 0)])
def test_read_takes_a_score_on_the_scale(answer, score):
    assert culture.read(answer) == score


@pytest.mark.parametrize("answer", [None, "", "great", "³", 4, -1, 2.5, True, False, [3], {"x": 1}])
def test_read_treats_anything_else_as_no_signal(answer):
    assert culture.read(answer) == 0


@pytest.mark.parametrize("answer, score", [(0, 0), (3, 3), ("2", 2)])
def test_parse_takes_a_score_on_the_scale(answer, score):
    assert culture.parse(answer) == score


@pytest.mark.parametrize("answer", [None, "", "great", 4, -1, 2.5, True, False, [3]])
def test_parse_tells_an_answer_off_the_scale_from_a_real_zero(answer):
    assert culture.parse(answer) is None


def test_every_score_has_a_label_and_no_signal_has_none():
    assert culture.MAX_SCORE == 3
    assert [culture.label(s) for s in range(4)] == ["", "warning signs", "ordinary", "good signs"]
    assert culture.label("odd") == ""


def test_the_ask_names_the_field_and_every_score():
    assert culture.ASK.startswith("- culture:")
    for s in range(culture.MAX_SCORE + 1):
        assert f"{s} " in culture.ASK
