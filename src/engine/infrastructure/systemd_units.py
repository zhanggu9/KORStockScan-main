"""Render and read the repository's systemd units for a non-AWS checkout.

``deploy/systemd`` is written for the server layout: the project lives at
``/home/ubuntu/KORStockScan`` and services run as ``ubuntu``.  Those files stay
the single source of truth.  This module only rewrites that layout to the
checkout that is actually installing or launching them, so a workstation never
needs a hand-edited copy and the two layouts cannot drift.

It has two consumers:

* installers call ``render`` to produce units for the local path/user before
  copying them into ``/etc/systemd/system``;
* the local widget stack reads ``ExecStart``/``ExecCondition``/``Environment``
  from a unit to run the same command without systemd.

Rendering changes paths and the service account only.  It never adds, removes,
or enables a unit, and it does not touch any ``Environment`` policy value.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SYSTEMD_UNIT_DIR = PROJECT_ROOT / "deploy" / "systemd"

CANONICAL_PROJECT_DIR = "/home/ubuntu/KORStockScan"
CANONICAL_SERVICE_USER = "ubuntu"

# The lookahead keeps a longer sibling path such as ``.../KORStockScan-main``
# from being rewritten as if it were the canonical checkout.
_CANONICAL_PROJECT_DIR_RE = re.compile(
    re.escape(CANONICAL_PROJECT_DIR) + r"(?=[/\"'\s:]|$)", re.MULTILINE
)
_USER_LINE_RE = re.compile(
    rf"^(User|Group)={re.escape(CANONICAL_SERVICE_USER)}[ \t]*$", re.MULTILINE
)
_UNIT_SUFFIXES = (".service", ".timer", ".conf")


class SystemdUnitError(ValueError):
    """Raised when a unit cannot be rendered or read for local use."""


def _validated_project_dir(project_dir: Path | str) -> str:
    text = str(project_dir).rstrip("/")
    if not text.startswith("/"):
        raise SystemdUnitError(f"project dir must be absolute: {project_dir!r}")
    if any(char.isspace() or char in "\"'\\%$" for char in text):
        # systemd would need per-directive escaping for these; refuse instead
        # of emitting a unit that parses differently from what was intended.
        raise SystemdUnitError(
            f"project dir contains characters unsafe for a unit file: {text!r}"
        )
    return text


def _validated_account(name: str, label: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*\$?", name or ""):
        raise SystemdUnitError(f"{label} is not a valid account name: {name!r}")
    return name


def render_unit_text(
    text: str,
    *,
    project_dir: Path | str,
    user: str | None = None,
    group: str | None = None,
) -> str:
    """Return ``text`` with the server path and account replaced.

    ``user`` replaces ``User=ubuntu``.  ``group`` replaces ``Group=ubuntu`` and
    defaults to ``user``.  A shared group such as ``www-data`` is left alone.
    Rendering with the canonical path and account returns the input unchanged.
    """

    target_dir = _validated_project_dir(project_dir)
    rendered = _CANONICAL_PROJECT_DIR_RE.sub(lambda _match: target_dir, text)
    if user is None or user == CANONICAL_SERVICE_USER:
        if group is None or group == CANONICAL_SERVICE_USER:
            return rendered
    target_user = _validated_account(user or CANONICAL_SERVICE_USER, "user")
    target_group = _validated_account(group or target_user, "group")

    def _replace_account(match: re.Match[str]) -> str:
        key = match.group(1)
        return f"{key}={target_user if key == 'User' else target_group}"

    return _USER_LINE_RE.sub(_replace_account, rendered)


def list_unit_names(unit_dir: Path | None = None) -> list[str]:
    source_dir = SYSTEMD_UNIT_DIR if unit_dir is None else Path(unit_dir)
    return sorted(
        path.name
        for path in source_dir.iterdir()
        if path.is_file() and path.suffix in _UNIT_SUFFIXES
    )


def render_units(
    unit_names: list[str] | None,
    *,
    output_dir: Path,
    project_dir: Path | str,
    user: str | None = None,
    group: str | None = None,
    unit_dir: Path | None = None,
) -> list[Path]:
    """Write rendered copies of ``unit_names`` (all units when empty)."""

    source_dir = SYSTEMD_UNIT_DIR if unit_dir is None else Path(unit_dir)
    names = list(unit_names) if unit_names else list_unit_names(source_dir)
    for name in names:
        if Path(name).name != name or not name.endswith(_UNIT_SUFFIXES):
            raise SystemdUnitError(f"not a unit file name: {name!r}")
        if not (source_dir / name).is_file():
            raise SystemdUnitError(f"unit not found: {source_dir / name}")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name in names:
        text = (source_dir / name).read_text(encoding="utf-8")
        target = output_dir / name
        target.write_text(
            render_unit_text(text, project_dir=project_dir, user=user, group=group),
            encoding="utf-8",
        )
        written.append(target)
    return written


@dataclass(frozen=True)
class UnitCommand:
    """The process a service unit starts, resolved for a local checkout."""

    unit: str
    description: str
    exec_start: tuple[str, ...]
    exec_condition: tuple[str, ...] | None = None
    environment: dict[str, str] = field(default_factory=dict)
    working_directory: str = ""


def _split_exec(value: str, *, unit: str, directive: str) -> tuple[str, ...]:
    # systemd executable prefixes (-, @, :, +, !) are not used by these units
    # and would change semantics if silently dropped.
    command = value.strip()
    if not command or command[0] in "-@:+!":
        raise SystemdUnitError(f"{unit}: unsupported {directive} value: {value!r}")
    if "%" in command:
        raise SystemdUnitError(
            f"{unit}: {directive} uses a systemd specifier and cannot run locally"
        )
    return tuple(shlex.split(command))


def load_unit_command(
    unit_name: str,
    *,
    project_dir: Path | str | None = None,
    unit_dir: Path | None = None,
) -> UnitCommand:
    """Read a ``.service`` unit and return its command for ``project_dir``."""

    source_dir = SYSTEMD_UNIT_DIR if unit_dir is None else Path(unit_dir)
    path = source_dir / unit_name
    if not unit_name.endswith(".service") or not path.is_file():
        raise SystemdUnitError(f"service unit not found: {path}")
    text = render_unit_text(
        path.read_text(encoding="utf-8"),
        project_dir=PROJECT_ROOT if project_dir is None else project_dir,
    )
    description = ""
    working_directory = ""
    exec_start: tuple[str, ...] | None = None
    exec_condition: tuple[str, ...] | None = None
    environment: dict[str, str] = {}
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        if section == "Unit" and key == "Description":
            description = value.strip()
        if section != "Service":
            continue
        if key == "ExecStart":
            if exec_start is not None:
                raise SystemdUnitError(f"{unit_name}: multiple ExecStart lines")
            exec_start = _split_exec(value, unit=unit_name, directive="ExecStart")
        elif key == "ExecCondition":
            if exec_condition is not None:
                raise SystemdUnitError(f"{unit_name}: multiple ExecCondition lines")
            exec_condition = _split_exec(
                value, unit=unit_name, directive="ExecCondition"
            )
        elif key == "WorkingDirectory":
            working_directory = value.strip()
        elif key == "Environment":
            for assignment in shlex.split(value):
                name, assign, env_value = assignment.partition("=")
                if not assign or not name:
                    raise SystemdUnitError(
                        f"{unit_name}: unsupported Environment value: {value!r}"
                    )
                environment[name] = env_value
    if exec_start is None:
        raise SystemdUnitError(f"{unit_name}: ExecStart is missing")
    return UnitCommand(
        unit=unit_name,
        description=description,
        exec_start=exec_start,
        exec_condition=exec_condition,
        environment=environment,
        working_directory=working_directory,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    render = subparsers.add_parser(
        "render", help="write units rewritten for this checkout"
    )
    render.add_argument("--output-dir", type=Path, required=True)
    render.add_argument("--project-dir", type=Path, default=PROJECT_ROOT)
    render.add_argument("--user", default=None)
    render.add_argument("--group", default=None)
    render.add_argument("units", nargs="*", help="unit file names (default: all)")
    args = parser.parse_args(argv)
    try:
        written = render_units(
            args.units,
            output_dir=args.output_dir,
            project_dir=args.project_dir,
            user=args.user,
            group=args.group,
        )
    except (SystemdUnitError, OSError) as exc:
        print(f"systemd unit render failed: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "project_dir": str(args.project_dir),
                "user": args.user or CANONICAL_SERVICE_USER,
                "output_dir": str(args.output_dir),
                "rendered_unit_count": len(written),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
