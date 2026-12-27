"""A config file that can't be written or read, e.g. left owned by root after `sudo finance setup`."""

import json
import os

import pytest

from transactions_cli import config
from transactions_cli.main import app


@pytest.fixture
def claimed(fake_provider, monkeypatch) -> list[str]:
    """The setup tokens claimed. Each works only once."""
    tokens = []

    async def claim(setup_token, client):
        tokens.append(setup_token)
        return {"token": setup_token}

    monkeypatch.setattr(fake_provider, "connect", claim)
    return tokens


def _block_config_file(tmp_path, monkeypatch):
    # A directory in its place can't be opened as a file, even by root.
    config.config_file().mkdir(parents=True)


def _block_config_home(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "file"))


def _read_only_file(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can write to read-only files")
    config.config_file().parent.mkdir()
    config.config_file().write_text("{}")
    config.config_file().chmod(0o400)


def _read_only_directory(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can write to read-only directories")
    config.config_file().parent.mkdir(mode=0o500)


@pytest.mark.parametrize("block", [_block_config_file, _block_config_home, _read_only_file, _read_only_directory])
def test_setup_keeps_the_token_when_the_config_cannot_be_written(runner, claimed, tmp_path, monkeypatch, block):
    block(tmp_path, monkeypatch)

    result = runner.invoke(app, ["setup", "fake", "--token", "one-time"])

    assert claimed == []
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # Not a traceback.
    assert f"Setup failed: Can't write {config.config_file()}" in result.stderr


def test_rejected_token_leaves_the_existing_config_alone(runner):
    assert runner.invoke(app, ["setup", "fake", "--token", "good"]).exit_code == 0
    before = config.config_file().read_text()

    assert runner.invoke(app, ["setup", "fake", "--token", "bad"]).exit_code == 1

    assert config.config_file().read_text() == before


def test_rejected_first_token_leaves_no_config(runner):
    assert runner.invoke(app, ["setup", "fake", "--token", "bad"]).exit_code == 1

    assert "No provider configured" in runner.invoke(app, ["accounts"]).stderr


@pytest.mark.parametrize("command", ["accounts", "view"])
def test_unreadable_config_is_reported(runner, command):
    config.config_file().mkdir(parents=True)

    result = runner.invoke(app, [command])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert f"Configuration error: Can't read {config.config_file()}" in result.stderr


def test_setup_replaces_a_config_others_could_read(runner):
    path = config.config_file()
    path.parent.mkdir()
    path.write_text("x" * 5000)
    path.chmod(0o644)

    assert runner.invoke(app, ["setup", "fake", "--token", "good"]).exit_code == 0

    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["provider"] == "fake"
