from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.engine.infrastructure import systemd_units as su

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY_DIR = _REPO_ROOT / "deploy"
_CANONICAL_REF = re.compile(re.escape(su.CANONICAL_PROJECT_DIR) + r"(?=[/\"'\s:]|$)")
_LOCAL_DIR = "/home/kim/work/KORStockScan-main"


def _unit_texts() -> dict[str, str]:
    return {
        name: (su.SYSTEMD_UNIT_DIR / name).read_text(encoding="utf-8")
        for name in su.list_unit_names()
    }


def test_rendering_for_the_server_layout_is_byte_identical():
    texts = _unit_texts()
    assert len(texts) > 100
    for name, text in texts.items():
        assert (
            su.render_unit_text(text, project_dir=su.CANONICAL_PROJECT_DIR) == text
        ), name
        assert (
            su.render_unit_text(
                text,
                project_dir=su.CANONICAL_PROJECT_DIR,
                user=su.CANONICAL_SERVICE_USER,
            )
            == text
        ), name


def test_rendering_rewrites_every_server_path_and_nothing_else():
    for name, text in _unit_texts().items():
        rendered = su.render_unit_text(text, project_dir=_LOCAL_DIR)
        assert not _CANONICAL_REF.search(rendered), name
        assert rendered.count(_LOCAL_DIR) == len(_CANONICAL_REF.findall(text)), name
        # Path-only rendering must not change accounts, policy env, or timers.
        assert rendered.replace(_LOCAL_DIR, su.CANONICAL_PROJECT_DIR) == text, name


def test_a_longer_sibling_path_is_not_mistaken_for_the_server_checkout():
    text = (
        "ExecStart=/home/ubuntu/KORStockScan-main/run.sh\n"
        "WorkingDirectory=/home/ubuntu/KORStockScan\n"
        'Environment="PYTHONPATH=/home/ubuntu/KORStockScan"\n'
    )
    assert su.render_unit_text(text, project_dir="/srv/kss") == (
        "ExecStart=/home/ubuntu/KORStockScan-main/run.sh\n"
        "WorkingDirectory=/srv/kss\n"
        'Environment="PYTHONPATH=/srv/kss"\n'
    )


def test_account_rewrite_leaves_shared_groups_alone():
    text = "User=ubuntu\nGroup=ubuntu\nGroup=www-data\nDescription=User=ubuntu x\n"
    assert su.render_unit_text(text, project_dir=_LOCAL_DIR, user="kim") == (
        "User=kim\nGroup=kim\nGroup=www-data\nDescription=User=ubuntu x\n"
    )
    assert su.render_unit_text(
        text, project_dir=_LOCAL_DIR, user="kim", group="staff"
    ).startswith("User=kim\nGroup=staff\nGroup=www-data\n")


@pytest.mark.parametrize(
    "project_dir",
    ["relative/path", "/home/kim/my project", "/home/kim/50%off", '/home/kim/a"b'],
)
def test_project_dirs_that_would_change_unit_parsing_are_rejected(project_dir):
    with pytest.raises(su.SystemdUnitError):
        su.render_unit_text("ExecStart=/bin/true\n", project_dir=project_dir)


def test_invalid_account_names_are_rejected():
    with pytest.raises(su.SystemdUnitError):
        su.render_unit_text("User=ubuntu\n", project_dir=_LOCAL_DIR, user="kim; id")


def test_render_units_only_writes_known_unit_files(tmp_path):
    written = su.render_units(
        ["korstockscan-web.service"], output_dir=tmp_path, project_dir=_LOCAL_DIR
    )
    assert [path.name for path in written] == ["korstockscan-web.service"]
    assert _LOCAL_DIR in written[0].read_text(encoding="utf-8")
    for bad_name in ("../korstockscan-web.service", "missing.service", "notes.txt"):
        with pytest.raises(su.SystemdUnitError):
            su.render_units([bad_name], output_dir=tmp_path, project_dir=_LOCAL_DIR)


def test_unit_command_is_resolved_for_the_local_checkout():
    collector = su.load_unit_command(
        "korstockscan-samsung-widget-collector.service", project_dir=_LOCAL_DIR
    )
    assert collector.exec_start == (
        f"{_LOCAL_DIR}/.venv/bin/python",
        "-m",
        "src.engine.monitoring.samsung_widget_advisory",
        "--interval-sec",
        "10",
    )
    assert collector.exec_condition is None
    assert collector.environment == {"PYTHONPATH": _LOCAL_DIR}
    assert collector.working_directory == _LOCAL_DIR

    gated = su.load_unit_command(
        "korstockscan-widget-symbol-runtime-collector.service", project_dir=_LOCAL_DIR
    )
    assert gated.exec_condition == (
        f"{_LOCAL_DIR}/.venv/bin/python",
        "-m",
        "src.engine.monitoring.widget_symbol_runtime_policy",
        "--check-active",
    )


def test_template_units_cannot_be_run_outside_systemd():
    with pytest.raises(su.SystemdUnitError):
        su.load_unit_command("korstockscan-low-price-two-leg@.service")
    with pytest.raises(su.SystemdUnitError):
        su.load_unit_command("korstockscan-samsung-morning-one-share.timer")


