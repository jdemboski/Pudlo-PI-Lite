"""Regression tests for legacy default_client/default_account cleanup in JIRA tools."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _load_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_HERE = Path(__file__).resolve().parent
_JIRA_SCRIPTS = _HERE.parent / "JIRA" / "scripts"

_jira_shared = _load_module("jira_shared", _JIRA_SCRIPTS / "jira_shared.py")
_dashboard = _load_module("build_team_dashboard_excel", _JIRA_SCRIPTS / "build_team_dashboard_excel.py")


class TestResolveClientAccount:
    def test_prefers_explicit_overrides(self):
        client, account = _jira_shared.resolve_client_account(
            {"client": "SW", "account": "BIOS"},
            "ClientX",
            "AccountY",
            context="test",
        )
        assert client == "ClientX"
        assert account == "AccountY"

    def test_uses_config_values_when_present(self):
        client, account = _jira_shared.resolve_client_account(
            {"client": "SW", "account": "BIOS"},
            context="test",
        )
        assert client == "SW"
        assert account == "BIOS"

    def test_rejects_missing_values(self):
        with pytest.raises(RuntimeError, match="requires explicit client/account"):
            _jira_shared.resolve_client_account({}, context="test")

    def test_rejects_legacy_defaults(self):
        with pytest.raises(RuntimeError, match="deprecated legacy defaults"):
            _jira_shared.resolve_client_account(
                {"client": "default_client", "account": "default_account"},
                context="test",
            )


class TestFindFile:
    def test_returns_exact_match(self, tmp_path: Path):
        exact = tmp_path / "queue.csv"
        exact.write_text("a,b\n1,2\n", encoding="utf-8")
        assert _dashboard.find_file(str(tmp_path), "queue") == str(exact)

    def test_ignores_legacy_default_suffix_file(self, tmp_path: Path):
        legacy = tmp_path / "queue_default_client_default_account.csv"
        legacy.write_text("a,b\n1,2\n", encoding="utf-8")
        assert _dashboard.find_file(str(tmp_path), "queue") is None

    def test_returns_latest_nonlegacy_match(self, tmp_path: Path):
        older = tmp_path / "queue_20260820T120003Z.csv"
        newer = tmp_path / "queue_20260821T120003Z.csv"
        older.write_text("a,b\n1,2\n", encoding="utf-8")
        newer.write_text("a,b\n3,4\n", encoding="utf-8")
        assert _dashboard.find_file(str(tmp_path), "queue") == str(newer)
