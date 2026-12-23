"""Regression tests for structured stdout JSON logging (`F-2026-12-23-001`)."""

from __future__ import annotations

import io
import json
import logging
import sys
from collections.abc import Iterator

import pytest

from fleetforge.api import main as api_main
from fleetforge.ingestor import main as ingestor_main

_ISOLATED_LOGGERS = ("httpx", "httpcore", "fleetforge", "fleetforge.test_json_logging")


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    prev_handlers = list(root.handlers)
    prev_level = root.level
    prev_state = {
        name: (
            logging.getLogger(name).level,
            logging.getLogger(name).disabled,
            logging.getLogger(name).propagate,
        )
        for name in _ISOLATED_LOGGERS
    }
    # Detach before yielding so basicConfig(force=True) does not close pytest's handlers.
    root.handlers = []
    # alembic/env.py runs fileConfig() with disable_existing_loggers=True on the session
    # engine fixture, silencing already-imported httpx/httpcore loggers in the same worker.
    for name in _ISOLATED_LOGGERS:
        logger = logging.getLogger(name)
        logger.disabled = False
        logger.propagate = True
    try:
        yield
    finally:
        for handler in list(root.handlers):
            handler.close()
        root.handlers = prev_handlers
        root.setLevel(prev_level)
        for name, (level, disabled, propagate) in prev_state.items():
            logger = logging.getLogger(name)
            logger.setLevel(level)
            logger.disabled = disabled
            logger.propagate = propagate


def _emit_sample_records() -> None:
    app_log = logging.getLogger("fleetforge.test_json_logging")
    app_log.info('quoted "HTTP/1.1 200 OK" line1\nline2 \\ backslash')
    logging.getLogger("httpx").info(
        'HTTP Request: POST http://otel-collector:4318/v1/metrics "HTTP/1.1 200 OK"'
    )
    logging.getLogger("httpcore").info("connect_tcp.complete")
    logging.getLogger("httpx").warning('upstream returned "HTTP/1.1 503 Service Unavailable"')
    try:
        raise ValueError('bad "payload"')
    except ValueError:
        app_log.error("export failed", exc_info=True)
    app_log.error("no active exception", exc_info=True)


def _assert_valid_stdout_json(out: io.StringIO, err: io.StringIO) -> None:
    assert err.getvalue() == ""
    raw_lines = [line for line in out.getvalue().splitlines() if line]
    assert len(raw_lines) == 4, raw_lines
    parsed = [json.loads(line) for line in raw_lines]

    first, warn_rec, exc_rec, no_exc_rec = parsed
    assert first["level"] == "INFO"
    assert first["severity"] == "INFO"
    assert first["logger"] == "fleetforge.test_json_logging"
    assert first["msg"] == 'quoted "HTTP/1.1 200 OK" line1\nline2 \\ backslash'
    assert first["ts"].endswith("+0000")

    assert warn_rec["level"] == "WARNING"
    assert warn_rec["severity"] == "WARNING"
    assert warn_rec["logger"] == "httpx"
    assert '"HTTP/1.1 503 Service Unavailable"' in warn_rec["msg"]

    assert exc_rec["level"] == "ERROR"
    assert exc_rec["severity"] == "ERROR"
    assert 'ValueError: bad "payload"' in exc_rec["exc_info"]

    assert no_exc_rec["msg"] == "no active exception"
    assert "exc_info" not in no_exc_rec


@pytest.mark.unit
def test_api_configure_logging_writes_escaped_json_to_stdout_and_quiets_httpx(
    monkeypatch: pytest.MonkeyPatch,
    restore_logging: None,
) -> None:
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    api_main.configure_logging(logging.INFO)
    _emit_sample_records()

    _assert_valid_stdout_json(out, err)


@pytest.mark.unit
async def test_ingestor_main_writes_escaped_json_to_stdout_and_quiets_httpx(
    monkeypatch: pytest.MonkeyPatch,
    restore_logging: None,
) -> None:
    class _StopAfterLoggingError(RuntimeError):
        pass

    def _stop() -> object:
        raise _StopAfterLoggingError

    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(ingestor_main, "get_settings", _stop)

    with pytest.raises(_StopAfterLoggingError):
        await ingestor_main.main()
    _emit_sample_records()

    _assert_valid_stdout_json(out, err)


@pytest.mark.unit
def test_configure_logging_respects_higher_root_level_for_httpx(
    monkeypatch: pytest.MonkeyPatch,
    restore_logging: None,
) -> None:
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    api_main.configure_logging(logging.ERROR)
    assert logging.getLogger("httpx").level == logging.ERROR
    assert logging.getLogger("httpcore").level == logging.ERROR
    logging.getLogger("httpx").warning("suppressed at ERROR")
    logging.getLogger("httpx").error("kept at ERROR")

    assert err.getvalue() == ""
    lines = [json.loads(line) for line in out.getvalue().splitlines() if line]
    assert [entry["msg"] for entry in lines] == ["kept at ERROR"]


@pytest.mark.unit
def test_json_formatter_preserves_exc_text_stack_info_and_replaces_surrogates(
    monkeypatch: pytest.MonkeyPatch,
    restore_logging: None,
) -> None:
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", write_through=True)
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    api_main.configure_logging(logging.INFO)
    app_log = logging.getLogger("fleetforge.test_json_logging")
    app_log.info("with stack", stack_info=True)

    cached = app_log.makeRecord(
        app_log.name, logging.ERROR, __file__, 1, "queued failure", (), None
    )
    cached.exc_text = "cached traceback"
    app_log.handle(cached)

    app_log.warning("bad surrogate \ud800 here")
    out.flush()

    assert err.getvalue() == ""
    decoded = raw.getvalue().decode("utf-8")
    stack_rec, cached_rec, surrogate_rec = [
        json.loads(line) for line in decoded.splitlines() if line
    ]
    assert "Stack (most recent call last):" in stack_rec["stack_info"]
    assert cached_rec["exc_info"] == "cached traceback"
    assert surrogate_rec["msg"] == "bad surrogate ? here"
