from __future__ import annotations

import json
import time
from pathlib import Path

from src.engine.infrastructure import local_doctor as doctor
from src.utils import runtime_profile as rp

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _statuses(results) -> dict[str, str]:
    return {result.name: result.status for result in results}


def test_aws_profile_outside_the_server_path_is_flagged(monkeypatch):
    monkeypatch.setattr(doctor, "PROJECT_ROOT", Path("/home/kim/KORStockScan-main"))
    profile, result = doctor.check_profile({}, {})
    assert profile == rp.PROFILE_AWS
    assert result.status == doctor.WARN
    assert "KORSTOCKSCAN_RUNTIME_PROFILE=local" in result.hint

    profile, result = doctor.check_profile({}, {rp.RUNTIME_PROFILE_ENV: "local"})
    assert (profile, result.status) == (rp.PROFILE_LOCAL, doctor.OK)

    monkeypatch.setattr(doctor, "PROJECT_ROOT", Path("/home/ubuntu/KORStockScan"))
    assert doctor.check_profile({}, {})[1].status == doctor.OK


def test_unknown_profile_is_a_failure():
    profile, result = doctor.check_profile({rp.RUNTIME_PROFILE_ENV: "loca"}, {})
    assert profile is None
    assert result.status == doctor.FAIL


def test_bedrock_only_entry_price_without_a_key_is_the_reported_blocker():
    openai_env = {"OPENAI_API_KEY": "sk-test"}

    aws = _statuses(doctor.check_ai_providers(rp.PROFILE_AWS, {}, openai_env, {}))
    assert aws == {"openai_key": doctor.OK, "bedrock_route": doctor.FAIL}

    local = _statuses(doctor.check_ai_providers(rp.PROFILE_LOCAL, {}, openai_env, {}))
    assert local == {"openai_key": doctor.OK, "bedrock_route": doctor.OK}

    aws_with_key = _statuses(
        doctor.check_ai_providers(
            rp.PROFILE_AWS, {}, openai_env, {"BEDROCK_API_KEY_2": "key"}
        )
    )
    assert aws_with_key["bedrock_route"] == doctor.OK


def test_local_profile_that_keeps_bedrock_still_needs_a_key():
    dotenv = {
        "OPENAI_API_KEY": "sk-test",
        "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "primary",
    }
    without_key = _statuses(doctor.check_ai_providers(rp.PROFILE_LOCAL, {}, dotenv, {}))
    assert without_key["bedrock_route"] == doctor.FAIL
    with_key = _statuses(
        doctor.check_ai_providers(
            rp.PROFILE_LOCAL, {"AWS_BEARER_TOKEN_BEDROCK": "token"}, dotenv, {}
        )
    )
    assert with_key["bedrock_route"] == doctor.OK


def test_missing_openai_key_is_a_failure():
    results = _statuses(doctor.check_ai_providers(rp.PROFILE_LOCAL, {}, {}, {}))
    assert results["openai_key"] == doctor.FAIL
    from_config = _statuses(
        doctor.check_ai_providers(rp.PROFILE_LOCAL, {}, {}, {"OPENAI_API_KEY": "k"})
    )
    assert from_config["openai_key"] == doctor.OK


def _fake_source_tree(tmp_path: Path) -> Path:
    for directory in doctor.SOURCE_SCAN_DIRS:
        (tmp_path / directory).mkdir()
    (tmp_path / "src" / "settings.py").write_text(
        "import os\n"
        'USED = os.getenv("KORSTOCKSCAN_USED_FLAG")\n'
        'ENABLED = os.getenv("KORSTOCKSCAN_ERROR_DETECTOR_ENABLED")\n'
        'RULE = getattr(object, "ERROR_DETECTOR_ENABLED", True)\n'
        'KEY = os.environ.get("OPENAI_API_KEY")\n',
        encoding="utf-8",
    )
    (tmp_path / "deploy" / "run.sh").write_text(
        'echo "${KORSTOCKSCAN_SHELL_FLAG:-}"\n', encoding="utf-8"
    )
    tests_dir = tmp_path / "src" / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_x.py").write_text(
        'os.getenv("KORSTOCKSCAN_ONLY_IN_TESTS")\n', encoding="utf-8"
    )
    return tmp_path


def test_ineffective_dotenv_keys_are_named_with_the_reason(tmp_path):
    root = _fake_source_tree(tmp_path)
    result = doctor.check_dotenv_keys(
        {
            "KORSTOCKSCAN_USED_FLAG": "1",
            "KORSTOCKSCAN_SHELL_FLAG": "1",
            "OPENAI_API_KEY": "sk-secret-value",
            "ERROR_DETECTOR_ENABLED": "false",
            "KORSTOCKSCAN_SCALPING_AI_ROUTE": "openai",
            "KORSTOCKSCAN_ONLY_IN_TESTS": "1",
            "IS_MOCK": "true",
        },
        root,
    )
    assert result.status == doctor.WARN
    assert (
        "ERROR_DETECTOR_ENABLED → KORSTOCKSCAN_ERROR_DETECTOR_ENABLED" in result.message
    )
    unused_part = result.message.split("코드 어디에서도 읽지 않는 키: ")[1]
    assert unused_part.split(", ") == [
        "IS_MOCK",
        "KORSTOCKSCAN_ONLY_IN_TESTS",
        "KORSTOCKSCAN_SCALPING_AI_ROUTE",
    ]
    assert "sk-secret-value" not in result.message + result.hint


