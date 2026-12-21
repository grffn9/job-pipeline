"""file_lock: one lock per file, across threads and processes."""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from job_pipeline import file_lock
from job_pipeline.file_lock import lock_path, locked

SRC = Path(file_lock.__file__).resolve().parent.parent
HOLD = """
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from job_pipeline.file_lock import locked
with locked(Path(sys.argv[2])):
    print("held", flush=True)
    time.sleep(60)
"""


@pytest.fixture
def holder(tmp_path):
    """Another process holding the lock of tmp_path's data.yaml."""
    child = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(SRC), str(tmp_path / "data.yaml")],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        yield child
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


def test_a_lock_another_process_holds_is_waited_for_then_given_up_on(tmp_path, holder):
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"still changing data\.yaml"):
        with locked(tmp_path / "data.yaml", wait=0.2):
            pytest.fail("two processes hold it")
    assert time.monotonic() - start >= 0.2
    with locked(tmp_path / "other.yaml", wait=0):  # each file has its own
        pass


def test_a_process_that_is_killed_lets_go(tmp_path, holder):
    holder.kill()
    holder.wait()
    with locked(tmp_path / "data.yaml", wait=5):
        pass


def test_a_lock_is_free_again_after_its_block_even_when_that_fails(tmp_path):
    path = tmp_path / "new folder" / "data.yaml"
    with pytest.raises(ValueError):
        with locked(path):
            raise ValueError
    with locked(path, wait=0):
        pass
    assert lock_path(path).is_file() and not path.exists()


def test_a_file_named_two_ways_has_one_lock(tmp_path):
    (tmp_path / "sub").mkdir()
    other = tmp_path / "sub" / ".." / "data.yaml"
    with locked(tmp_path / "data.yaml", other, wait=0):  # taken once, not twice
        with pytest.raises(TimeoutError):
            with locked(other, wait=0):
                pytest.fail("held twice")


def test_two_files_taken_in_opposite_orders_never_deadlock(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    inside, most, failed = [], [], []

    def work(*paths):
        try:
            for _ in range(25):
                with locked(*paths, wait=30):
                    inside.append(1)
                    most.append(len(inside))
                    inside.pop()
        except Exception as e:  # noqa: BLE001 - shown below
            failed.append(e)

    threads = [threading.Thread(target=work, args=p) for p in ((a, b), (b, a), (a, b), (b, a))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads) and failed == []
    assert set(most) == {1}
