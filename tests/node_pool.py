"""One Node process for many runs of a page harness (tests/js/pool.js), so a test file starts
Node once rather than once per test: on Windows each start costs a good part of a second."""

import json
import subprocess
import threading
from pathlib import Path

POOL = Path(__file__).parent / "js" / "pool.js"


class NodePool:
    """Runs `harness` with a setup and gives back (stdout, stderr, exit code), as one
    `node harness` with the setup on stdin would. Starts Node on first use, and again if it
    died; close() stops it."""

    def __init__(self, node: str, harness: Path, timeout: float = 30):
        self.node, self.harness, self.timeout = node, harness, timeout
        self._proc: subprocess.Popen | None = None

    def _start(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                [self.node, str(POOL), str(self.harness)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
        return self._proc

    def run(self, setup: dict) -> tuple[str, str, int]:
        proc = self._start()
        proc.stdin.write(json.dumps(setup) + "\n")
        proc.stdin.flush()
        line: list[str] = []
        reader = threading.Thread(target=lambda: line.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(self.timeout)
        if not line or not line[0]:
            self.close()  # hung or died: the next run starts a new one
            raise AssertionError(f"the page harness gave no answer in {self.timeout:g}s")
        done = json.loads(line[0])
        return done["out"], done["err"], done["code"]

    def close(self) -> None:
        if self._proc is not None:
            self._proc.kill()
            self._proc.communicate()
            self._proc = None
