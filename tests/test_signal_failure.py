"""Failure propagation for rate limited AI signals and misleading SDK exits."""

import io
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from a_share_quant.strategies import ai_live
from scripts import live_auto as auto


def response(code, retry=None):
    r = requests.Response()
    r.status_code = code
    r._content = b'{"data":{"items":[1]}}'
    if retry:
        r.headers["Retry-After"] = retry
    return r


def test_retry_after_and_backoff(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("time.sleep", sleep)
    get = Mock(side_effect=[response(429, "12"), response(429), response(200)])
    assert ai_live.request_data(get, "url", {"date": "d"}) == {"items": [1]}
    assert [c.args[0] for c in sleep.call_args_list] == [12, 15]
    assert get.call_count == 3 and get.call_args_list[0] == get.call_args_list[-1]


@pytest.mark.parametrize("code,delay,attempts", [(429, None, 4), (429, "3600", 1), (403, None, 1)])
def test_no_bypass_on_rejection(monkeypatch, code, delay, attempts):
    monkeypatch.setattr("time.sleep", Mock())
    get = Mock(return_value=response(code, delay))
    with pytest.raises(requests.HTTPError):
        ai_live.request_data(get, "url", {})
    assert get.call_count == attempts


def test_sdk_shutdown_cannot_hide_signal_exception():
    code = """import atexit, os
from scripts import live_signal_hype as h
atexit.register(os._exit, 0)
def fail():
    raise RuntimeError("429 probe")
h.main = fail
h.cli()
"""
    p = subprocess.run([sys.executable, "-c", code], capture_output=True)
    assert p.returncode == 2 and b"429 probe" in p.stderr


@pytest.mark.parametrize("message", ["", "Traceback (most recent call last):"])
def test_zero_exit_without_valid_completion(message):
    log = io.StringIO()
    cmd = [sys.executable, "-c", f"print({message!r})"]
    assert auto.run_step("live_signal[jointrisk]", cmd, log,
                         extra_env={"AI_RUN_ID": "new"}) == 2
    assert "[exit 2]" in log.getvalue()


@pytest.mark.parametrize("kind", ["missing", "stale", "broken"])
def test_bad_bundle_never_reaches_broker(tmp_path, monkeypatch, kind):
    cfg = auto.config()
    monkeypatch.setattr(auto, "ROOT", tmp_path)
    root = tmp_path / auto.dry_trade_root(cfg)
    root.mkdir(parents=True)
    (root / "cash.txt").write_text("100000")
    if kind != "missing":
        day = root / "day"
        day.mkdir()
        (day / "orders.csv").write_text("symbol,side,shares,price,amount,note\n")
        meta = {"strategy": cfg["strategy"], "ai": {"gate": 1}, "run_id": "old"}
        (day / "summary.json").write_text("{" if kind == "broken" else json.dumps(meta))
    broker = Mock(return_value=0)
    monkeypatch.setattr(auto, "run_step_retry", broker)
    monkeypatch.setattr(auto, "run_step", Mock(return_value=0))
    assert auto.stage_trade(cfg, io.StringIO(), SimpleNamespace(dry_run=True)) == 2
    assert [c.args[0] for c in broker.call_args_list] == ["pull-holdings"]

def test_failure_heartbeat_and_diagnosis(tmp_path, monkeypatch):
    cfg = auto.config()
    monkeypatch.setattr(auto, "ROOT", tmp_path)
    monkeypatch.setattr(auto, "config", lambda: cfg)
    monkeypatch.setattr(sys, "argv", ["live_auto.py", "--stage", "trade"])
    notices = []
    monkeypatch.setattr(auto, "dingtalk_push", lambda title, msg: notices.append(msg))

    def signal_failure(cfg, log, args):
        log.write("requests.exceptions.HTTPError: 429 Client Error\n")
        log.write("[exit 2] live_signal[dualguardrisk]\n")
        return 2

    monkeypatch.setitem(auto.STAGES, "trade", signal_failure)
    assert auto.main() == 2
    saved = json.loads((tmp_path / "live/heartbeat.json").read_text(encoding="utf8"))
    assert saved[auto.today()]["trade"]["rc"] == 2
    assert "限流" in notices[0] and "没发出去" in notices[0]


def test_marker_cannot_override_traceback():
    code = "print('AI_SIGNAL_DONE:new'); print('Traceback (most recent call last):')"
    assert auto.run_step("live_signal[jointrisk]", [sys.executable, "-c", code],
                         io.StringIO(), extra_env={"AI_RUN_ID": "new"}) == 2


def test_signal_preparation_preserves_order_time(monkeypatch):
    import datetime as dt
    from pathlib import Path

    template = Path("deploy/register_tasks.ps1").read_text(encoding="utf-8-sig")
    line = next(s for s in template.splitlines() if "--stage trade" in s)
    assert 'At="09:26"' in line

    class Clock(dt.datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 22, 9, 26, 0)

    wait = Mock()
    monkeypatch.setattr(auto.dt, "datetime", Clock)
    monkeypatch.setattr(auto.time, "sleep", wait)
    auto._wait_until(auto.config()["order_time"], io.StringIO())
    wait.assert_called_once_with(245)
