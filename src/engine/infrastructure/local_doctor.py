"""Read-only preflight for running KORStockScan on a workstation.

It reports what still ties this checkout to the AWS deployment: the runtime
profile, AI provider keys versus the routes that need them, config and ``.env``
content, database, timezone, and tooling.  It prints key *names* only, never a
credential value, and it changes nothing: no token is issued, no order or
broker call is made, no file is written.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping

from src.engine.infrastructure.systemd_units import CANONICAL_PROJECT_DIR
from src.utils.runtime_profile import (
    DOTENV_PATH,
    LOCAL_PROFILE_ENV_DEFAULTS,
    PROFILE_AWS,
    PROFILE_LOCAL,
    RUNTIME_PROFILE_ENV,
    RuntimeProfileError,
    read_dotenv,
    resolve_runtime_profile,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_CANDIDATES = (
    PROJECT_ROOT / "data" / "config_prod.json",
    PROJECT_ROOT / "data" / "config_dev.json",
)
TOKEN_CACHE_PATH = PROJECT_ROOT / "data" / "runtime" / "kiwoom_token_cache.json"
WIDGET_STACK_STATE_PATH = (
    PROJECT_ROOT / "data" / "runtime" / "local_widget_stack" / "state.json"
)
REQUIRED_MODULES = (
    ("flask", "flask"),
    ("dotenv", "python-dotenv"),
    ("openai", "openai"),
    ("websockets", "websockets"),
    ("telebot", "pytelegrambotapi"),
    ("sqlalchemy", "SQLAlchemy"),
    ("psycopg2", "psycopg2-binary"),
)
REQUIRED_CONFIG_KEYS = ("KIWOOM_APPKEY", "KIWOOM_SECRETKEY", "TELEGRAM_TOKEN")
REAL_KIWOOM_BASE_URL = "https://api.kiwoom.com"
SOURCE_SCAN_DIRS = ("src", "deploy", "tools")
SOURCE_SCAN_SUFFIXES = {".py", ".sh", ".service", ".conf", ".ps1"}
# Read by libraries or by this project's loaders rather than by a literal
# os.getenv call, so a source scan would wrongly flag them as unused.
ENV_KEYS_KNOWN_EXTERNAL = frozenset({"OPENAI_API_KEYS", "TZ", "PYTHONPATH"})
ENV_PREFIX = "KORSTOCKSCAN_"

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    message: str
    hint: str = ""


def _load_config(paths=CONFIG_CANDIDATES) -> tuple[Path | None, dict]:
    for path in paths:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return path, {}
        return path, payload if isinstance(payload, dict) else {}
    return None, {}


def _has_value(mapping: Mapping[str, object], prefix: str) -> bool:
    return any(
        str(key).startswith(prefix) and str(value or "").strip()
        for key, value in mapping.items()
    )


def check_profile(
    environ: Mapping[str, str], dotenv_values: Mapping[str, str]
) -> tuple[str | None, CheckResult]:
    try:
        profile = resolve_runtime_profile(environ, dotenv_values)
    except RuntimeProfileError as exc:
        return None, CheckResult(
            "runtime_profile",
            FAIL,
            str(exc),
            f".env 의 {RUNTIME_PROFILE_ENV} 값을 aws 또는 local 로 고치세요.",
        )
    on_server_path = str(PROJECT_ROOT) == CANONICAL_PROJECT_DIR
    if profile == PROFILE_AWS and not on_server_path:
        return profile, CheckResult(
            "runtime_profile",
            WARN,
            f"profile=aws 인데 서버 경로({CANONICAL_PROJECT_DIR})가 아닙니다: {PROJECT_ROOT}",
            f".env 에 {RUNTIME_PROFILE_ENV}=local 을 추가하거나 "
            "tools/local/run_bot.sh 로 실행하세요.",
        )
    return profile, CheckResult("runtime_profile", OK, f"profile={profile}")


def check_python_modules() -> CheckResult:
    missing = [
        package
        for module, package in REQUIRED_MODULES
        if importlib.util.find_spec(module) is None
    ]
    if missing:
        return CheckResult(
            "python_packages",
            FAIL,
            "필수 패키지 없음: " + ", ".join(missing),
            ".venv 에서 pip install -r requirements.txt 를 실행하세요.",
        )
    return CheckResult("python_packages", OK, "필수 패키지 설치됨")


def check_config(config_path: Path | None, config: Mapping[str, object]) -> CheckResult:
    if config_path is None:
        return CheckResult(
            "config_file",
            FAIL,
            "data/config_prod.json (또는 config_dev.json) 이 없습니다.",
            "cp data/config_sample.json data/config_prod.json 후 키를 채우세요.",
        )
    if not config:
        return CheckResult(
            "config_file", FAIL, f"{config_path.name} 을 JSON 객체로 읽지 못했습니다."
        )
    missing = [
        key for key in REQUIRED_CONFIG_KEYS if not str(config.get(key) or "").strip()
    ]
    if missing:
        return CheckResult(
            "config_file",
            FAIL,
            f"{config_path.name} 필수 키 없음: " + ", ".join(missing),
            "TELEGRAM_TOKEN 이 비면 봇과 테스트가 import 단계에서 종료됩니다.",
        )
    base_url = str(config.get("KIWOOM_BASE_URL") or REAL_KIWOOM_BASE_URL)
    mode = "실거래 서버" if base_url == REAL_KIWOOM_BASE_URL else "모의투자 서버"
    return CheckResult(
        "config_file", OK, f"{config_path.name} 사용 · Kiwoom {mode} ({base_url})"
    )


def check_ai_providers(
    profile: str | None,
    environ: Mapping[str, str],
    dotenv_values: Mapping[str, str],
    config: Mapping[str, object],
) -> list[CheckResult]:
    merged_env = {**dotenv_values, **environ}
    results: list[CheckResult] = []
    has_openai = _has_value(merged_env, "OPENAI_API_KEY") or _has_value(
        config, "OPENAI_API_KEY"
    )
    results.append(
        CheckResult("openai_key", OK, "OpenAI 키 설정됨")
        if has_openai
        else CheckResult(
            "openai_key",
            FAIL,
            "OpenAI 키가 없습니다. AI 엔진이 비활성화됩니다.",
            ".env 에 OPENAI_API_KEY 를 넣으세요.",
        )
    )
    has_bedrock = (
        bool(str(merged_env.get("AWS_BEARER_TOKEN_BEDROCK") or "").strip())
        or _has_value(config, "BEDROCK_API_KEY")
        or _has_value(config, "AWS_BEARER_TOKEN_BEDROCK")
    )
    if profile == PROFILE_LOCAL:
        entry_price_mode = str(
            dotenv_values.get("KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE")
            or LOCAL_PROFILE_ENV_DEFAULTS["KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE"]
        ).lower()
    else:
        # src/run_bot.sh exports this for the aws profile regardless of .env.
        entry_price_mode = "primary"
    if entry_price_mode == "primary" and not has_bedrock:
        results.append(
            CheckResult(
                "bedrock_route",
                FAIL,
                "진입가(entry_price) AI 판단이 AWS Bedrock 전용인데 Bedrock 키가 없습니다. "
                "OpenAI 로 넘어가지 않고 매번 실패합니다.",
                f"{RUNTIME_PROFILE_ENV}=local 로 실행하면 OpenAI 경로를 씁니다.",
            )
        )
    elif entry_price_mode == "primary":
        results.append(
            CheckResult("bedrock_route", OK, "Bedrock 키 설정됨 (entry_price=Bedrock)")
        )
    else:
        results.append(
            CheckResult(
                "bedrock_route",
                OK,
                "Bedrock 미사용 · 모든 hot-path AI 판단이 OpenAI 경로",
            )
        )
    return results


def _referenced_names(names: set[str], root: Path = PROJECT_ROOT) -> set[str]:
    """Return the subset of ``names`` the project source refers to by name.

    A name counts only as a whole quoted string or a shell variable reference.
    A bare substring match would treat ``ERROR_DETECTOR_ENABLED`` as read
    because ``KORSTOCKSCAN_ERROR_DETECTOR_ENABLED`` contains it.
    """

    needles = {
        name: (f'"{name}"', f"'{name}'", f"${name}", f"${{{name}") for name in names
    }
    remaining = set(names)
    found: set[str] = set()
    for directory in SOURCE_SCAN_DIRS:
        for path in (root / directory).rglob("*"):
            if not remaining:
                return found
            if path.suffix not in SOURCE_SCAN_SUFFIXES or not path.is_file():
                continue
            if "tests" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            hits = {
                name
                for name in remaining
                if any(needle in text for needle in needles[name])
            }
            found |= hits
            remaining -= hits
    return found


def check_dotenv_keys(
    dotenv_values: Mapping[str, str], root: Path = PROJECT_ROOT
) -> CheckResult:
    if not dotenv_values:
        return CheckResult(
            "dotenv_keys",
            WARN,
            f"{DOTENV_PATH.name} 이 없거나 비어 있습니다.",
            "cp .env.example .env 후 값을 채우세요.",
        )
    candidates = set(dotenv_values) - ENV_KEYS_KNOWN_EXTERNAL
    # The code reads project settings as KORSTOCKSCAN_<NAME>.  A key written
    # without the prefix is silently ignored even though it looks right.
    prefixed = {
        f"{ENV_PREFIX}{name}": name
        for name in candidates
        if not name.startswith(ENV_PREFIX)
    }
    missing_prefix = sorted(
        prefixed[name] for name in _referenced_names(set(prefixed), root)
    )
    remaining = candidates - set(missing_prefix)
    unused = sorted(remaining - _referenced_names(remaining, root))
    problems: list[str] = []
    if missing_prefix:
        problems.append(
            "접두사 누락으로 무시되는 키: "
            + ", ".join(f"{name} → {ENV_PREFIX}{name}" for name in missing_prefix)
        )
    if unused:
        problems.append("코드 어디에서도 읽지 않는 키: " + ", ".join(unused))
    if problems:
        return CheckResult(
            "dotenv_keys",
            WARN,
            ".env 에 효과가 없는 설정이 있습니다. " + " / ".join(problems),
            "쓸 수 있는 키는 docs/local-runtime.md 의 설정 표를 확인하세요.",
        )
    return CheckResult(
        "dotenv_keys", OK, f".env 키 {len(dotenv_values)}개 모두 코드에서 사용됨"
    )


def check_database(timeout_sec: int = 3) -> CheckResult:
    try:
        from sqlalchemy import create_engine, text

        from src.utils.constants import POSTGRES_URL
    except Exception as exc:
        return CheckResult(
            "database", FAIL, f"DB 모듈 import 실패: {type(exc).__name__}"
        )
    try:
        engine = create_engine(
            POSTGRES_URL, connect_args={"connect_timeout": timeout_sec}
        )
        with engine.connect() as connection:
            connection.execute(text("select 1"))
        engine.dispose()
    except Exception as exc:
        return CheckResult(
            "database",
            FAIL,
            f"PostgreSQL 연결 실패: {type(exc).__name__}",
            "src/utils/constants.py 의 POSTGRES_URL(localhost:5432, DB korstockscan, "
            "계정 quant_admin)과 같은 DB/계정을 로컬에 만들어야 합니다.",
        )
    return CheckResult(
        "database", OK, "PostgreSQL 연결됨 (localhost:5432/korstockscan)"
    )


def check_timezone() -> CheckResult:
    offset = datetime.now().astimezone().utcoffset()
    hours = (offset.total_seconds() / 3600) if offset is not None else None
    if hours != 9:
        return CheckResult(
            "timezone",
            FAIL,
            f"시스템 시간대가 KST(+09:00)가 아닙니다 (UTC{hours:+.1f}).",
            "장 시간·스케줄 판단이 시스템 로컬 시각을 씁니다. "
            "sudo timedatectl set-timezone Asia/Seoul",
        )
    return CheckResult("timezone", OK, "시스템 시간대 KST")


def check_tooling() -> CheckResult:
    missing = [tool for tool in ("tmux", "flock") if shutil.which(tool) is None]
    if missing:
        return CheckResult(
            "tooling",
            WARN,
            "없는 도구: " + ", ".join(missing),
            "restart.sh 는 tmux 세션 'bot' 을, 장전 wrapper 는 flock 을 사용합니다.",
        )
    return CheckResult("tooling", OK, "tmux, flock 사용 가능")


def check_token_cache(now_ts: float | None = None) -> CheckResult:
    try:
        payload = json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
        expires_at = float(payload.get("expires_at") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return CheckResult(
            "kiwoom_token_cache",
            WARN,
            "공유 Kiwoom 토큰 캐시가 없습니다.",
            "봇을 실행하거나 tools/local/widget_stack.sh start (token-keeper) 로 생성됩니다. "
            "없으면 위젯이 shared_token_unavailable 을 반환합니다.",
        )
    remaining = expires_at - (time.time() if now_ts is None else now_ts)
    if remaining <= 0:
        return CheckResult(
            "kiwoom_token_cache",
            WARN,
            "공유 Kiwoom 토큰 캐시가 만료됐습니다.",
            "봇 또는 위젯 스택의 token-keeper 가 갱신합니다.",
        )
    return CheckResult(
        "kiwoom_token_cache",
        OK,
        f"공유 Kiwoom 토큰 유효 (남은 시간 {int(remaining // 3600)}h)",
    )


def check_layout() -> CheckResult:
    if str(PROJECT_ROOT) == CANONICAL_PROJECT_DIR:
        return CheckResult("checkout_path", OK, "서버 표준 경로")
    return CheckResult(
        "checkout_path",
        OK,
        f"{PROJECT_ROOT} · deploy/systemd 유닛은 설치 스크립트가 이 경로로 자동 변환합니다.",
    )


def check_widget_stack() -> CheckResult:
    try:
        state = json.loads(WIDGET_STACK_STATE_PATH.read_text(encoding="utf-8"))
        pid = int(state.get("supervisor_pid") or 0)
        os.kill(pid, 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return CheckResult(
            "widget_stack",
            OK,
            "로컬 위젯 스택 꺼져 있음 (필요하면 tools/local/widget_stack.sh start)",
        )
    return CheckResult(
        "widget_stack",
        OK,
        f"로컬 위젯 스택 실행 중 · {state.get('widget_endpoint_url')}",
    )


def run_checks(
    environ: Mapping[str, str] | None = None,
    *,
    include_database: bool = True,
) -> list[CheckResult]:
    source_env = os.environ if environ is None else environ
    dotenv_values = read_dotenv()
    config_path, config = _load_config()
    profile, profile_result = check_profile(source_env, dotenv_values)
    results = [
        profile_result,
        check_layout(),
        check_python_modules(),
        check_config(config_path, config),
        *check_ai_providers(profile, source_env, dotenv_values, config),
        check_dotenv_keys(dotenv_values),
    ]
    if include_database:
        results.append(check_database())
    results.extend(
        [check_timezone(), check_tooling(), check_token_cache(), check_widget_stack()]
    )
    return results


def format_results(results: list[CheckResult]) -> str:
    labels = {OK: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]"}
    lines = ["KORStockScan 로컬 실행 점검"]
    for result in results:
        lines.append(f"{labels[result.status]} {result.name}: {result.message}")
        if result.hint and result.status != OK:
            lines.append(f"        → {result.hint}")
    fail_count = sum(1 for result in results if result.status == FAIL)
    warn_count = sum(1 for result in results if result.status == WARN)
    lines.append(f"결과: FAIL {fail_count} · WARN {warn_count} · 전체 {len(results)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--skip-database", action="store_true")
    args = parser.parse_args(argv)
    results = run_checks(include_database=not args.skip_database)
    if args.json:
        print(
            json.dumps(
                [asdict(result) for result in results], ensure_ascii=False, indent=2
            )
        )
    else:
        print(format_results(results))
    return 1 if any(result.status == FAIL for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
