from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.utils import runtime_profile as rp

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUN_BOT = _REPO_ROOT / "src" / "run_bot.sh"

# The local profile may only remove AWS-side infrastructure dependencies.  A
# key added outside this list (order authority, sizing, thresholds, guards)
# must be a deliberate, reviewed change to this contract.
_ALLOWED_LOCAL_PROFILE_KEYS = {
    "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE",
    "KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE",
    "KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS",
    "KORSTOCKSCAN_ERROR_DETECTOR_ENABLED",
}


def test_local_profile_keys_are_limited_to_infrastructure_dependencies():
    assert set(rp.LOCAL_PROFILE_ENV_DEFAULTS) == _ALLOWED_LOCAL_PROFILE_KEYS
    assert rp.LAUNCHER_EXPORTED_KEYS < set(rp.LOCAL_PROFILE_ENV_DEFAULTS)


def test_parse_dotenv_supports_quotes_comments_and_never_expands():
    values = rp.parse_dotenv_text("""
        # comment
        export PLAIN=value
        QUOTED="two words"
        SINGLE='x # not a comment'
        INLINE=abc # trailing comment
        HASH=abc#def
        SUBST=$(touch /tmp/should-not-run)
        EMPTY=
        not a key=1
        """)
    assert values == {
        "PLAIN": "value",
        "QUOTED": "two words",
        "SINGLE": "x # not a comment",
        "INLINE": "abc",
        "HASH": "abc#def",
        "SUBST": "$(touch /tmp/should-not-run)",
        "EMPTY": "",
    }


def test_profile_defaults_to_aws_and_process_env_wins_over_dotenv():
    assert rp.resolve_runtime_profile({}, {}) == rp.PROFILE_AWS
    assert (
        rp.resolve_runtime_profile({}, {rp.RUNTIME_PROFILE_ENV: "LOCAL"})
        == rp.PROFILE_LOCAL
    )
    assert (
        rp.resolve_runtime_profile(
            {rp.RUNTIME_PROFILE_ENV: "aws"}, {rp.RUNTIME_PROFILE_ENV: "local"}
        )
        == rp.PROFILE_AWS
    )
    assert rp.runtime_profile({}) == rp.PROFILE_AWS
    assert rp.is_local_profile({rp.RUNTIME_PROFILE_ENV: "local"}) is True


def test_unknown_profile_fails_instead_of_silently_running_as_aws():
    with pytest.raises(rp.RuntimeProfileError):
        rp.resolve_runtime_profile({rp.RUNTIME_PROFILE_ENV: "loca"}, {})
    with pytest.raises(rp.RuntimeProfileError):
        rp.resolve_runtime_profile({}, {rp.RUNTIME_PROFILE_ENV: "prod"})


def test_aws_profile_exports_nothing():
    aws_block = {"KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary"}
    assert rp.shell_exports(aws_block, {}) == ""
    assert rp.shell_exports({**aws_block, rp.RUNTIME_PROFILE_ENV: "aws"}, {}) == ""


def test_local_profile_overwrites_the_launcher_provider_block():
    launcher_env = {
        rp.RUNTIME_PROFILE_ENV: "local",
        "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary",
        "KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE": "off",
        "KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS": "holding_flow",
    }
    assert rp.shell_exports(launcher_env, {}).splitlines() == [
        "export KORSTOCKSCAN_RUNTIME_PROFILE=local",
        "export KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=off",
        "export KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE=off",
        "export KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS=none",
        "export KORSTOCKSCAN_ERROR_DETECTOR_ENABLED=false",
    ]


def test_dotenv_can_keep_bedrock_on_a_workstation_that_has_a_key():
    exports = rp.shell_exports(
        {"KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary"},
        {
            rp.RUNTIME_PROFILE_ENV: "local",
            "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary",
        },
    )
    assert "export KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=primary" in exports
    assert "export KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE=off" in exports


def test_operator_export_wins_for_keys_the_launcher_does_not_own():
    exports = rp.shell_exports(
        {
            rp.RUNTIME_PROFILE_ENV: "local",
            "KORSTOCKSCAN_ERROR_DETECTOR_ENABLED": "true",
        },
        {},
    )
    assert "KORSTOCKSCAN_ERROR_DETECTOR_ENABLED" not in exports