def test_effective_dotenv_keys_pass(tmp_path):
    root = _fake_source_tree(tmp_path)
    result = doctor.check_dotenv_keys(
        {"KORSTOCKSCAN_USED_FLAG": "1", "OPENAI_API_KEY": "sk-secret-value"}, root
    )
    assert result.status == doctor.OK
    assert doctor.check_dotenv_keys({}, root).status == doctor.WARN


def test_every_key_in_the_env_example_is_read_by_the_code():
    example = rp.read_dotenv(_REPO_ROOT / ".env.example")
    assert example == {rp.RUNTIME_PROFILE_ENV: "local", "OPENAI_API_KEY": ""}
    commented = [
        line.lstrip("#").split("=")[0]
        for line in (_REPO_ROOT / ".env.example").read_text("utf-8").splitlines()
        if line.startswith("#") and "=" in line and " " not in line
    ]
    assert len(commented) >= 6
    documented = {key: "x" for key in [*example, *commented]}
    assert doctor.check_dotenv_keys(documented).status == doctor.OK


def test_config_check_names_missing_keys_and_the_broker_target(tmp_path):
    assert doctor.check_config(None, {}).status == doctor.FAIL

    path = tmp_path / "config_prod.json"
    partial = {"KIWOOM_APPKEY": "app-secret", "KIWOOM_SECRETKEY": "s"}
    result = doctor.check_config(path, partial)
    assert result.status == doctor.FAIL
    assert "TELEGRAM_TOKEN" in result.message
    assert "app-secret" not in result.message

    complete = {**partial, "TELEGRAM_TOKEN": "1:token"}
    real = doctor.check_config(path, complete)
    assert (real.status, "실거래 서버" in real.message) == (doctor.OK, True)
    mock = doctor.check_config(
        path, {**complete, "KIWOOM_BASE_URL": "https://mockapi.kiwoom.com"}
    )
    assert "모의투자 서버" in mock.message


def test_config_sample_is_tracked_valid_and_points_at_the_mock_broker():
    sample = json.loads(
        (_REPO_ROOT / "data" / "config_sample.json").read_text(encoding="utf-8")
    )
    for key in doctor.REQUIRED_CONFIG_KEYS:
        assert sample[key] == "", key
    assert sample["KIWOOM_BASE_URL"] == "https://mockapi.kiwoom.com"
    assert "mockapi" in sample["KIWOOM_WS_URI"]


def test_token_cache_check_never_exposes_the_token(tmp_path, monkeypatch):
    cache = tmp_path / "kiwoom_token_cache.json"
    monkeypatch.setattr(doctor, "TOKEN_CACHE_PATH", cache)
    assert doctor.check_token_cache().status == doctor.WARN

    cache.write_text(
        json.dumps({"access_token": "TOP-SECRET", "expires_at": time.time() + 7200}),
        encoding="utf-8",
    )
    valid = doctor.check_token_cache()
    assert valid.status == doctor.OK
    assert "TOP-SECRET" not in valid.message

    cache.write_text(
        json.dumps({"access_token": "TOP-SECRET", "expires_at": time.time() - 5}),
        encoding="utf-8",
    )
    assert doctor.check_token_cache().status == doctor.WARN


def test_exit_code_reflects_failures_only(monkeypatch, capsys):
    warn_only = [
        doctor.CheckResult("a", doctor.OK, "fine"),
        doctor.CheckResult("b", doctor.WARN, "careful", "do this"),
    ]
    monkeypatch.setattr(doctor, "run_checks", lambda **_kwargs: warn_only)
    assert doctor.main([]) == 0
    output = capsys.readouterr().out
    assert "[WARN] b: careful" in output
    assert "→ do this" in output
    assert "FAIL 0 · WARN 1 · 전체 2" in output

    failing = [*warn_only, doctor.CheckResult("c", doctor.FAIL, "broken")]
    monkeypatch.setattr(doctor, "run_checks", lambda **_kwargs: failing)
    assert doctor.main(["--json"]) == 1
    assert json.loads(capsys.readouterr().out)[2]["status"] == doctor.FAIL


def test_run_checks_is_read_only(tmp_path, monkeypatch):
    before = {
        path: path.stat().st_mtime_ns
        for path in (_REPO_ROOT / "data").rglob("*")
        if path.is_file()
    }
    results = doctor.run_checks({}, include_database=False)
    assert {result.status for result in results} <= {
        doctor.OK,
        doctor.WARN,
        doctor.FAIL,
    }
    assert "database" not in _statuses(results)
    after = {
        path: path.stat().st_mtime_ns
        for path in (_REPO_ROOT / "data").rglob("*")
        if path.is_file()
    }
    assert after == before