def test_deploy_scripts_no_longer_pin_the_server_checkout_path():
    scripts = [
        *sorted(_DEPLOY_DIR.glob("*.sh")),
        _REPO_ROOT / "src" / "run_bot.sh",
        _REPO_ROOT / "restart.sh",
        *sorted((_REPO_ROOT / "tools" / "local").glob("*.sh")),
    ]
    assert len(scripts) > 60
    offenders = [
        str(path.relative_to(_REPO_ROOT))
        for path in scripts
        if "/home/ubuntu" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_live_wrappers_resolve_the_checkout_from_their_own_location():
    # Live/preflight wrappers must not accept a project-dir override: the code
    # that runs is always the checkout the invoked wrapper lives in.
    derived = 'PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"'
    for name in (
        "run_low_price_two_leg_live.sh",
        "run_low_price_two_leg_preflight.sh",
        "run_samsung_morning_one_share_preflight.sh",
        "run_samsung_midday_one_share_preflight.sh",
        "run_samsung_afternoon_one_share_preflight.sh",
    ):
        text = (_DEPLOY_DIR / name).read_text(encoding="utf-8")
        assert derived in text, name
        assert "KORSTOCKSCAN_PROJECT_DIR" not in text, name


def test_installers_render_units_before_verifying_and_installing_them():
    for name in (
        "install_samsung_morning_one_share_systemd.sh",
        "install_samsung_midday_one_share_systemd.sh",
        "install_samsung_afternoon_one_share_systemd.sh",
        "install_low_price_two_leg_systemd.sh",
    ):
        text = (_DEPLOY_DIR / name).read_text(encoding="utf-8")
        render_at = text.index("korstockscan_prepare_systemd_dir")
        assert text.index("EUID") < render_at, name
        assert render_at < text.index("/bin/systemd-analyze verify"), name
        assert render_at < text.index("/usr/bin/install -m 0644"), name


def _fake_checkout(tmp_path: Path) -> Path:
    """A checkout path whose ``.venv`` python runs this repository's code."""

    project_dir = tmp_path / "checkout"
    venv_bin = project_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    wrapper = venv_bin / "python"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f'PYTHONPATH="{_REPO_ROOT}" exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return project_dir


def _prepare_systemd_dir(project_dir: str, env: dict[str, str] | None = None):
    return subprocess.run(
        [
            "bash",
            "-c",
            '. "$1"; korstockscan_prepare_systemd_dir "$2" "$3" '
            "korstockscan-web.service korstockscan-samsung-morning-one-share.service",
            "_",
            str(_DEPLOY_DIR / "lib" / "systemd_render.sh"),
            project_dir,
            str(su.SYSTEMD_UNIT_DIR),
        ],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", **(env or {})},
    )


def test_installer_helper_is_a_no_op_on_the_server_layout():
    result = _prepare_systemd_dir(su.CANONICAL_PROJECT_DIR)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(su.SYSTEMD_UNIT_DIR)


def test_installer_helper_renders_for_another_checkout(tmp_path):
    project_dir = _fake_checkout(tmp_path)
    result = _prepare_systemd_dir(str(project_dir), {"TMPDIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    rendered_dir = Path(result.stdout.strip())
    try:
        assert rendered_dir != su.SYSTEMD_UNIT_DIR
        assert sorted(path.name for path in rendered_dir.iterdir()) == [
            "korstockscan-samsung-morning-one-share.service",
            "korstockscan-web.service",
        ]
        live_unit = (
            rendered_dir / "korstockscan-samsung-morning-one-share.service"
        ).read_text(encoding="utf-8")
        assert f"WorkingDirectory={project_dir}\n" in live_unit
        assert not _CANONICAL_REF.search(live_unit)
        # The account is a credential contract and is never inferred.
        assert "User=ubuntu\n" in live_unit
        assert "Group=ubuntu\n" in live_unit
    finally:
        for path in rendered_dir.iterdir():
            path.unlink()
        rendered_dir.rmdir()


def test_installer_helper_ignores_the_sudo_caller_for_the_service_account(tmp_path):
    project_dir = _fake_checkout(tmp_path)
    result = _prepare_systemd_dir(
        str(project_dir), {"SUDO_USER": "someoneelse", "TMPDIR": str(tmp_path)}
    )
    assert result.returncode == 0, result.stderr
    rendered_dir = Path(result.stdout.strip())
    try:
        live_unit = (
            rendered_dir / "korstockscan-samsung-morning-one-share.service"
        ).read_text(encoding="utf-8")
        assert "User=ubuntu\n" in live_unit
        assert "someoneelse" not in live_unit
    finally:
        for path in rendered_dir.iterdir():
            path.unlink()
        rendered_dir.rmdir()


def test_installer_helper_fails_closed_when_rendering_fails(tmp_path):
    result = _prepare_systemd_dir(
        str(tmp_path / "no-venv-here"), {"TMPDIR": str(tmp_path)}
    )
    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert list(tmp_path.iterdir()) == []
