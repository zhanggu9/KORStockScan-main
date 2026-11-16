"""Run the widget stack on a workstation without nginx, gunicorn, or systemd.

On the server the widget pieces are separate systemd services behind
nginx/gunicorn, with access keys under ``/etc/korstockscan``.  This supervisor
starts the same commands from ``deploy/systemd`` as plain child processes, so
the unit files stay the single definition of what each component runs.

Default components are read-only: the Flask app that serves the widget API and
the advisory/collector processes.  Anything that can reach the broker is opt-in:

* manual widget orders need an order key (``--enable-manual-orders`` or an
  order key the operator configured);
* the widget signal auto trader needs ``--enable-auto-trader`` together with an
  exact confirmation phrase.

The supervisor itself places no orders and changes no trading policy.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping

from src.engine.infrastructure.systemd_units import (
    SystemdUnitError,
    load_unit_command,
)
from src.utils.runtime_profile import (
    PROFILE_LOCAL,
    RUNTIME_PROFILE_ENV,
    bootstrap_runtime_environment,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODULE_NAME = "src.engine.infrastructure.local_widget_stack"
STATE_DIR = PROJECT_ROOT / "data" / "runtime" / "local_widget_stack"
LOG_DIR = PROJECT_ROOT / "logs" / "local_widget_stack"
STATE_PATH = STATE_DIR / "state.json"
LOCK_PATH = STATE_DIR / "supervisor.lock"
ACCESS_KEY_PATH = STATE_DIR / "widget_access.key"
ORDER_KEY_PATH = STATE_DIR / "widget_order.key"

ACCESS_KEY_ENV = "KORSTOCKSCAN_SAMSUNG_WIDGET_ACCESS_KEY"
ACCESS_KEY_FILE_ENV = "KORSTOCKSCAN_SAMSUNG_WIDGET_ACCESS_KEY_FILE"
ORDER_KEY_ENV = "KORSTOCKSCAN_SAMSUNG_WIDGET_ORDER_KEY"
ORDER_KEY_FILE_ENV = "KORSTOCKSCAN_SAMSUNG_WIDGET_ORDER_KEY_FILE"
ACCESS_KEY_HEADER = "X-KORStockScan-Widget-Key"
WEB_HOST_ENV = "KORSTOCKSCAN_WEB_HOST"
WEB_PORT_ENV = "KORSTOCKSCAN_WEB_PORT"

AUTO_TRADER_CONFIRMATION = "WIDGET_AUTO_TRADER_LIVE_ORDERS"
WEB_UNIT = "korstockscan-web.service"
AUTO_TRADER_UNIT = "korstockscan-widget-signal-auto-trader.service"
READ_ONLY_COLLECTOR_UNITS: tuple[tuple[str, str], ...] = (
    ("samsung-collector", "korstockscan-samsung-widget-collector.service"),
    ("doosan-collector", "korstockscan-doosan-widget-collector.service"),
    ("hanwha-ocean-collector", "korstockscan-hanwha-ocean-widget-collector.service"),
    (
        "symbol-runtime-collector",
        "korstockscan-widget-symbol-runtime-collector.service",
    ),
    (
        "research-watch-collector",
        "korstockscan-widget-research-watch-collector.service",
    ),
)
TOKEN_KEEPER_NAME = "token-keeper"
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 5000
RESTART_DELAY_SEC = 3.0
MAX_RESTART_DELAY_SEC = 60.0
STABLE_UPTIME_SEC = 30.0
CONDITION_RECHECK_SEC = 300.0
STOP_TIMEOUT_SEC = 15.0


@dataclass(frozen=True)
class Component:
    name: str
    command: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    condition: tuple[str, ...] | None = None
    order_authority: bool = False


@dataclass(frozen=True)
class StackOptions:
    web_host: str = DEFAULT_WEB_HOST
    web_port: int = DEFAULT_WEB_PORT
    token_keeper: bool = True
    manual_orders: bool = False
    auto_trader: bool = False


def _resolve_python(command: tuple[str, ...], project_dir: Path) -> tuple[str, ...]:
    """Use this interpreter when the unit's ``.venv`` python is absent."""

    unit_python = str(project_dir / ".venv" / "bin" / "python")
    if command and command[0] == unit_python and not Path(unit_python).exists():
        return (sys.executable, *command[1:])
    return command


def _die_with_parent() -> None:
    """Ask the kernel to SIGTERM this child if the supervisor dies.

    Without it a killed supervisor would leave collectors (and, when enabled,
    the order-capable auto trader) running unsupervised and a later ``start``
    would launch duplicates.
    """

    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except Exception:
        pass


