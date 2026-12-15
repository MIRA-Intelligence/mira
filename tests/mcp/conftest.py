import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "mira-home"))


@pytest.fixture
def ui_channel():
    from unittest.mock import MagicMock

    from mira_engine.channels.ui import UiChannel
    return MagicMock(spec=UiChannel)
