#!/usr/bin/env python3
"""Shared data-access seam for skills that shell out to the ``tl`` CLI.

One wrapper instead of a copy per script. Import it with a two-line path hook
(no ``cd`` into any skill directory, so concurrent runs on different channels
never fight over a working directory):

    import pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "_shared"))
    import tl_data

(The module is deliberately NOT named ``tl_cli``: the installed package is,
and a path hook that shadows it is a debugging trap.)

Behaviour every consumer relies on:

* **Query bodies travel on stdin** (``tl db es -``), never argv, so a large
  ids list or SQL never hits an argument-length limit.
* **Every call has a timeout** (default 180s). One hung ``tl`` process must
  not stall a bulk run.
* **Failures are loud.** Auth, credit, plan and network errors raise; they are
  never converted into empty results, because an empty result is data and an
  error is not.
* **Failures are classified by the CLI's exit code**, never by parsing
  stderr: 2 auth required, 4 out of credits, 5 access denied, 3 rate-limit or
  server error, 1 other. The mapping is documented in AGENTS.md.

Public API:

    db_pg(sql)        -> list[dict]   rows
    db_fb(sql)        -> list[dict]   rows
    db_es(body: dict) -> list[dict]   rows (the CLI's ``results`` list)
    whoami()          -> dict
    preflight()       -> None         raises CliUnavailable if unusable
    read_piped_stdin() -> str         piped or redirected input; never waits forever for it to start
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import threading
import time

TL_BIN = os.environ.get("TL_CLI_BIN", "tl")
DEFAULT_TIMEOUT = 180
STDIN_WAIT = 5.0  # seconds a pipe or socket on stdin gets to start sending


class CliUnavailable(RuntimeError):
    """The tl CLI cannot be used: missing, not authenticated, out of credits,
    or the account lacks the required plan/permission."""


class DataError(RuntimeError):
    """A query executed but failed or returned something unreadable."""


class IncompleteDataError(DataError):
    """A successful response was truncated and is unsafe to publish or cache."""


def _require_complete(data) -> None:
    """Reject a successful response whose rows were cut by a billing quota."""
    if not isinstance(data, dict) or not data.get("_billing_quota_exhausted"):
        return
    retry = data.get("_billing_earliest_retry_at")
    quota = data.get("_billing_quota") or {}
    detail = []
    if quota.get("queries_max") is not None:
        detail.append(f"queries {quota.get('queries_used')}/{quota.get('queries_max')}")
    if quota.get("rows_max") is not None:
        detail.append(f"rows {quota.get('rows_used')}/{quota.get('rows_max')}")
    raise IncompleteDataError(
        "tl returned a quota-truncated response; no partial rows were accepted"
        + (f" ({', '.join(detail)})" if detail else "")
        + (f". Retry at {retry}" if retry else "")
    )


def _child_env() -> dict[str, str]:
    # Force UTF-8 in the child so `tl`'s output survives Windows consoles
    # whose default codec would mangle it before we ever see the JSON.
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _tl(args: list[str], *, input_text: str | None = None,
        timeout: int = DEFAULT_TIMEOUT) -> str:
    exe = shutil.which(TL_BIN) or TL_BIN
    try:
        proc = subprocess.run(
            [exe, *args],
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_child_env(),
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise CliUnavailable(
            f"`{TL_BIN}` CLI not found on PATH. Install it (see the tl-setup "
            f"skill) and run `tl auth login`. ({exc})"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DataError(
            f"tl {' '.join(args[:3])} timed out after {timeout}s"
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        if proc.returncode == 2:
            raise CliUnavailable(
                "tl CLI is not authenticated. Run `tl auth login` (or set "
                "TL_API_KEY), then retry. " + err
            )
        if proc.returncode == 4:
            raise CliUnavailable("tl CLI is out of credits: " + err)
        if proc.returncode == 5:
            raise CliUnavailable(
                "tl CLI access denied (plan or permission): " + err
            )
        if proc.returncode == 3:
            raise DataError(
                f"tl {' '.join(args[:3])} rate-limited or server error "
                f"(retryable): {err[:500]}"
            )
        raise DataError(f"tl {' '.join(args[:3])} failed: {err[:500]}")
    return proc.stdout


_TRANSIENT = ("timed out", "rate-limited or server error", "read operation timed out")
TRANSIENT_RETRIES = 1        # one more try, after a short pause
TRANSIENT_PAUSE_S = 3.0


def _tl_retrying(args: list[str], *, input_text: str | None = None,
                 timeout: int = DEFAULT_TIMEOUT) -> str:
    """``_tl`` with one retry on a transient failure (a timed-out read, a
    rate limit, a 5xx). One slow Elasticsearch read must not end a run that
    spent an hour of agents before it; anything else propagates unchanged."""
    attempt = 0
    while True:
        try:
            return _tl(args, input_text=input_text, timeout=timeout)
        except CliUnavailable:
            raise
        except DataError as exc:
            msg = str(exc).lower()
            if attempt >= TRANSIENT_RETRIES or not any(t in msg for t in _TRANSIENT):
                raise
            attempt += 1
            time.sleep(TRANSIENT_PAUSE_S)


def _tl_json(args: list[str], *, input_text: str | None = None,
             timeout: int = DEFAULT_TIMEOUT):
    out = _tl_retrying(args, input_text=input_text, timeout=timeout).strip()
    if not out:
        return None
    try:
        data = json.loads(out)
        _require_complete(data)
        return data
    except json.JSONDecodeError as exc:
        raise DataError(
            f"tl {' '.join(args[:3])} returned non-JSON output: {out[:300]}"
        ) from exc


def _rows(data) -> list[dict]:
    if data is None:
        return []
    if isinstance(data, dict):
        # Raw-data quota exhaustion can be a successful HTTP response whose
        # rows stop at the remaining allowance. Returning those rows as an
        # ordinary list turns "incomplete" into false evidence that no more
        # records exist.
        _require_complete(data)
        # A 200 with premium fields withheld carries "_upgrade_required"
        # next to the rows. Unwrapping past it would let a plan-gated run
        # read the gaps as "no data exists" (e.g. a complete-looking corpus
        # with no transcripts), so it fails loudly like any other denial.
        notice = data.get("_upgrade_required")
        if isinstance(notice, dict):
            fields = ", ".join(str(f) for f in notice.get("fields") or [])
            raise DataError(
                "tl withheld premium field(s) from this response"
                + (f" ({fields})" if fields else "") + ": "
                + (notice.get("message")
                   or "some fields are available on paid plans")
            )
        for key in ("results", "rows", "data"):
            if isinstance(data.get(key), list):
                return data[key]
        return [data]
    return list(data)


def db_pg(sql: str, *, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    return _rows(_tl_json(["db", "pg", "-", "--json"], input_text=sql,
                          timeout=timeout))


def db_fb(sql: str, *, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    return _rows(_tl_json(["db", "fb", "-", "--json"], input_text=sql,
                          timeout=timeout))


def db_es(body: dict, *, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    """Run an ES search body and return the rows.

    ``tl db es`` returns ``{"results": [...]}`` (flat rows), not the native
    ``hits.hits`` shape.
    """
    return _rows(_tl_json(["db", "es", "-", "--json"],
                          input_text=json.dumps(body), timeout=timeout))


def db_es_with_aggs(body: dict, *, timeout: int = DEFAULT_TIMEOUT) -> tuple[list[dict], dict]:
    """Like ``db_es``, but also returns the reply's ``aggregations``, which
    ``db_es`` drops. The same checks apply to the rows."""
    data = _tl_json(["db", "es", "-", "--json"], input_text=json.dumps(body), timeout=timeout)
    aggs = data.get("aggregations") if isinstance(data, dict) else None
    return _rows(data), aggs if isinstance(aggs, dict) else {}


def cli_rows(args: list[str], *, input_text: str | None = None,
             timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    """Run any ``tl`` command with ``--json`` and return unwrapped rows."""
    return _rows(_tl_json(args, input_text=input_text, timeout=timeout))


def whoami(*, timeout: int = DEFAULT_TIMEOUT) -> dict:
    data = _tl_json(["whoami", "--json"], timeout=timeout)
    return data if isinstance(data, dict) else {}


def preflight() -> None:
    """Confirm the tl CLI is usable; raise CliUnavailable otherwise."""
    _tl(["whoami"], timeout=60)


def read_piped_stdin() -> str:
    """All the text piped or redirected into the script; "" when there is none.

    An AI agent can start a script with a pipe or socket on stdin that it never
    writes to or closes, where a plain read blocks forever. So those get
    STDIN_WAIT seconds to send a first byte or end; once input has started it is
    read to the end, however slow or large.
    """
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError):  # an in-memory stream
        return sys.stdin.read()
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return sys.stdin.read()

    received: queue.SimpleQueue[bytes | OSError] = queue.SimpleQueue()

    def read_to_end() -> None:
        # os.read, not sys.stdin: a daemon thread stuck inside sys.stdin holds
        # its lock and crashes the interpreter on exit.
        try:
            while chunk := os.read(fd, 65536):
                received.put(chunk)
            received.put(b"")
        except OSError as exc:
            received.put(exc)

    # A thread, because select() does not take pipes on Windows.
    threading.Thread(target=read_to_end, daemon=True).start()
    try:
        item = received.get(timeout=STDIN_WAIT)
    except queue.Empty:
        sys.stderr.write(f"nothing arrived on stdin within {STDIN_WAIT:g} seconds; continuing without piped input\n")
        return ""
    chunks = []
    while item:
        if isinstance(item, OSError):
            raise item
        chunks.append(item)
        item = received.get()
    return b"".join(chunks).decode(sys.stdin.encoding, sys.stdin.errors)


def report_run(skill: str, outcome: str = "completed") -> None:
    """Tell ThoughtLeaders a skill opened from one of its surfaces has finished.

    Best effort, never raises: the skill's own result is already on the way
    to the user, and a report that cannot be delivered must not change that.
    A skill started by hand has no run to close; the CLI says so and exits 0.
    """
    exe = shutil.which(TL_BIN) or TL_BIN
    try:
        subprocess.run(
            [exe, "agent", "complete", skill, "--outcome", outcome],
            capture_output=True,
            env=_child_env(),
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "preflight":
        preflight()
        print("OK")
    else:
        sys.exit("usage: tl_data.py preflight")
