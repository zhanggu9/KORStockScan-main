"""URL policy of the Windows widget client for a local (loopback) server.

The client imports Tkinter at module import time, which a headless Linux
checkout does not have.  The URL policy is plain logic, so the module is loaded
with a stand-in ``tkinter`` rather than skipping the whole contract.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

_WINDOWS_DIR = Path(__file__).resolve().parents[2] / "tools" / "windows"


@pytest.fixture(scope="module")
def widget():
    stand_ins = {}
    for name in ("tkinter", "tkinter.messagebox"):
        if name not in sys.modules:
            stand_ins[name] = types.ModuleType(name)
    if "tkinter" in stand_ins:
        stand_ins["tkinter"].Tk = object
        stand_ins["tkinter"].messagebox = stand_ins.get(
            "tkinter.messagebox", types.ModuleType("tkinter.messagebox")
        )
    sys.modules.update(stand_ins)
    try:
        spec = importlib.util.spec_from_file_location(
            "samsung_price_widget_local_endpoint_under_test",
            _WINDOWS_DIR / "samsung_price_widget.py",
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop("samsung_price_widget_local_endpoint_under_test", None)
        for name in stand_ins:
            sys.modules.pop(name, None)


_LOCAL = "http://localhost:5000/api/widget/samsung-price"


@pytest.mark.parametrize(
    "url",
    [
        "https://korstockscan.example/api/widget/samsung-price",
        _LOCAL,
        "http://127.0.0.1:5000/api/widget/samsung-price",
        "http://[::1]:5000/api/widget/samsung-price",
        "HTTP://LOCALHOST:5000/api/widget/samsung-price",
    ],
)
def test_https_or_loopback_http_endpoints_are_accepted(widget, url):
    assert widget.endpoint_transport_allowed(url) is True
    assert widget.validate_settings(widget.WidgetSettings(url, "key")) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://korstockscan.example/api/widget/samsung-price",
        "http://192.168.0.10:5000/api/widget/samsung-price",
        "http://localhost.evil.example/api/widget/samsung-price",
        "http://127.0.0.1@evil.example/api/widget/samsung-price",
        "http://evil.example/?host=localhost",
        "ftp://localhost/api/widget/samsung-price",
        "localhost:5000/api/widget/samsung-price",
        "https://",
        "",
    ],
)
def test_keys_are_never_sent_over_plain_http_to_another_host(widget, url):
    assert widget.endpoint_transport_allowed(url) is False
    problem = widget.validate_settings(widget.WidgetSettings(url, "key"))
    assert problem == ("HTTPS URL 필요" if url else "설정 필요")
    with pytest.raises(ValueError):
        widget.order_endpoint_url(url)


def test_order_endpoint_is_derived_for_local_and_remote_servers(widget):
    assert (
        widget.order_endpoint_url(_LOCAL)
        == "http://localhost:5000/api/widget/samsung-order"
    )
    assert (
        widget.order_endpoint_url(
            "https://korstockscan.example/api/widget/samsung-price"
        )
        == "https://korstockscan.example/api/widget/samsung-order"
    )
    with pytest.raises(ValueError):
        widget.order_endpoint_url("http://localhost:5000/api/widget/other")


def test_missing_access_key_is_still_a_settings_problem(widget):
    assert widget.validate_settings(widget.WidgetSettings(_LOCAL, "")) == "설정 필요"


def test_powershell_installer_matches_the_client_url_policy():
    installer = (_WINDOWS_DIR / "Install-SamsungPriceWidget.ps1").read_text(
        encoding="utf-8"
    )
    match = re.search(r"\[ValidatePattern\('([^']+)'\)\]", installer)
    assert match
    # PowerShell patterns are case-insensitive by default.
    pattern = re.compile(match.group(1), re.IGNORECASE)
    assert pattern.search("https://korstockscan.example/api/widget/samsung-price")
    assert pattern.search(_LOCAL)
    assert pattern.search("http://127.0.0.1:5000/api/widget/samsung-price")
    assert not pattern.search("http://korstockscan.example/api/widget/samsung-price")
    assert not pattern.search("http://localhost.evil.example/api/widget/samsung-price")
    assert not pattern.search("http://127.0.0.1@evil.example/api/widget/samsung-price")
    # A local read-only install has no order key.
    assert "[Parameter(Mandatory = $false)]\n    [string]$OrderAccessKey = ''" in (
        installer
    )
