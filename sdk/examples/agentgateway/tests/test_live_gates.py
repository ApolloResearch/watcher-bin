"""The live test that changes managed settings runs only with its own explicit opt-in."""

import importlib.util
import sys
from pathlib import Path

import pytest

NATIVE = Path(__file__).parent / "native"


def _skip_mark(monkeypatch: pytest.MonkeyPatch, **environment: str) -> pytest.Mark:
    """Import ``test_live_withheld`` afresh under ``environment`` and return its module-level skip mark."""
    for name in (
        "AGENTGATEWAY_BIN",
        "WATCHER_LIVE_BASE_URL",
        "WATCHER_LIVE_API_KEY",
        "WATCHER_LIVE_ALLOW_SETTINGS_CHANGES",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    # agw_support reads AGENTGATEWAY_BIN when imported, so it is imported afresh too.
    monkeypatch.delitem(sys.modules, "agw_support", raising=False)
    spec = importlib.util.spec_from_file_location("live_withheld_gate_probe", NATIVE / "test_live_withheld.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.pytestmark


@pytest.fixture
def binary(tmp_path: Path) -> str:
    path = tmp_path / "agentgateway"
    path.write_text("")
    return str(path)


def test_settings_changing_module_skips_with_only_the_live_api_variables(monkeypatch, binary):
    mark = _skip_mark(
        monkeypatch, AGENTGATEWAY_BIN=binary, WATCHER_LIVE_BASE_URL="http://127.0.0.1:9/api", WATCHER_LIVE_API_KEY="k"
    )
    assert mark.args == (True,)
    assert "WATCHER_LIVE_ALLOW_SETTINGS_CHANGES=1" in mark.kwargs["reason"]


@pytest.mark.parametrize("value", ["0", "true", ""])
def test_only_the_value_1_opts_in(monkeypatch, binary, value):
    mark = _skip_mark(
        monkeypatch,
        AGENTGATEWAY_BIN=binary,
        WATCHER_LIVE_BASE_URL="http://127.0.0.1:9/api",
        WATCHER_LIVE_ALLOW_SETTINGS_CHANGES=value,
    )
    assert mark.args == (True,)


def test_settings_changing_module_runs_with_the_opt_in(monkeypatch, binary):
    mark = _skip_mark(
        monkeypatch,
        AGENTGATEWAY_BIN=binary,
        WATCHER_LIVE_BASE_URL="http://127.0.0.1:9/api",
        WATCHER_LIVE_ALLOW_SETTINGS_CHANGES="1",
    )
    assert mark.args == (False,)
