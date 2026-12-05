import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.simulation.short_stops import Replay, compare

FIXTURE = Path(__file__).with_name("short_stop_example.json")


def test_cli_paired_exits():
    output = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "app.cli",
            "simulation",
            "compare-short-stops",
            "--fixture",
            str(FIXTURE),
        ],
        text=True,
    )
    existing, support, risk_existing, risk_support = json.loads(output)["rows"]
    assert existing["status"] == "stop"
    assert existing["exit_fill"] == pytest.approx(97 * 0.999)
    assert support["status"] == "gap"
    assert support["stop"] == 95
    assert support["exit_day"] == "2025-01-07"
    assert support["exit_fill"] == pytest.approx(90 * 0.999)
    assert existing["quantity"] == support["quantity"] == 10
    assert risk_existing["quantity"] == 161
    assert risk_support["quantity"] == 98
    proceeds = 10 * 90 * 0.999 * 0.9995
    cost = 10 * 100 * 1.001 * 1.0005
    assert support["net_quote"] == pytest.approx(proceeds - cost)
    assert support["fx_effect_base"] == pytest.approx(proceeds * 10)
    assert support["total_base"] == pytest.approx(proceeds * 1310 - cost * 1300)


def test_invalid_support_skips_entry():
    case = json.loads(FIXTURE.read_text())
    for bar in case["bars"][:2]:
        bar.update(low=101, open=102, close=102)
    assert compare(Replay(**case))["rows"][1]["status"] == "invalid_initial_stop"
