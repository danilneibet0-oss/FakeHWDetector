import hashlib
import zipfile
from pathlib import Path

import pytest

from fakehw import branding, cli
from fakehw.settings import Settings
from fakehw.updater import (
    AppUpdateError,
    AppUpdater,
    UpdateInfo,
    detect_mode,
    extract_portable_zip,
    is_newer_version,
    parse_version,
)


def test_version_parsing_and_comparison():
    assert parse_version("v0.1.2") == ((0, 1, 2), 1, "")
    assert is_newer_version("v0.1.2", "0.1.1") is True
    assert is_newer_version("0.1.1", "0.1.1") is False
    assert is_newer_version("0.1.0", "0.1.1") is False
    assert is_newer_version("0.2", "0.1.9") is True
    assert is_newer_version("0.2.0", "0.2.0-rc1") is True
    assert is_newer_version("0.2.0-rc1", "0.2.0") is False
    assert is_newer_version("not-a-version", "0.1.1") is False


def test_detect_mode(tmp_path, monkeypatch):
    monkeypatch.setattr("fakehw.updater.sys.frozen", False, raising=False)
    assert detect_mode(tmp_path) == "github"
    (tmp_path / ".git").mkdir()
    assert detect_mode(tmp_path) == "git"

    monkeypatch.setattr("fakehw.updater.sys.frozen", True, raising=False)
    monkeypatch.setattr("fakehw.updater.paths.portable_data_dir", lambda: None)
    assert detect_mode(tmp_path) == "installer"
    monkeypatch.setattr("fakehw.updater.paths.portable_data_dir", lambda: tmp_path / "data")
    assert detect_mode(tmp_path) == "portable"


def test_git_check_detects_commits_and_remote_version(tmp_path):
    responses = {
        ("fetch", "--tags"): (0, "", ""),
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): (0, "origin/main", ""),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "2", ""),
        ("status", "--porcelain"): (0, "", ""),
        ("show", "origin/main:fakehw/__init__.py"): (0, '__version__ = "0.1.2"', ""),
        ("log", "--oneline", "-n", "5", "HEAD..origin/main"): (0, "abc1234 Fix bugs\ndef5678 Release 0.1.2", ""),
    }

    upd = AppUpdater(mode="git", current_version="0.1.1", repo_root=tmp_path, run_git=lambda args, _cwd: responses[tuple(args)])
    info = upd.check()
    assert info.available is True
    assert info.latest_version == "0.1.2"
    assert info.commits_behind == 2
    assert info.dirty is False
    assert "Fix bugs" in info.summary


def test_git_apply_pulls_and_rejects_dirty_tree(tmp_path):
    calls = []

    def run_git(args, _cwd):
        calls.append(args)
        return (0, "Fast-forward", "")

    upd = AppUpdater(mode="git", current_version="0.1.1", repo_root=tmp_path, run_git=run_git)
    clean_info = UpdateInfo(available=True, mode="git", current_version="0.1.1", latest_version="0.1.2", commits_behind=1)
    res = upd.apply(clean_info)
    assert res.applied is True and res.restart_required is True and res.exit_to_finish is False
    assert calls == [["pull", "--ff-only"]]

    dirty_info = UpdateInfo(available=True, mode="git", current_version="0.1.1", latest_version="0.1.2", dirty=True)
    with pytest.raises(AppUpdateError, match="uncommitted"):
        upd.apply(dirty_info)


