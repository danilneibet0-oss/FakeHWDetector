from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKEHW_CONFIG", str(tmp_path / "settings.json"))
    monkeypatch.setenv("FAKEHW_NO_AUTO_UPDATE", "1")


@pytest.fixture
def rules_dir() -> Path:
    return FIXTURES / "rules"
