"""Deployment runtime profile (``aws`` | ``local``) and project ``.env`` loading.

The upstream deployment is a single AWS host: the launcher pins some AI
endpoints to Amazon Bedrock, the widget stack lives behind nginx/gunicorn and
systemd, and the error detector expects the server's cron/systemd inventory.
None of that exists on an operator workstation.

This module is the single owner of the switch between the two environments.

* ``KORSTOCKSCAN_RUNTIME_PROFILE`` unset or ``aws`` keeps the server behavior
  exactly as it was.  Nothing in this module changes an AWS process.
* ``local`` selects ``LOCAL_PROFILE_ENV_DEFAULTS``.  They only remove
  dependencies on infrastructure a workstation does not have.  They never grant
  order authority, relax a broker/safety guard, or change a threshold.

Precedence for a local default key is ``.env`` (explicit operator choice) over
the local default.  An operator who does have a Bedrock key can therefore keep
Bedrock routes on a workstation by setting the route mode in ``.env``.

The module is import-light on purpose.  ``src.utils.constants`` snapshots
env-backed rules at import time, so the profile must be applied before that
import, and the launcher evaluates ``--shell-exports`` output with ``eval``.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path
from typing import Mapping, MutableMapping

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOTENV_PATH = PROJECT_ROOT / ".env"

RUNTIME_PROFILE_ENV = "KORSTOCKSCAN_RUNTIME_PROFILE"
PROFILE_AWS = "aws"
PROFILE_LOCAL = "local"
VALID_PROFILES = (PROFILE_AWS, PROFILE_LOCAL)

# Every key here removes a dependency on AWS-side infrastructure.  Adding a key
# that widens order authority or loosens a guard is out of contract.
LOCAL_PROFILE_ENV_DEFAULTS: dict[str, str] = {
    # entry_price is pinned to Bedrock (Qwen3 primary, Nova Lite v2 failback)
    # by the launcher and fails closed without a Bedrock key.  ``off`` sends it
    # through the normal OpenAI route like every other hot-path endpoint.
    "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE": "off",
    "KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE": "off",
    # holding_flow retries on Bedrock when OpenAI fails.  Without a key that
    # retry can only fail, so it is removed instead of left to error out.
    "KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS": "none",
    # The in-process detector audits the server's cron/systemd/postclose
    # inventory and would raise a permanent false alarm on a workstation.
    "KORSTOCKSCAN_ERROR_DETECTOR_ENABLED": "false",
}


# Keys src/run_bot.sh exports unconditionally as the aws provider contract.  By
# the time the profile is applied the launcher has already overwritten whatever
# the operator exported, so on the local profile only .env can choose another
# value for them.  Every other local default yields to an explicit export.
LAUNCHER_EXPORTED_KEYS = frozenset(
    {
        "KORSTOCKSCAN_BEDROCK_ENTRY_PRICE_ROUTE_MODE",
        "KORSTOCKSCAN_BEDROCK_NOVA_LITE_ROUTE_MODE",
        "KORSTOCKSCAN_OPENAI_PRIMARY_BEDROCK_FALLBACK_ENDPOINTS",
    }
)


class RuntimeProfileError(ValueError):
    """Raised when the configured runtime profile is not a known profile."""


def _strip_inline_comment(value: str) -> str:
    for index, char in enumerate(value):
        if char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index]
    return value


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines without executing shell syntax.

    Only the subset the project ``.env`` uses is supported: optional
    ``export``, optional matching quotes, ``#`` comments.  There is no variable
    expansion or command substitution, so a value can never run code.
    """

    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or not key or any(char.isspace() for char in key):
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        else:
            value = _strip_inline_comment(value).strip()
        values[key] = value
    return values