def test_shell_exports_quote_values_before_the_launcher_evals_them(tmp_path):
    exports = rp.shell_exports(
        {},
        {
            rp.RUNTIME_PROFILE_ENV: "local",
            "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "off; touch pwned",
        },
    )
    completed = subprocess.run(
        [
            "bash",
            "-c",
            'eval "$1" && printf %s "$KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE"',
            "_",
            exports,
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    )
    assert completed.stdout == "off; touch pwned"
    assert list(tmp_path.iterdir()) == []


def test_bootstrap_applies_local_defaults_without_overriding_exports(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "KORSTOCKSCAN_RUNTIME_PROFILE=local\nOPENAI_API_KEY=from-file\n",
        encoding="utf-8",
    )
    environ = {
        "OPENAI_API_KEY": "exported",
        "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary",
    }
    profile = rp.bootstrap_runtime_environment(environ=environ, dotenv_path=dotenv)
    assert profile == rp.PROFILE_LOCAL
    assert environ["OPENAI_API_KEY"] == "exported"
    assert environ["KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE"] == "primary"
    assert environ["KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS"] == "none"
    assert environ["KORSTOCKSCAN_ERROR_DETECTOR_ENABLED"] == "false"
    assert environ[rp.RUNTIME_PROFILE_ENV] == "local"


def test_bootstrap_on_aws_loads_dotenv_but_adds_no_profile_keys(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("OPENAI_API_KEY=from-file\n", encoding="utf-8")
    environ: dict[str, str] = {}
    assert (
        rp.bootstrap_runtime_environment(environ=environ, dotenv_path=dotenv)
        == rp.PROFILE_AWS
    )
    assert environ == {"OPENAI_API_KEY": "from-file"}


def test_secondary_entrypoints_ignore_dotenv_on_the_aws_profile(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("OPENAI_API_KEY=from-file\n", encoding="utf-8")
    environ: dict[str, str] = {}
    assert rp.bootstrap_if_local(environ=environ, dotenv_path=dotenv) == rp.PROFILE_AWS
    assert environ == {}

    dotenv.write_text(
        "OPENAI_API_KEY=from-file\nKORSTOCKSCAN_RUNTIME_PROFILE=local\n",
        encoding="utf-8",
    )
    assert (
        rp.bootstrap_if_local(environ=environ, dotenv_path=dotenv) == rp.PROFILE_LOCAL
    )
    assert environ["OPENAI_API_KEY"] == "from-file"
    assert environ["KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE"] == "off"


def _trading_rules(extra_env: dict[str, str]) -> dict:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("KORSTOCKSCAN_")
    }
    env.update(extra_env)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from src.utils.constants import TRADING_RULES as T; "
            "print(json.dumps({'endpoints': list("
            "T.OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS), "
            "'detector': T.ERROR_DETECTOR_ENABLED}))",
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=_REPO_ROOT,
        env=env,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_trading_rules_keep_server_defaults_without_the_profile():
    assert _trading_rules({}) == {"endpoints": ["holding_flow"], "detector": True}
    # An empty value has always meant "not configured" and must stay that way.
    assert _trading_rules(
        {"KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS": ""}
    ) == {"endpoints": ["holding_flow"], "detector": True}


def test_trading_rules_honor_the_local_profile_values():
    assert _trading_rules(dict(rp.LOCAL_PROFILE_ENV_DEFAULTS)) == {
        "endpoints": [],
        "detector": False,
    }


def _launcher_script() -> str:
    return _RUN_BOT.read_text(encoding="utf-8")


def test_launcher_applies_the_profile_after_its_provider_block():
    script = _launcher_script()
    loop = script[script.index("while true; do") :]
    reset_at = loop.index("reset_runtime_profile_env")
    block_at = loop.index("export KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=primary")
    apply_at = loop.index("apply_runtime_profile_env || exit 1")
    handoff_at = loop.index("THRESHOLD_RUNTIME_ENV=")
    assert reset_at < block_at < apply_at < handoff_at
    # Every later export of a launcher-owned key would silently undo the
    # profile, so the provider block must be the last place they are set.
    for key in rp.LAUNCHER_EXPORTED_KEYS:
        assert f"export {key}=" in loop[:apply_at]
        assert f"export {key}=" not in loop[apply_at:]
    for key in set(rp.LOCAL_PROFILE_ENV_DEFAULTS) - rp.LAUNCHER_EXPORTED_KEYS:
        assert f"export {key}=" not in script


def _run_launcher_profile_functions(tmp_path, body: str, env: dict[str, str]):
    """Run the launcher's profile functions against the real Python module.

    ``../.venv/bin/python`` is replaced by a wrapper so the test does not
    depend on a checkout-local virtualenv or on the developer's own ``.env``:
    the ``.env`` content comes from ``TEST_DOTENV_JSON``.
    """

    script = _launcher_script()
    functions = script[
        script.index('RUNTIME_PROFILE_INHERITED="') : script.index(
            "reset_runtime_policy_env_before_handoff()"
        )
    ]
    workdir = tmp_path / "src"
    venv_bin = tmp_path / ".venv" / "bin"
    workdir.mkdir(exist_ok=True)
    venv_bin.mkdir(parents=True, exist_ok=True)
    wrapper = venv_bin / "python"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f'PYTHONPATH="{_REPO_ROOT}" exec "{sys.executable}" -c '
        '"import json, os, sys\n'
        "from src.utils import runtime_profile as rp\n"
        "try:\n"
        "    out = rp.shell_exports(os.environ, "
        "json.loads(os.environ['TEST_DOTENV_JSON']))\n"
        "except rp.RuntimeProfileError:\n"
        "    sys.exit(2)\n"
        'print(out) if out else None"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("KORSTOCKSCAN_")
    }
    clean_env.update(env)
    return subprocess.run(
        ["bash", "-c", functions + "\n" + body],
        capture_output=True,
        text=True,
        cwd=workdir,
        env=clean_env,
    )


_AWS_BLOCK = """
aws_block() {
    export KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS=holding_flow
    export KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE=off
    export KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE=primary
}
show() {
    printf '%s|%s|%s|%s\\n' \
        "${KORSTOCKSCAN_RUNTIME_PROFILE:-unset}" \
        "${KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE:-unset}" \
        "${KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS:-unset}" \
        "${KORSTOCKSCAN_ERROR_DETECTOR_ENABLED:-unset}"
}
"""


def test_launcher_leaves_the_server_env_untouched_on_aws(tmp_path):
    result = _run_launcher_profile_functions(
        tmp_path,
        _AWS_BLOCK + "reset_runtime_profile_env; aws_block; "
        "apply_runtime_profile_env >/dev/null || exit 9; show",
        {"TEST_DOTENV_JSON": "{}"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "unset|primary|holding_flow|unset"


def test_launcher_switches_ai_routes_on_the_local_profile(tmp_path):
    result = _run_launcher_profile_functions(
        tmp_path,
        _AWS_BLOCK + "reset_runtime_profile_env; aws_block; "
        "apply_runtime_profile_env >/dev/null || exit 9; show; "
        # next supervisor iteration: the exported profile must survive
        "reset_runtime_profile_env; aws_block; "
        "apply_runtime_profile_env >/dev/null || exit 9; show",
        {"TEST_DOTENV_JSON": "{}", "KORSTOCKSCAN_RUNTIME_PROFILE": "local"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["local|off|none|false"] * 2


def test_launcher_follows_a_dotenv_profile_change_across_restarts(tmp_path):
    result = _run_launcher_profile_functions(
        tmp_path,
        _AWS_BLOCK + "reset_runtime_profile_env; aws_block; "
        "apply_runtime_profile_env >/dev/null || exit 9; show; "
        # the operator removes the profile from .env and restarts the child
        "export TEST_DOTENV_JSON='{}'; "
        "reset_runtime_profile_env; aws_block; "
        "apply_runtime_profile_env >/dev/null || exit 9; show",
        {"TEST_DOTENV_JSON": json.dumps({"KORSTOCKSCAN_RUNTIME_PROFILE": "local"})},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == [
        "local|off|none|false",
        "unset|primary|holding_flow|unset",
    ]


def test_launcher_refuses_to_start_on_an_unknown_profile(tmp_path):
    result = _run_launcher_profile_functions(
        tmp_path,
        _AWS_BLOCK + "aws_block; apply_runtime_profile_env || exit 7; show",
        {"TEST_DOTENV_JSON": "{}", "KORSTOCKSCAN_RUNTIME_PROFILE": "loca"},
    )
    assert result.returncode == 7
    assert "runtime profile env 계산 실패" in result.stdout
