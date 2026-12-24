"""The tl-keyword-research scripts that take keywords as arguments or on stdin never block on a stdin nobody writes to.

They run as real processes against a stub `tl`: a blocked read shows up as a timeout instead of hanging the suite.
"""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "tl-keyword-research" / "scripts"


@pytest.fixture
def run_script(tmp_path):
    tl = tmp_path / "tl"
    tl.write_text("#!/bin/sh\ncat > /dev/null\necho '{\"results\": [], \"total\": 0, \"aggregations\": {}}'\n")
    tl.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    def run(script, *args, **stdin):
        return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, env=env, timeout=20, **stdin)

    return run


@pytest.mark.parametrize(
    ("script", "args", "exit_code"),
    [
        ("probe.py", [], 1),  # no candidates: says so and stops
        ("search_videos.py", ["--group", "woodworking"], 0),
        ("search_channels.py", ["--group", "woodworking"], 0),
    ],
)
def test_open_socket_on_stdin_is_not_read(run_script, script, args, exit_code):
    """An AI agent can hand a script an open socket as stdin: not a terminal, and never at end of file."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        done = run_script(script, *args, stdin=theirs)
    assert done.returncode == exit_code, done.stderr


@pytest.mark.parametrize("script", ["probe.py", "search_videos.py", "search_channels.py"])
def test_keywords_on_stdin_are_still_read(run_script, tmp_path, script):
    keywords = '["woodworking"]'
    assert "woodworking" in run_script(script, input=keywords).stdout  # a pipe
    saved = tmp_path / "keywords.json"
    saved.write_text(keywords)
    with saved.open() as redirected:
        assert "woodworking" in run_script(script, stdin=redirected).stdout