def read_dotenv(path: Path | None = None) -> dict[str, str]:
    """Return the project ``.env`` content, or an empty mapping when absent."""

    target = DOTENV_PATH if path is None else Path(path)
    try:
        return parse_dotenv_text(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        return {}


def load_project_dotenv(
    path: Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
    override: bool = False,
) -> dict[str, str]:
    """Copy ``.env`` values into the environment and return what was applied.

    An already exported variable wins unless ``override`` is set, matching the
    ``python-dotenv`` default the bot entrypoint relied on before.
    """

    target_env = os.environ if environ is None else environ
    applied: dict[str, str] = {}
    for key, value in read_dotenv(path).items():
        if not override and key in target_env:
            continue
        target_env[key] = value
        applied[key] = value
    return applied


def normalize_profile(value: object) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return PROFILE_AWS
    if text not in VALID_PROFILES:
        raise RuntimeProfileError(
            f"{RUNTIME_PROFILE_ENV}={value!r} is not supported; "
            f"use one of {', '.join(VALID_PROFILES)}"
        )
    return text


def resolve_runtime_profile(
    environ: Mapping[str, str] | None = None,
    dotenv_values: Mapping[str, str] | None = None,
) -> str:
    """Resolve the profile from the process env first, then the ``.env`` file."""

    source_env = os.environ if environ is None else environ
    raw = str(source_env.get(RUNTIME_PROFILE_ENV) or "").strip()
    if not raw:
        file_values = read_dotenv() if dotenv_values is None else dotenv_values
        raw = str(file_values.get(RUNTIME_PROFILE_ENV) or "").strip()
    return normalize_profile(raw)


def runtime_profile(environ: Mapping[str, str] | None = None) -> str:
    """Return the profile already present in the process environment."""

    source_env = os.environ if environ is None else environ
    return normalize_profile(source_env.get(RUNTIME_PROFILE_ENV))


def is_local_profile(environ: Mapping[str, str] | None = None) -> bool:
    return runtime_profile(environ) == PROFILE_LOCAL


def local_profile_env(
    dotenv_values: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the local profile environment, honoring explicit ``.env`` values."""

    file_values = read_dotenv() if dotenv_values is None else dotenv_values
    resolved = {RUNTIME_PROFILE_ENV: PROFILE_LOCAL}
    for key, default in LOCAL_PROFILE_ENV_DEFAULTS.items():
        explicit = file_values.get(key)
        resolved[key] = default if explicit is None else str(explicit)
    return resolved


def bootstrap_runtime_environment(
    *,
    environ: MutableMapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> str:
    """Load ``.env`` and apply the local profile to a Python entrypoint.

    Call this before importing ``src.utils.constants``.  Under the launcher the
    same values are already exported, so this is a no-op there; it exists for
    entrypoints started directly (web app, collectors, ``python bot_main.py``).
    Values are applied with ``setdefault`` so an explicit export always wins.
    """

    target_env = os.environ if environ is None else environ
    file_values = read_dotenv(dotenv_path)
    for key, value in file_values.items():
        target_env.setdefault(key, value)
    profile = resolve_runtime_profile(target_env, file_values)
    if profile == PROFILE_LOCAL:
        for key, value in local_profile_env(file_values).items():
            target_env.setdefault(key, value)
    return profile


def bootstrap_if_local(
    *,
    environ: MutableMapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> str:
    """Apply ``.env`` and local defaults only when the profile is ``local``.

    Secondary entrypoints (web app, collectors) never read ``.env`` on the
    server.  They use this instead of ``bootstrap_runtime_environment`` so the
    aws profile keeps that exact behavior and only a workstation picks up the
    operator's ``.env`` (widget keys, provider keys, profile defaults).
    """

    target_env = os.environ if environ is None else environ
    file_values = read_dotenv(dotenv_path)
    profile = resolve_runtime_profile(target_env, file_values)
    if profile != PROFILE_LOCAL:
        return profile
    return bootstrap_runtime_environment(environ=target_env, dotenv_path=dotenv_path)


def shell_exports(
    environ: Mapping[str, str] | None = None,
    dotenv_values: Mapping[str, str] | None = None,
) -> str:
    """Return ``export`` lines for the launcher, or an empty string on AWS.

    The launcher exports its AWS provider block unconditionally, so on the
    local profile those keys must be overwritten rather than filled in.  A
    local default the launcher does not own is skipped when the operator
    already exported it, which keeps the usual env-over-file precedence.
    """

    source_env = os.environ if environ is None else environ
    file_values = read_dotenv() if dotenv_values is None else dotenv_values
    if resolve_runtime_profile(source_env, file_values) != PROFILE_LOCAL:
        return ""
    lines: list[str] = []
    for key, value in local_profile_env(file_values).items():
        operator_exported = bool(str(source_env.get(key) or "").strip())
        if (
            key != RUNTIME_PROFILE_ENV
            and key not in LAUNCHER_EXPORTED_KEYS
            and operator_exported
        ):
            continue
        lines.append(f"export {key}={shlex.quote(value)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--shell-exports",
        action="store_true",
        help="print export lines for the active profile (empty on aws)",
    )
    group.add_argument(
        "--print-profile", action="store_true", help="print the resolved profile"
    )
    args = parser.parse_args(argv)
    try:
        if args.print_profile:
            print(resolve_runtime_profile())
        else:
            exports = shell_exports()
            if exports:
                print(exports)
    except RuntimeProfileError as exc:
        print(f"runtime profile error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
