from __future__ import annotations

import argparse
import json
import stat
import sys
import time
from pathlib import Path

import pytest

from src.engine.infrastructure import local_widget_stack as stack

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _args(**overrides) -> argparse.Namespace:
    values = {
        "host": stack.DEFAULT_WEB_HOST,
        "port": stack.DEFAULT_WEB_PORT,
        "no_token_keeper": False,
        "enable_manual_orders": False,
        "enable_auto_trader": False,
        "confirm": "",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_default_stack_is_read_only_and_bound_to_loopback():
    options = stack._options_from_args(_args())
    components = stack.build_components(options)

    assert options.web_host == "127.0.0.1"
    assert [component.name for component in components] == [
        "web",
        "token-keeper",
        "samsung-collector",
        "doosan-collector",
        "hanwha-ocean-collector",
        "symbol-runtime-collector",
        "research-watch-collector",
    ]
    assert not any(component.order_authority for component in components)
    for component in components:
        command = " ".join(component.command)
        assert "widget_auto_trade" not in command
        assert "one_share" not in command
        assert "low_price_two_leg" not in command
        assert "KORSTOCKSCAN_WIDGET_AUTO_TRADER_ENABLED" not in component.env
    assert (
        stack.widget_endpoint_url(options)
        == "http://localhost:5000/api/widget/samsung-price"
    )


def test_components_run_the_commands_defined_by_the_unit_files():
    components = {
        component.name: component
        for component in stack.build_components(stack.StackOptions())
    }
    assert components["web"].command[-1] == str(_REPO_ROOT / "src" / "web" / "app.py")
    assert components["samsung-collector"].command[1:] == (
        "-m",
        "src.engine.monitoring.samsung_widget_advisory",
        "--interval-sec",
        "10",
    )
    assert components["samsung-collector"].env["PYTHONPATH"] == str(_REPO_ROOT)
    assert components["symbol-runtime-collector"].condition[-1] == "--check-active"
    assert components["research-watch-collector"].condition[-1] == "--check-config"
    # No checkout-local virtualenv is required to launch the stack.
    for component in components.values():
        assert Path(component.command[0]).exists()


def test_token_keeper_can_be_left_to_a_running_bot():
    names = [
        component.name
        for component in stack.build_components(stack.StackOptions(token_keeper=False))
    ]
    assert stack.TOKEN_KEEPER_NAME not in names


def test_auto_trader_requires_the_exact_confirmation_phrase():
    with pytest.raises(SystemExit):
        stack._options_from_args(_args(enable_auto_trader=True))
    with pytest.raises(SystemExit):
        stack._options_from_args(_args(enable_auto_trader=True, confirm="yes"))
    # The phrase alone must not turn it on.
    assert (
        stack._options_from_args(
            _args(confirm=stack.AUTO_TRADER_CONFIRMATION)
        ).auto_trader
        is False
    )

    options = stack._options_from_args(
        _args(enable_auto_trader=True, confirm=stack.AUTO_TRADER_CONFIRMATION)
    )
    components = stack.build_components(options)
    order_components = [c for c in components if c.order_authority]
    assert [c.name for c in order_components] == ["auto-trader"]
    assert order_components[0].env["KORSTOCKSCAN_WIDGET_AUTO_TRADER_ENABLED"] == "true"
    assert "src.trading.widget_auto_trade.service" in order_components[0].command


def test_access_key_is_generated_private_and_stable(tmp_path):
    env = stack.build_stack_env(stack.StackOptions(), {}, state_dir=tmp_path)
    key_path = Path(env[stack.ACCESS_KEY_FILE_ENV])

    assert key_path.parent == tmp_path
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    first_key = key_path.read_text(encoding="utf-8").strip()
    assert len(first_key) >= 32
    stack.build_stack_env(stack.StackOptions(), {}, state_dir=tmp_path)
    assert key_path.read_text(encoding="utf-8").strip() == first_key
    assert env[stack.WEB_HOST_ENV] == "127.0.0.1"
    assert env[stack.RUNTIME_PROFILE_ENV] == "local"


def test_order_key_exists_only_when_manual_orders_are_requested(tmp_path):
    env = stack.build_stack_env(stack.StackOptions(), {}, state_dir=tmp_path)
    assert stack.ORDER_KEY_FILE_ENV not in env
    assert stack.ORDER_KEY_ENV not in env
    assert not (tmp_path / stack.ORDER_KEY_PATH.name).exists()
    assert stack.manual_orders_enabled(stack.StackOptions(), {}) is False

    options = stack.StackOptions(manual_orders=True)
    env = stack.build_stack_env(options, {}, state_dir=tmp_path)
    order_key = Path(env[stack.ORDER_KEY_FILE_ENV]).read_text(encoding="utf-8")
    access_key = Path(env[stack.ACCESS_KEY_FILE_ENV]).read_text(encoding="utf-8")
    # The order route rejects an order key equal to the read-only key.
    assert order_key.strip() and order_key != access_key
    assert stack.manual_orders_enabled(options, {}) is True

    # A leftover key file from an earlier opt-in must not re-enable orders.
    env = stack.build_stack_env(stack.StackOptions(), {}, state_dir=tmp_path)
    assert stack.ORDER_KEY_FILE_ENV not in env


def test_operator_configured_keys_are_never_replaced(tmp_path):
    environ = {
        stack.ACCESS_KEY_ENV: "operator-read-key",
        stack.ORDER_KEY_FILE_ENV: "/somewhere/order.key",
    }
    env = stack.build_stack_env(
        stack.StackOptions(manual_orders=True), environ, state_dir=tmp_path
    )
    assert stack.ACCESS_KEY_FILE_ENV not in env
    assert stack.ORDER_KEY_FILE_ENV not in env
    assert list(tmp_path.iterdir()) == []
    assert stack.manual_orders_enabled(stack.StackOptions(), environ) is True


def _supervisor(tmp_path, components):
    return stack.Supervisor(
        components,
        options=stack.StackOptions(),
        stack_env={"STACK_MARK": "stack"},
        base_env={"PATH": "/usr/bin:/bin", "STACK_MARK": "base"},
        project_dir=tmp_path,
        log_dir=tmp_path / "logs",
        state_path=tmp_path / "state" / "state.json",
    )


def _wait_for(predicate, timeout_sec: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_supervisor_starts_reports_and_stops_components(tmp_path):
    marker = tmp_path / "env.txt"
    component = stack.Component(
        name="sleeper",
        command=(
            sys.executable,
            "-c",
            "import os, time, pathlib; "
            f"pathlib.Path({str(marker)!r}).write_text("
            "os.environ['STACK_MARK'] + '|' + os.environ['UNIT_MARK']); "
            "time.sleep(60)",
        ),
        env={"UNIT_MARK": "unit", "STACK_MARK": "unit"},
    )
    supervisor = _supervisor(tmp_path, [component])
    try:
        supervisor.tick()
        state = json.loads((tmp_path / "state" / "state.json").read_text("utf-8"))
        entry = state["components"]["sleeper"]
        assert entry["status"] == "running"
        assert entry["order_authority"] is False
        assert stack._pid_alive(entry["pid"])
        assert state["manual_orders_enabled"] is False
        assert state["auto_trader_enabled"] is False
        # The stack env (bind address, key paths) wins over the unit env.
        assert _wait_for(marker.exists)
        assert _wait_for(lambda: marker.read_text("utf-8") == "stack|unit")
    finally:
        supervisor.stop_all()
    assert not stack._pid_alive(entry["pid"])
    state = json.loads((tmp_path / "state" / "state.json").read_text("utf-8"))
    assert state["components"]["sleeper"]["status"] == "stopped"


def test_supervisor_backs_off_a_component_that_keeps_dying(tmp_path, monkeypatch):
    monkeypatch.setattr(stack, "RESTART_DELAY_SEC", 0.05)
    monkeypatch.setattr(stack, "MAX_RESTART_DELAY_SEC", 0.4)
    component = stack.Component(
        name="crasher", command=(sys.executable, "-c", "raise SystemExit(7)")
    )
    supervisor = _supervisor(tmp_path, [component])
    try:
        delays = []
        for _ in range(4):
            supervisor.tick()
            process = supervisor.processes["crasher"]
            process.wait(timeout=10)
            before = time.monotonic()
            supervisor.tick()
            delays.append(supervisor.next_start["crasher"] - before)
            supervisor.next_start["crasher"] = 0.0
        entry = supervisor.status["crasher"]
        assert entry["last_exit_code"] == 7
        assert entry["restarts"] == 4
        assert delays[0] < delays[1] < delays[2]
        assert delays[-1] <= 0.4 + 0.05
    finally:
        supervisor.stop_all()


def test_supervisor_skips_a_component_whose_condition_is_not_met(tmp_path):
    component = stack.Component(
        name="gated",
        command=(sys.executable, "-c", "import time; time.sleep(60)"),
        condition=(sys.executable, "-c", "raise SystemExit(1)"),
    )
    supervisor = _supervisor(tmp_path, [component])
    try:
        supervisor.tick()
        assert supervisor.processes == {}
        assert supervisor.status["gated"]["status"] == "condition_not_met"
        assert supervisor.next_start["gated"] > time.monotonic() + 60
    finally:
        supervisor.stop_all()


def test_supervisor_does_not_rewrite_an_unchanged_state_file(tmp_path):
    component = stack.Component(
        name="sleeper", command=(sys.executable, "-c", "import time; time.sleep(60)")
    )
    supervisor = _supervisor(tmp_path, [component])
    try:
        supervisor.tick()
        state_path = tmp_path / "state" / "state.json"
        first = state_path.stat().st_mtime_ns
        time.sleep(0.05)
        supervisor.tick()
        supervisor.tick()
        assert state_path.stat().st_mtime_ns == first
    finally:
        supervisor.stop_all()


def test_token_keeper_only_uses_the_shared_token_owner(monkeypatch):
    from src.utils import kiwoom_utils

    calls: list[tuple[tuple, dict]] = []

    def fake_get_kiwoom_token(*args, **kwargs):
        calls.append((args, kwargs))
        return "token"

    monkeypatch.setattr(kiwoom_utils, "get_kiwoom_token", fake_get_kiwoom_token)
    assert stack.run_token_keeper(once=True) == 0
    # Default arguments: reuse the shared cache, never force a new issuance.
    assert calls == [((), {})]

    monkeypatch.setattr(kiwoom_utils, "get_kiwoom_token", lambda: None)
    assert stack.run_token_keeper(once=True) == 1

    def raising():
        raise RuntimeError("broker down")

    monkeypatch.setattr(kiwoom_utils, "get_kiwoom_token", raising)
    assert stack.run_token_keeper(once=True) == 1


def test_describe_stack_states_order_authority_plainly():
    read_only = stack.StackOptions()
    text = stack.describe_stack(read_only, stack.build_components(read_only), {})
    assert "manual orders   : disabled" in text
    assert "auto trader     : disabled" in text
    assert "ORDER AUTHORITY" not in text

    live = stack.StackOptions(manual_orders=True, auto_trader=True)
    text = stack.describe_stack(live, stack.build_components(live), {})
    assert "manual orders   : ENABLED" in text
    assert "auto trader     : ENABLED - submits real orders" in text
    assert "auto-trader  [ORDER AUTHORITY]" in text


def test_local_launch_scripts_select_the_local_profile():
    run_bot = (_REPO_ROOT / "tools" / "local" / "run_bot.sh").read_text("utf-8")
    assert "export KORSTOCKSCAN_RUNTIME_PROFILE=local" in run_bot
    assert run_bot.index("KORSTOCKSCAN_RUNTIME_PROFILE=local") < run_bot.index(
        "exec ./run_bot.sh"
    )
    widget = (_REPO_ROOT / "tools" / "local" / "widget_stack.sh").read_text("utf-8")
    assert "src.engine.infrastructure.local_widget_stack" in widget
    for name in ("run_bot.sh", "widget_stack.sh", "doctor.sh"):
        mode = (_REPO_ROOT / "tools" / "local" / name).stat().st_mode
        assert mode & stat.S_IXUSR, name