def ensure_key_file(path: Path) -> Path:
    """Create a random key file readable only by the owner, if missing."""

    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(32) + "\n")
    os.chmod(path, 0o600)
    return path


def _configured(environ: Mapping[str, str], *names: str) -> bool:
    return any(str(environ.get(name) or "").strip() for name in names)


def manual_orders_enabled(options: StackOptions, environ: Mapping[str, str]) -> bool:
    return options.manual_orders or _configured(
        environ, ORDER_KEY_ENV, ORDER_KEY_FILE_ENV
    )


def build_stack_env(
    options: StackOptions,
    environ: Mapping[str, str],
    *,
    state_dir: Path = STATE_DIR,
    create_keys: bool = True,
) -> dict[str, str]:
    """Return the env additions shared by every component.

    A key the operator already configured always wins.  The order key is never
    generated unless manual orders were explicitly requested.
    """

    env = {
        RUNTIME_PROFILE_ENV: PROFILE_LOCAL,
        "PYTHONUNBUFFERED": "1",
        WEB_HOST_ENV: options.web_host,
        WEB_PORT_ENV: str(options.web_port),
    }
    if not _configured(environ, ACCESS_KEY_ENV, ACCESS_KEY_FILE_ENV):
        key_path = state_dir / ACCESS_KEY_PATH.name
        if create_keys:
            ensure_key_file(key_path)
        env[ACCESS_KEY_FILE_ENV] = str(key_path)
    if options.manual_orders and not _configured(
        environ, ORDER_KEY_ENV, ORDER_KEY_FILE_ENV
    ):
        key_path = state_dir / ORDER_KEY_PATH.name
        if create_keys:
            ensure_key_file(key_path)
        env[ORDER_KEY_FILE_ENV] = str(key_path)
    return env


def build_components(
    options: StackOptions,
    *,
    project_dir: Path = PROJECT_ROOT,
    unit_dir: Path | None = None,
) -> list[Component]:
    """Translate the unit files into the local component list."""

    def from_unit(name: str, unit: str, *, order_authority: bool = False) -> Component:
        spec = load_unit_command(unit, project_dir=project_dir, unit_dir=unit_dir)
        return Component(
            name=name,
            command=_resolve_python(spec.exec_start, project_dir),
            env=dict(spec.environment),
            condition=(
                _resolve_python(spec.exec_condition, project_dir)
                if spec.exec_condition
                else None
            ),
            order_authority=order_authority,
        )

    components = [from_unit("web", WEB_UNIT)]
    if options.token_keeper:
        components.append(
            Component(
                name=TOKEN_KEEPER_NAME,
                command=(sys.executable, "-m", MODULE_NAME, "token-keeper"),
                env={"PYTHONPATH": str(project_dir)},
            )
        )
    components.extend(from_unit(name, unit) for name, unit in READ_ONLY_COLLECTOR_UNITS)
    if options.auto_trader:
        components.append(
            from_unit("auto-trader", AUTO_TRADER_UNIT, order_authority=True)
        )
    return components


def widget_endpoint_url(options: StackOptions) -> str:
    host = (
        "localhost"
        if options.web_host in {"127.0.0.1", "0.0.0.0"}
        else options.web_host
    )
    return f"http://{host}:{options.web_port}/api/widget/samsung-price"


def _pid_alive(pid: object) -> bool:
    try:
        os.kill(int(pid), 0)  # type: ignore[arg-type]
    except (OSError, TypeError, ValueError):
        return False
    return True


def _pid_is_supervisor(pid: object) -> bool:
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()  # type: ignore[arg-type]
    except (OSError, TypeError, ValueError):
        return False
    return b"local_widget_stack" in cmdline


def read_state(path: Path = STATE_PATH) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_state(payload: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp_path, path)


