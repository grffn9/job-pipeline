import pytest

from job_pipeline import file_retry


def refused(times: int, then="done", calls=None):
    """A step Windows refuses times times (PermissionError), then gives then."""
    calls = [] if calls is None else calls

    def step():
        calls.append(1)
        if len(calls) <= times:
            raise PermissionError(13, "Access is denied")
        return then

    return step


def test_a_step_refused_for_a_moment_is_tried_again(monkeypatch):
    monkeypatch.setattr(file_retry, "POLL", 0)
    calls = []
    assert file_retry.retrying(refused(3, calls=calls)) == "done"
    assert len(calls) == 4


def test_a_step_refused_for_good_raises_once_the_wait_runs_out(monkeypatch):
    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0.01)
    calls = []
    with pytest.raises(PermissionError):
        file_retry.retrying(refused(10_000, calls=calls))
    assert 1 < len(calls) < 10_000


def test_any_other_error_is_raised_at_once():
    calls = []

    def missing():
        calls.append(1)
        raise FileNotFoundError("gone")

    with pytest.raises(FileNotFoundError):
        file_retry.retrying(missing)
    assert calls == [1]
