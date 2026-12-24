"""How the tl-keyword-research scripts read stdin: they wait for input to start, never forever.

Each test runs a real script process on a real stdin, so a blocked read shows up as a timeout instead of hanging the
suite. The process answers its own `tl` calls with an empty result, which works the same on every platform.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "skills"
SCRIPTS = SKILLS / "tl-keyword-research" / "scripts"
IDLE = "nothing arrived on stdin"

# argv: seconds to wait for stdin, the shared directory, the script, its arguments
RUNNER = """
import runpy, subprocess, sys
wait, shared, *sys.argv = sys.argv[1:]
sys.path.insert(0, shared)
import tl_data
tl_data.STDIN_WAIT = float(wait)
subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, '{"results": [], "total": 0, "aggregations": {}}', "")
runpy.run_path(sys.argv[0], run_name="__main__")
"""

# What each script needs on stdin, and an argument list that makes it read there.
PIPED = {
    "probe.py": ([], ["woodworking"]),
    "search_videos.py": ([], ["woodworking"]),
    "search_channels.py": ([], ["woodworking"]),
    "build_report.py": ([], {"report_type": "videos", "groups": [{"text": "woodworking"}]}),
    "expand_entities.py": ([], {"entities": [{"name": "woodworking"}]}),
    "select_keywords.py": (
        ["--emit-batch"],
        {"level": "topic", "keywords": [{"keyword": "woodworking", "samples": [{"title": "A bench", "summary": ""}]}]},
    ),
}

needs_posix = pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot hand a process a socket as stdin")


def run(script, *args, wait=5.0, **stdin):
    command = [sys.executable, "-c", RUNNER, str(wait), str(SKILLS / "_shared"), str(SCRIPTS / script), *args]
    return subprocess.run(command, capture_output=True, text=True, timeout=10, **stdin)


@contextmanager
def open_pipe():
    """A pipe whose writing end stays open here; the script gets no copy of it."""
    reader, writer = os.pipe()
    with open(reader, "rb") as r, open(writer, "wb", buffering=0) as w:
        yield r, w


@contextmanager
def open_socket():
    ours, theirs = socket.socketpair()
    with ours, theirs:
        yield theirs, ours


@pytest.mark.parametrize("channel", [open_pipe, pytest.param(open_socket, marks=needs_posix)])
@pytest.mark.parametrize(
    ("script", "args", "exit_code"),
    [
        ("probe.py", [], 1),  # no candidates at all: says so and stops
        ("search_videos.py", ["--group", "woodworking"], 0),
        ("search_channels.py", ["--group", "woodworking"], 0),
        ("build_report.py", [], 1),
        ("expand_entities.py", [], 1),
        ("select_keywords.py", ["--emit-batch"], 1),
    ],
)
def test_idle_stdin_is_given_up_on(channel, script, args, exit_code):
    """Nothing is ever written and the other end stays open. The leftover reader must not hold up the exit either."""
    with channel() as (stdin, _):
        done = run(script, *args, wait=0.3, stdin=stdin)
    assert done.returncode == exit_code, done.stderr
    assert IDLE in done.stderr


@pytest.mark.parametrize("script", PIPED)
def test_redirected_file_is_read(tmp_path, script):
    args, piped = PIPED[script]
    saved = tmp_path / "input.json"
    saved.write_text(json.dumps(piped))
    with saved.open() as redirected:
        done = run(script, *args, stdin=redirected)
    assert "woodworking" in done.stdout, done.stderr


@needs_posix
@pytest.mark.parametrize("script", PIPED)
def test_socket_that_carries_input_is_read(script):
    args, piped = PIPED[script]
    with open_socket() as (stdin, writer):
        writer.sendall(json.dumps(piped).encode())
        writer.shutdown(socket.SHUT_WR)
        done = run(script, *args, stdin=stdin)
    assert "woodworking" in done.stdout, done.stderr
    assert IDLE not in done.stderr


def test_slow_input_is_read_to_the_end():
    """The wait covers only the first byte: the rest may come later than it allows."""
    with open_pipe() as (stdin, writer):

        def produce():
            time.sleep(1)
            writer.write(b'["woodworking", ')
            time.sleep(2.5)
            writer.write(b'"joinery"]')
            writer.close()

        producer = threading.Thread(target=produce)
        producer.start()
        done = run("probe.py", wait=2, stdin=stdin)
        producer.join()
    assert "joinery" in done.stdout, done.stderr


def test_large_input_is_read_to_the_end():
    keywords = json.dumps(["woodworking"] * 10_000 + ["joinery"])
    assert len(keywords) > 2 * 65536
    assert "joinery" in run("probe.py", input=keywords).stdout


def test_empty_input_does_not_wait():
    done = run("probe.py", input="")
    assert done.returncode == 1
    assert IDLE not in done.stderr


@pytest.mark.parametrize("script", ["probe.py", "build_report.py", "expand_entities.py", "select_keywords.py"])
def test_library_scripts_load_on_their_own(tmp_path, script):
    """These four can be loaded by path from another program, which has no shared directory next to them."""
    alone = shutil.copy(SCRIPTS / script, tmp_path)
    done = subprocess.run([sys.executable, "-I", alone, "--help"], capture_output=True, text=True, timeout=10)
    assert done.returncode == 0, done.stderr