class Supervisor:
    """Keep the components running until asked to stop."""

    def __init__(
        self,
        components: list[Component],
        *,
        options: StackOptions,
        stack_env: dict[str, str],
        base_env: Mapping[str, str],
        project_dir: Path = PROJECT_ROOT,
        log_dir: Path = LOG_DIR,
        state_path: Path = STATE_PATH,
    ) -> None:
        self.components = components
        self.options = options
        self.stack_env = stack_env
        self.base_env = dict(base_env)
        self.project_dir = project_dir
        self.log_dir = log_dir
        self.state_path = state_path
        self.processes: dict[str, subprocess.Popen] = {}
        self.status: dict[str, dict] = {
            component.name: {"status": "pending", "restarts": 0, "pid": None}
            for component in components
        }
        self.next_start: dict[str, float] = {c.name: 0.0 for c in components}
        self.started_monotonic: dict[str, float] = {}
        self.quick_failures: dict[str, int] = {c.name: 0 for c in components}
        self.stopping = False
        self.started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self._last_state_fingerprint = ""

    def _component_env(self, component: Component) -> dict[str, str]:
        # Unit Environment first, then the stack env: the supervisor owns the
        # bind address and key paths on a workstation.
        return {**self.base_env, **component.env, **self.stack_env}

    def _condition_met(self, component: Component) -> bool:
        if component.condition is None:
            return True
        try:
            completed = subprocess.run(
                list(component.condition),
                cwd=self.project_dir,
                env=self._component_env(component),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return completed.returncode == 0

    def _start(self, component: Component) -> None:
        entry = self.status[component.name]
        if not self._condition_met(component):
            entry.update({"status": "condition_not_met", "pid": None})
            self.next_start[component.name] = time.monotonic() + CONDITION_RECHECK_SEC
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with (self.log_dir / f"{component.name}.log").open("ab") as log_handle:
            process = subprocess.Popen(
                list(component.command),
                cwd=self.project_dir,
                env=self._component_env(component),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                preexec_fn=_die_with_parent,
            )
        self.processes[component.name] = process
        self.started_monotonic[component.name] = time.monotonic()
        entry.update({"status": "running", "pid": process.pid})

    def _reap(self, component: Component) -> None:
        process = self.processes.get(component.name)
        if process is None:
            return
        return_code = process.poll()
        if return_code is None:
            return
        del self.processes[component.name]
        now = time.monotonic()
        uptime = now - self.started_monotonic.get(component.name, now)
        # A component that dies right after starting (port in use, bad config)
        # backs off instead of respawning every few seconds forever.
        if uptime < STABLE_UPTIME_SEC:
            self.quick_failures[component.name] += 1
        else:
            self.quick_failures[component.name] = 0
        delay = min(
            RESTART_DELAY_SEC * (2 ** self.quick_failures[component.name]),
            MAX_RESTART_DELAY_SEC,
        )
        entry = self.status[component.name]
        entry.update(
            {
                "status": "restarting",
                "pid": None,
                "last_exit_code": return_code,
                "restarts": int(entry.get("restarts") or 0) + 1,
            }
        )
        self.next_start[component.name] = now + delay

    def write_state(self) -> None:
        payload = {
            "schema_version": 1,
            "supervisor_pid": os.getpid(),
            "started_at": self.started_at,
            "runtime_profile": PROFILE_LOCAL,
            "web_host": self.options.web_host,
            "web_port": self.options.web_port,
            "widget_endpoint_url": widget_endpoint_url(self.options),
            "manual_orders_enabled": manual_orders_enabled(self.options, self.base_env),
            "auto_trader_enabled": self.options.auto_trader,
            "components": {
                component.name: {
                    **self.status[component.name],
                    "order_authority": component.order_authority,
                    "log": str(self.log_dir / f"{component.name}.log"),
                }
                for component in self.components
            },
        }
        # The loop ticks every second; only touch the file when something moved.
        fingerprint = json.dumps(payload, sort_keys=True)
        if fingerprint == self._last_state_fingerprint:
            return
        self._last_state_fingerprint = fingerprint
        payload["updated_at"] = (
            datetime.now().astimezone().isoformat(timespec="seconds")
        )
        _write_state(payload, self.state_path)

    def tick(self) -> None:
        for component in self.components:
            self._reap(component)
            if (
                not self.stopping
                and component.name not in self.processes
                and time.monotonic() >= self.next_start[component.name]
            ):
                self._start(component)
        self.write_state()

    def stop_all(self) -> None:
        self.stopping = True
        for process in self.processes.values():
            if process.poll() is None:
                process.terminate()
        deadline = time.monotonic() + STOP_TIMEOUT_SEC
        for name, process in list(self.processes.items()):
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            self.status[name].update(
                {"status": "stopped", "pid": None, "last_exit_code": process.returncode}
            )
        self.processes.clear()
        for entry in self.status.values():
            if entry.get("status") != "stopped":
                entry.update({"status": "stopped", "pid": None})
        self.write_state()

    def run_forever(self, poll_sec: float = 1.0) -> int:
        def _request_stop(_signum, _frame) -> None:
            self.stopping = True

        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
        try:
            while not self.stopping:
                self.tick()
                time.sleep(poll_sec)
        finally:
            self.stop_all()
        return 0


def run_token_keeper(interval_sec: float = 300.0, *, once: bool = False) -> int:
    """Keep the shared Kiwoom token cache valid while no bot is running.

    Widget collectors and routes are ``shared_cache_only``: they never issue a
    token and normally rely on the long-running bot on the server.  This uses
    the existing token owner (``kiwoom_utils.get_kiwoom_token``), which reuses
    a valid cache under the shared file lock and issues only when it is missing
    or expired.  It does not change how any consumer obtains a token.
    """

    from src.utils import kiwoom_utils

    failure_delay = 60.0
    while True:
        token = None
        try:
            token = kiwoom_utils.get_kiwoom_token()
        except Exception as exc:  # the owner logs details; never crash-loop
            print(
                f"[token-keeper] token refresh raised {type(exc).__name__}", flush=True
            )
        if token:
            failure_delay = 60.0
            delay = interval_sec
            print("[token-keeper] shared Kiwoom token cache is valid", flush=True)
        else:
            delay = failure_delay
            failure_delay = min(failure_delay * 2, 900.0)
            print(
                "[token-keeper] shared Kiwoom token unavailable; "
                f"check Kiwoom keys in the config file (retry in {int(delay)}s)",
                flush=True,
            )
        if once:
            return 0 if token else 1
        time.sleep(delay)


def _options_from_args(args: argparse.Namespace) -> StackOptions:
    auto_trader = bool(getattr(args, "enable_auto_trader", False))
    if auto_trader and getattr(args, "confirm", "") != AUTO_TRADER_CONFIRMATION:
        raise SystemExit(
            "--enable-auto-trader submits real orders and requires "
            f"--confirm {AUTO_TRADER_CONFIRMATION}"
        )
    return StackOptions(
        web_host=args.host,
        web_port=args.port,
        token_keeper=not args.no_token_keeper,
        manual_orders=bool(args.enable_manual_orders),
        auto_trader=auto_trader,
    )


def _acquire_lock(path: Path = LOCK_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def command_run(args: argparse.Namespace) -> int:
    options = _options_from_args(args)
    lock_handle = _acquire_lock()
    if lock_handle is None:
        print("local widget stack is already running (see: status)", file=sys.stderr)
        return 3
    try:
        components = build_components(options)
    except SystemdUnitError as exc:
        print(f"cannot build local widget stack: {exc}", file=sys.stderr)
        return 2
    supervisor = Supervisor(
        components,
        options=options,
        stack_env=build_stack_env(options, os.environ),
        base_env=os.environ,
    )
    print(describe_stack(options, components, os.environ), flush=True)
    return supervisor.run_forever()


def command_start(args: argparse.Namespace) -> int:
    _options_from_args(args)  # validate the confirmation before detaching
    state = read_state()
    if _pid_is_supervisor(state.get("supervisor_pid")):
        print("local widget stack is already running")
        return command_status(args)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    forwarded = [
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]
    if args.no_token_keeper:
        forwarded.append("--no-token-keeper")
    if args.enable_manual_orders:
        forwarded.append("--enable-manual-orders")
    if args.enable_auto_trader:
        forwarded.extend(["--enable-auto-trader", "--confirm", args.confirm])
    with (LOG_DIR / "supervisor.log").open("ab") as log_handle:
        process = subprocess.Popen(
            [sys.executable, "-m", MODULE_NAME, "run", *forwarded],
            cwd=PROJECT_ROOT,
            env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT)},
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            print(
                f"supervisor exited early (code {process.returncode}); "
                f"see {LOG_DIR / 'supervisor.log'}",
                file=sys.stderr,
            )
            return 1
        if read_state().get("supervisor_pid") == process.pid:
            break
        time.sleep(0.2)
    return command_status(args)


def command_stop(_args: argparse.Namespace) -> int:
    pid = read_state().get("supervisor_pid")
    if not _pid_is_supervisor(pid):
        print("local widget stack is not running")
        return 0
    os.kill(int(pid), signal.SIGTERM)
    deadline = time.monotonic() + STOP_TIMEOUT_SEC + 10
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            print("local widget stack stopped")
            return 0
        time.sleep(0.2)
    print(f"supervisor pid {pid} did not stop in time", file=sys.stderr)
    return 1


def _load_access_key(environ: Mapping[str, str], stack_env: Mapping[str, str]) -> str:
    direct = str(environ.get(ACCESS_KEY_ENV) or "").strip()
    if direct:
        return direct
    key_file = str(
        environ.get(ACCESS_KEY_FILE_ENV) or stack_env.get(ACCESS_KEY_FILE_ENV) or ""
    ).strip()
    try:
        return Path(key_file).read_text(encoding="utf-8").strip() if key_file else ""
    except OSError:
        return ""


def probe_widget_endpoint(url: str, access_key: str, timeout_sec: float = 5.0) -> str:
    """Return a one-line health string for the loopback widget endpoint."""

    request = urllib.request.Request(url, headers={ACCESS_KEY_HEADER: access_key})
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
            return f"HTTP {response.status} status={body.get('status')}"
    except urllib.error.HTTPError as exc:
        try:
            reason = json.loads(exc.read().decode("utf-8") or "{}").get("reason")
        except ValueError:
            reason = None
        return f"HTTP {exc.code} reason={reason or 'unknown'}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"unreachable ({type(exc).__name__})"


def describe_stack(
    options: StackOptions,
    components: list[Component],
    environ: Mapping[str, str],
) -> str:
    lines = [
        "KORStockScan local widget stack",
        f"  widget endpoint : {widget_endpoint_url(options)}",
        f"  bind            : {options.web_host}:{options.web_port}",
        "  manual orders   : "
        + (
            "ENABLED (order key configured)"
            if manual_orders_enabled(options, environ)
            else "disabled (no order key)"
        ),
        "  auto trader     : "
        + ("ENABLED - submits real orders" if options.auto_trader else "disabled"),
        "  components      :",
    ]
    for component in components:
        tag = "  [ORDER AUTHORITY]" if component.order_authority else ""
        lines.append(f"    - {component.name}{tag}")
    return "\n".join(lines)


def command_status(_args: argparse.Namespace) -> int:
    state = read_state()
    running = _pid_is_supervisor(state.get("supervisor_pid"))
    print(
        f"supervisor: {'running pid=' + str(state.get('supervisor_pid')) if running else 'not running'}"
    )
    if not state:
        return 0 if running else 1
    print(f"widget endpoint: {state.get('widget_endpoint_url')}")
    print(
        "manual orders: "
        + ("ENABLED" if state.get("manual_orders_enabled") else "disabled")
        + " | auto trader: "
        + ("ENABLED (real orders)" if state.get("auto_trader_enabled") else "disabled")
    )
    for name, entry in (state.get("components") or {}).items():
        alive = running and _pid_alive(entry.get("pid"))
        status = (
            entry.get("status")
            if (alive or entry.get("status") != "running")
            else "dead"
        )
        print(
            f"  {name:26} {str(status):18} pid={entry.get('pid') or '-':<8} "
            f"restarts={entry.get('restarts', 0)}"
        )
    if running:
        options = StackOptions(
            web_host=str(state.get("web_host") or DEFAULT_WEB_HOST),
            web_port=int(state.get("web_port") or DEFAULT_WEB_PORT),
        )
        stack_env = build_stack_env(options, os.environ, create_keys=False)
        access_key = _load_access_key(os.environ, stack_env)
        probe_url = f"http://127.0.0.1:{options.web_port}/api/widget/samsung-price"
        print(f"endpoint probe: {probe_widget_endpoint(probe_url, access_key)}")
        key_file = os.environ.get(ACCESS_KEY_FILE_ENV) or stack_env.get(
            ACCESS_KEY_FILE_ENV
        )
        if key_file:
            print(f"widget access key file: {key_file}")
    print(f"logs: {LOG_DIR}")
    return 0 if running else 1


def _add_stack_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", default=DEFAULT_WEB_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_WEB_PORT)
    parser.add_argument(
        "--no-token-keeper",
        action="store_true",
        help="do not keep the shared Kiwoom token cache valid (bot is running)",
    )
    parser.add_argument(
        "--enable-manual-orders",
        action="store_true",
        help="create an order key so the widget buy/sell buttons submit real orders",
    )
    parser.add_argument(
        "--enable-auto-trader",
        action="store_true",
        help="also run the widget signal auto trader (REAL ORDERS)",
    )
    parser.add_argument("--confirm", default="")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("run", "run the stack in the foreground"),
        ("start", "start the stack in the background"),
    ):
        _add_stack_arguments(subparsers.add_parser(name, help=help_text))
    subparsers.add_parser("stop", help="stop the background stack")
    subparsers.add_parser("status", help="show component and endpoint status")
    keeper = subparsers.add_parser("token-keeper", help=argparse.SUPPRESS)
    keeper.add_argument("--interval-sec", type=float, default=300.0)
    keeper.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)

    # The stack is a workstation tool: it always runs on the local profile and
    # picks up the operator's .env (widget keys, provider keys).
    os.environ[RUNTIME_PROFILE_ENV] = PROFILE_LOCAL
    bootstrap_runtime_environment()

    if args.command == "token-keeper":
        return run_token_keeper(args.interval_sec, once=args.once)
    handler = {
        "run": command_run,
        "start": command_start,
        "stop": command_stop,
        "status": command_status,
    }[args.command]
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
