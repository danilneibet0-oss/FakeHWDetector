"""Application self-updater: GitHub Releases (installed / portable) and `git pull` (source checkout).

Nothing here touches the network or git unless `check()` or `apply()` is explicitly called.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__, branding, paths

MAX_ASSET_BYTES = 250 * 1024 * 1024
DEFAULT_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 120.0
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?$")
_PY_VERSION_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')
_SHA256_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
_CREATION_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_DETACHED_FLAGS = (0x08000000 | 0x00000200) if sys.platform == "win32" else 0  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP


class AppUpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class UpdateInfo:
    available: bool
    mode: str  # "git" | "installer" | "portable" | "github"
    current_version: str
    latest_version: str
    summary: str = ""
    download_url: str | None = None
    asset_name: str | None = None
    checksum_url: str | None = None
    release_url: str | None = None
    commits_behind: int = 0
    dirty: bool = False


@dataclass(frozen=True)
class UpdateResult:
    applied: bool
    mode: str
    restart_required: bool = False
    exit_to_finish: bool = False
    message: str = ""


def parse_version(text: str) -> tuple[tuple[int, ...], int, str] | None:
    """Parse semantic version strings like 'v0.1.2' or '0.2.0-rc1' into a comparable key."""
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    nums = tuple(int(part) for part in m.group(1).split("."))
    pre = m.group(2) or ""
    return nums, (0 if pre else 1), pre


def is_newer_version(latest: str, current: str) -> bool:
    """Return True iff `latest` is strictly newer than `current`."""
    lv, cv = parse_version(latest), parse_version(current)
    if lv is None or cv is None:
        return False
    width = max(len(lv[0]), len(cv[0]))
    l_nums = lv[0] + (0,) * (width - len(lv[0]))
    c_nums = cv[0] + (0,) * (width - len(cv[0]))
    return (l_nums, lv[1], lv[2]) > (c_nums, cv[1], cv[2])


def detect_mode(repo_root: Path | None = None) -> str:
    """Detect how the app is installed: 'portable', 'installer', 'git', or 'github'."""
    if getattr(sys, "frozen", False):
        return "portable" if paths.portable_data_dir() is not None else "installer"
    root = repo_root or Path(__file__).resolve().parent.parent
    if (root / ".git").exists():
        return "git"
    return "github"


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not resolved.startswith("https://"):
            raise AppUpdateError(f"refused non-HTTPS redirect: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _require_https(url: str) -> None:
    if not url.startswith("https://"):
        raise AppUpdateError(f"only https:// URLs are allowed: {url}")


def default_fetch_json(url: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    _require_https(url)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{branding.CLI_NAME}/{__version__}",
        },
    )
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(2 * 1024 * 1024)
        parsed = json.loads(data.decode("utf-8"))
    except AppUpdateError:
        raise
    except Exception as e:
        raise AppUpdateError(f"failed to check updates: {e}") from e
    if not isinstance(parsed, dict):
        raise AppUpdateError("unexpected GitHub API response")
    return parsed


def default_download(url: str, dest: Path, timeout: float = DOWNLOAD_TIMEOUT) -> Path:
    _require_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": f"{branding.CLI_NAME}/{__version__}"})
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler)
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with opener.open(req, timeout=timeout) as resp, dest.open("wb") as fh:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ASSET_BYTES:
                    raise AppUpdateError("update download exceeded size limit")
                fh.write(chunk)
    except AppUpdateError:
        dest.unlink(missing_ok=True)
        raise
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise AppUpdateError(f"download failed: {e}") from e
    return dest


def default_run_git(args: list[str], cwd: Path, timeout: float = 30.0) -> tuple[int, str, str]:
    git = shutil.which("git")
    if not git:
        raise AppUpdateError("git executable not found")
    try:
        proc = subprocess.run(
            [git, *args],
            cwd=str(cwd),
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATION_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AppUpdateError(f"git failed: {e}") from e
    return proc.returncode, proc.stdout.decode("utf-8", "replace").strip(), proc.stderr.decode("utf-8", "replace").strip()


def _pick_asset(assets: list[dict], suffix: str) -> dict | None:
    preferred_prefix = f"{branding.APP_NAME.lower()}-"
    matches = [a for a in assets if str(a.get("name", "")).lower().endswith(suffix)]
    for asset in matches:
        if str(asset.get("name", "")).lower().startswith(preferred_prefix):
            return asset
    return matches[0] if matches else None


def _pick_checksum_asset(assets: list[dict], asset_name: str | None) -> str | None:
    names = {f"{asset_name.lower()}.sha256"} if asset_name else set()
    names.update({"sha256sums", "sha256sums.txt", "checksums.txt"})
    for a in assets:
        if str(a.get("name", "")).lower() in names:
            url = a.get("browser_download_url")
            if isinstance(url, str) and url.startswith("https://"):
                return url
    return None


def _expected_sha256(checksum_text: str, asset_name: str) -> str | None:
    target = asset_name.lower()
    for line in checksum_text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _SHA256_RE.match(line)
        if m and Path(m.group(2).strip()).name.lower() == target:
            return m.group(1).lower()
        if re.fullmatch(r"[0-9a-fA-F]{64}", line):
            return line.lower()
    return None


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def extract_portable_zip(zip_path: Path, stage_dir: Path) -> Path:
    """Safely extract a portable release zip (rejecting Zip Slip) and return the payload folder."""
    stage_dir.mkdir(parents=True, exist_ok=True)
    root = stage_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.infolist():
                rel = Path(member.filename)
                if rel.is_absolute() or ".." in rel.parts or (rel.parts and ":" in rel.parts[0]):
                    raise AppUpdateError(f"unsafe path in archive: {member.filename}")
                target = (root / rel).resolve()
                if not target.is_relative_to(root):
                    raise AppUpdateError(f"unsafe path in archive: {member.filename}")
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as e:
        raise AppUpdateError(f"invalid portable archive: {e}") from e

    children = [p for p in root.iterdir()]
    payload = children[0] if len(children) == 1 and children[0].is_dir() else root
    # Never overwrite the user's portable data directory
    staged_data = payload / "data"
    if staged_data.exists():
        shutil.rmtree(staged_data)
    return payload


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_installer_script(pid: int, setup_exe: Path, temp_dir: Path, relaunch: Path | None) -> str:
    lines = [
        f"Wait-Process -Id {pid} -Timeout 60 -ErrorAction SilentlyContinue",
        "Start-Sleep -Milliseconds 500",
        f"$p = Start-Process -FilePath {_ps_quote(str(setup_exe))} "
        "-ArgumentList '/SILENT','/CLOSEAPPLICATIONS','/NORESTART' -Wait -PassThru",
    ]
    if relaunch is not None:
        lines.append(f"if ($p.ExitCode -eq 0 -and (Test-Path -LiteralPath {_ps_quote(str(relaunch))})) "
                     f"{{ Start-Process -FilePath {_ps_quote(str(relaunch))} }}")
    lines.append(f"Remove-Item -LiteralPath {_ps_quote(str(temp_dir))} -Recurse -Force -ErrorAction SilentlyContinue")
    return "\n".join(lines)


def build_portable_script(pid: int, payload_dir: Path, target_dir: Path, temp_dir: Path, relaunch: Path | None) -> str:
    lines = [
        f"Wait-Process -Id {pid} -Timeout 60 -ErrorAction SilentlyContinue",
        "Start-Sleep -Milliseconds 500",
        "$ok = $false",
        "for ($i = 0; $i -lt 5 -and -not $ok; $i++) {",
        "  try {",
        f"    Get-ChildItem -LiteralPath {_ps_quote(str(payload_dir))} -Force | ForEach-Object {{",
        "      if ($_.Name -ieq 'data') { return }",
        f"      Copy-Item -LiteralPath $_.FullName -Destination {_ps_quote(str(target_dir))} -Recurse -Force",
        "    }",
        "    $ok = $true",
        "  } catch { Start-Sleep -Seconds 1 }",
        "}",
    ]
    if relaunch is not None:
        lines.append(f"if ($ok -and (Test-Path -LiteralPath {_ps_quote(str(relaunch))})) "
                     f"{{ Start-Process -FilePath {_ps_quote(str(relaunch))} }}")
    lines.append(f"Remove-Item -LiteralPath {_ps_quote(str(temp_dir))} -Recurse -Force -ErrorAction SilentlyContinue")
    return "\n".join(lines)


def default_launch_ps(script: str) -> None:
    if sys.platform != "win32":
        raise AppUpdateError("Windows helper launch is only available on Windows")
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        raise AppUpdateError("PowerShell not found")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    subprocess.Popen(
        [exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
        creationflags=_DETACHED_FLAGS,
        close_fds=True,
    )


class AppUpdater:
    """Checks for updates and applies them automatically after user confirmation."""

    def __init__(
        self,
        repo: str = branding.GITHUB_REPO,
        current_version: str = __version__,
        mode: str | None = None,
        repo_root: Path | None = None,
        fetch_json: Callable[[str], dict] = default_fetch_json,
        download: Callable[[str, Path], Path] = default_download,
        run_git: Callable[[list[str], Path], tuple[int, str, str]] = default_run_git,
        launch_ps: Callable[[str], None] = default_launch_ps,
    ) -> None:
        self.repo = repo
        self.current_version = current_version
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent
        self.mode = mode or detect_mode(self.repo_root)
        self.fetch_json = fetch_json
        self.download = download
        self.run_git = run_git
        self.launch_ps = launch_ps

    @property
    def latest_release_api(self) -> str:
        return f"https://api.github.com/repos/{self.repo}/releases/latest"

    def check(self) -> UpdateInfo:
        if self.mode == "git":
            return self._check_git()
        return self._check_github()

    def _check_git(self) -> UpdateInfo:
        rc, _, err = self.run_git(["fetch", "--tags"], self.repo_root)
        if rc != 0:
            raise AppUpdateError(f"git fetch failed: {err or 'unknown error'}")
        rc, upstream, _ = self.run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], self.repo_root)
        if rc != 0 or not upstream:
            upstream = "origin/main"
        rc, behind_s, err = self.run_git(["rev-list", "--count", f"HEAD..{upstream}"], self.repo_root)
        if rc != 0:
            raise AppUpdateError(f"git rev-list failed: {err or upstream}")
        behind = int(behind_s or "0")
        rc, status_out, _ = self.run_git(["status", "--porcelain"], self.repo_root)
        dirty = bool(rc == 0 and status_out.strip())

        latest_version = self.current_version
        summary = ""
        if behind > 0:
            rc_ver, init_src, _ = self.run_git(["show", f"{upstream}:fakehw/__init__.py"], self.repo_root)
            if rc_ver == 0:
                m = _PY_VERSION_RE.search(init_src)
                if m:
                    latest_version = m.group(1)
            rc_log, log_out, _ = self.run_git(["log", "--oneline", "-n", "5", f"HEAD..{upstream}"], self.repo_root)
            if rc_log == 0:
                summary = log_out
            if latest_version == self.current_version:
                rc_sha, sha, _ = self.run_git(["rev-parse", "--short", upstream], self.repo_root)
                if rc_sha == 0 and sha:
                    latest_version = f"{self.current_version}+{sha}"

        return UpdateInfo(
            available=behind > 0,
            mode="git",
            current_version=self.current_version,
            latest_version=latest_version,
            summary=summary,
            release_url=f"https://github.com/{self.repo}",
            commits_behind=behind,
            dirty=dirty,
        )

    def _check_github(self) -> UpdateInfo:
        data = self.fetch_json(self.latest_release_api)
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise AppUpdateError("GitHub release has no tag_name")
        latest = tag.lstrip("vV")
        available = is_newer_version(latest, self.current_version)
        assets = data.get("assets") if isinstance(data.get("assets"), list) else []
        suffix = "-portable.zip" if self.mode == "portable" else "-setup.exe"
        asset = _pick_asset(assets, suffix) if self.mode in ("installer", "portable") else None
        download_url = asset.get("browser_download_url") if asset else None
        if download_url is not None and not str(download_url).startswith("https://"):
            download_url = None
        asset_name = str(asset.get("name")) if asset and asset.get("name") else None
        checksum_url = _pick_checksum_asset(assets, asset_name)
        body = str(data.get("body") or "").strip()
        summary = "\n".join(body.splitlines()[:6])
        return UpdateInfo(
            available=available,
            mode=self.mode,
            current_version=self.current_version,
            latest_version=latest,
            summary=summary,
            download_url=str(download_url) if download_url else None,
            asset_name=asset_name,
            checksum_url=checksum_url,
            release_url=str(data.get("html_url") or f"https://github.com/{self.repo}/releases"),
        )

    def apply(self, info: UpdateInfo, relaunch_gui: bool = False) -> UpdateResult:
        if not info.available:
            return UpdateResult(applied=False, mode=info.mode, message="already up to date")
        if info.mode == "git":
            return self._apply_git(info)
        if info.mode in ("installer", "portable"):
            return self._apply_release(info, relaunch_gui=relaunch_gui)
        raise AppUpdateError(
            f"automatic update is not supported for this installation; download from {info.release_url or self.repo}"
        )

    def _apply_git(self, info: UpdateInfo) -> UpdateResult:
        if info.dirty:
            raise AppUpdateError("working tree has uncommitted changes; commit or stash them before updating")
        rc, out, err = self.run_git(["pull", "--ff-only"], self.repo_root)
        if rc != 0:
            raise AppUpdateError(f"git pull failed: {err or out or 'unknown error'}")
        return UpdateResult(
            applied=True,
            mode="git",
            restart_required=True,
            exit_to_finish=False,
            message=out or f"updated to {info.latest_version}",
        )

    def _verify_checksum_if_present(self, asset_path: Path, info: UpdateInfo, work_dir: Path) -> None:
        if not info.checksum_url or not info.asset_name:
            return
        sums_path = self.download(info.checksum_url, work_dir / "checksums.txt")
        expected = _expected_sha256(sums_path.read_text(encoding="utf-8", errors="replace"), info.asset_name)
        if expected is not None and _file_sha256(asset_path) != expected:
            asset_path.unlink(missing_ok=True)
            raise AppUpdateError(f"SHA-256 checksum mismatch for {info.asset_name}")

    def _apply_release(self, info: UpdateInfo, relaunch_gui: bool) -> UpdateResult:
        if not info.download_url or not info.asset_name:
            raise AppUpdateError(
                f"no matching {info.mode} asset found in release {info.latest_version}"
            )
        work_dir = Path(tempfile.mkdtemp(prefix=f"{branding.CLI_NAME}-update-"))
        try:
            asset_path = self.download(info.download_url, work_dir / info.asset_name)
            self._verify_checksum_if_present(asset_path, info, work_dir)

            exe_dir = Path(sys.executable).resolve().parent
            relaunch = (exe_dir / f"{branding.APP_NAME}.exe") if relaunch_gui else None
            if info.mode == "installer":
                script = build_installer_script(os.getpid(), asset_path, work_dir, relaunch)
            else:
                payload = extract_portable_zip(asset_path, work_dir / "stage")
                script = build_portable_script(os.getpid(), payload, exe_dir, work_dir, relaunch)
            self.launch_ps(script)
        except Exception:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise
        return UpdateResult(
            applied=True,
            mode=info.mode,
            restart_required=True,
            exit_to_finish=True,
            message=f"installing {info.latest_version}",
        )