def test_github_installer_check_and_apply_with_sha256_check(tmp_path):
    payload = b"MZfake-installer-binary"
    good_hash = hashlib.sha256(payload).hexdigest()
    asset_name = f"{branding.APP_NAME}-0.2.0-setup.exe"
    release = {
        "tag_name": "v0.2.0",
        "html_url": f"https://github.com/{branding.GITHUB_REPO}/releases/tag/v0.2.0",
        "body": "Bug fixes\nFaster scans",
        "assets": [
            {"name": f"{branding.APP_NAME}-0.2.0-portable.zip", "browser_download_url": "https://example.invalid/p.zip"},
            {"name": asset_name, "browser_download_url": "https://example.invalid/setup.exe"},
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.invalid/SHA256SUMS.txt"},
        ],
    }

    launched = []

    def fake_download(url, dest: Path):
        if url.endswith("SHA256SUMS.txt"):
            dest.write_text(f"{good_hash}  {asset_name}\n", encoding="utf-8")
        else:
            dest.write_bytes(payload)
        return dest

    upd = AppUpdater(
        mode="installer", current_version="0.1.1",
        fetch_json=lambda _u: release, download=fake_download, launch_ps=launched.append,
    )
    info = upd.check()
    assert info.available is True and info.latest_version == "0.2.0" and info.asset_name == asset_name
    assert info.checksum_url == "https://example.invalid/SHA256SUMS.txt"

    res = upd.apply(info, relaunch_gui=True)
    assert res.applied is True and res.exit_to_finish is True
    assert len(launched) == 1 and "/SILENT" in launched[0] and f"{branding.APP_NAME}.exe" in launched[0]

    # Bad checksum must abort and not launch installer
    def bad_download(url, dest: Path):
        if url.endswith("SHA256SUMS.txt"):
            dest.write_text(f"{'0' * 64}  {asset_name}\n", encoding="utf-8")
        else:
            dest.write_bytes(payload)
        return dest

    launched.clear()
    bad_upd = AppUpdater(mode="installer", current_version="0.1.1", fetch_json=lambda _u: release,
                         download=bad_download, launch_ps=launched.append)
    with pytest.raises(AppUpdateError, match="checksum mismatch"):
        bad_upd.apply(info)
    assert launched == []


def test_extract_portable_zip_strips_data_and_blocks_zip_slip(tmp_path):
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as z:
        z.writestr(f"{branding.APP_NAME}/{branding.APP_NAME}.exe", b"MZ")
        z.writestr(f"{branding.APP_NAME}/data/settings.json", b"{}")
    payload = extract_portable_zip(good, tmp_path / "stage_good")
    assert (payload / f"{branding.APP_NAME}.exe").is_file()
    assert not (payload / "data").exists()

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../escape.exe", b"bad")
    with pytest.raises(AppUpdateError, match="unsafe path"):
        extract_portable_zip(evil, tmp_path / "stage_evil")


def test_github_portable_apply_launches_copy_script(tmp_path):
    asset_name = f"{branding.APP_NAME}-0.2.0-portable.zip"
    release = {
        "tag_name": "v0.2.0",
        "assets": [{"name": asset_name, "browser_download_url": "https://example.invalid/p.zip"}],
    }
    launched = []

    def fake_download(_url, dest: Path):
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr(f"{branding.APP_NAME}/{branding.APP_NAME}.exe", b"MZ")
        return dest

    upd = AppUpdater(mode="portable", current_version="0.1.1", fetch_json=lambda _u: release,
                     download=fake_download, launch_ps=launched.append)
    info = upd.check()
    res = upd.apply(info, relaunch_gui=True)
    assert res.applied is True and res.exit_to_finish is True
    assert len(launched) == 1 and "Copy-Item" in launched[0] and "'data'" in launched[0]


def test_cli_update_check_prompt_and_config(monkeypatch, capsys):
    info = UpdateInfo(available=True, mode="git", current_version="0.1.1", latest_version="0.2.0", summary="abc Fix")
    applied = []

    class FakeUpd:
        def check(self):
            return info

        def apply(self, inf, relaunch_gui=False):
            applied.append((inf.latest_version, relaunch_gui))
            from fakehw.updater import UpdateResult

            return UpdateResult(applied=True, mode="git", restart_required=True)

    monkeypatch.setattr(cli, "AppUpdater", FakeUpd)
    assert cli.main(["update", "--check"]) == 0
    assert "0.2.0" in capsys.readouterr().out and applied == []

    monkeypatch.setattr("builtins.input", lambda _p="": "n")
    assert cli.main(["update"]) == 0
    assert "cancelled" in capsys.readouterr().out.lower() and applied == []

    monkeypatch.setattr("builtins.input", lambda _p="": "да")
    assert cli.main(["update"]) == 0
    assert applied == [("0.2.0", False)]

    assert cli.main(["update", "-y"]) == 0
    assert len(applied) == 2

    assert cli.main(["config", "--theme", "dark", "--auto-updates", "off"]) == 0
    s = Settings.load()
    assert s.theme == "dark" and s.auto_check_updates is False
