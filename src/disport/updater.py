"""Explicit GitHub Release updater for a non-Git uv source installation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from filelock import FileLock, Timeout

from .backend import Failure

OWNER = "snchngny"
REPOSITORY = "disport"
API_URL = f"https://api.github.com/repos/{OWNER}/{REPOSITORY}/releases/latest"
ALLOWED_HOSTS = frozenset({"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"})
UPDATE_FILES = ("pyproject.toml", "uv.lock", "src", "scripts", "tests", "README.md", "LICENSE",
                "THIRD_PARTY_NOTICES.md", "disport", "disport.ps1", "disport.command", "start.cmd")
STATE_REL = Path(".local/updates")
MAX_API_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_FILES = 5000
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(os.path, "isjunction") and os.path.isjunction(path):
        return True
    if os.name == "nt" and path.exists():
        try:
            import ctypes
            attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            return attributes != 0xFFFFFFFF and bool(attributes & 0x400)
        except (AttributeError, OSError):
            return False
    return False


def _version(value: object) -> tuple[int, int, int]:
    text = str(value)
    match = VERSION_RE.fullmatch(text.removeprefix("v"))
    if not match:
        raise Failure("invalid-release", "安定版リリースのバージョン形式が不正です")
    return tuple(map(int, match.groups()))


def _request(url: str, limit: int) -> tuple[bytes, str]:
    class SafeRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            parsed = urlparse(newurl)
            try:
                port = parsed.port
            except ValueError:
                raise Failure("unsafe-download", "転送先URLの形式が不正です") from None
            if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS or parsed.username or parsed.password or port:
                raise Failure("unsafe-download", "GitHubの許可された配信先以外への転送を拒否しました")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        raise Failure("unsafe-download", "接続先URLの形式が不正です") from None
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS or parsed.username or parsed.password or port:
        raise Failure("unsafe-download", "GitHubの許可された配信先以外への接続を拒否しました")
    opener = build_opener(SafeRedirect())
    request = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "disport-updater"})
    try:
        with opener.open(request, timeout=30) as response:
            final = urlparse(response.geturl())
            try:
                port = final.port
            except ValueError:
                raise Failure("unsafe-download", "応答URLの形式が不正です") from None
            if final.scheme != "https" or final.hostname not in ALLOWED_HOSTS or final.username or final.password or port:
                raise Failure("unsafe-download", "GitHubの許可された配信先以外への接続を拒否しました")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise Failure("download-too-large", "GitHubからの応答が上限サイズを超えました")
            return data, response.geturl()
    except Failure:
        raise
    except (OSError, URLError, TimeoutError):
        raise Failure("network-error", "GitHub Releaseを取得できませんでした") from None


def _project_version(root: Path) -> str:
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        raise Failure("invalid-installation", "インストール情報を読み取れません") from None
    match = re.search(r'(?ms)^\[project\]\s*(.*?)(?=^\[|\Z)', text)
    fields = match.group(1) if match else ""
    name = re.search(r'(?m)^name\s*=\s*[\"\']([^\"\']+)', fields)
    version = re.search(r'(?m)^version\s*=\s*[\"\']([^\"\']+)', fields)
    if not name or name.group(1) != "disport" or not version:
        raise Failure("invalid-installation", "disportのインストール情報が不正です")
    _version(version.group(1))
    return version.group(1)


def _git_managed(root: Path) -> bool:
    return any((parent / ".git").exists() for parent in (root, *root.parents))


def _asset_url(asset: dict, version: str, name: str) -> str:
    url = str(asset.get("browser_download_url", ""))
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        raise Failure("unsafe-download", "Releaseの配信URLが不正です") from None
    expected = f"/{OWNER}/{REPOSITORY}/releases/download/v{version}/{name}"
    if (parsed.scheme != "https" or parsed.hostname != "github.com" or port or
            parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != expected):
        raise Failure("unsafe-download", "Releaseの配信URLが正規のGitHub URLではありません")
    return url


def _check_managed_paths(root: Path) -> None:
    """Reject symlinks/junctions at install and state paths before touching them."""
    for name in UPDATE_FILES:
        path = root / name
        if _is_link_or_junction(path):
            raise Failure("unsafe-installation", "更新対象にシンボリックリンクまたはjunctionがあります")
    for name in (".local", ".local/updates", ".venv", ".git"):
        path = root / name
        if _is_link_or_junction(path):
            raise Failure("unsafe-installation", "インストール管理領域にシンボリックリンクまたはjunctionがあります")
    for path in (root / ".local" / "bin", root / ".local" / "bin" / "uv", root / ".local" / "bin" / "uv.exe"):
        if path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
            raise Failure("unsafe-installation", "インストール内uvのパスにシンボリックリンクまたはjunctionがあります")
    updates = root / STATE_REL
    if updates.is_dir():
        for current, dirs, files in os.walk(updates, followlinks=False):
            if any(_is_link_or_junction(Path(current) / child)
                   for child in dirs + files):
                raise Failure("unsafe-installation", "更新履歴にシンボリックリンクまたはjunctionがあります")
    for name in UPDATE_FILES:
        base = root / name
        if base.is_dir():
            for current, dirs, files in os.walk(base, followlinks=False):
                for child in dirs + files:
                    path = Path(current) / child
                    if _is_link_or_junction(path):
                        raise Failure("unsafe-installation", "更新対象の中にシンボリックリンクまたはjunctionがあります")


def _latest_release() -> dict:
    data, _ = _request(API_URL, MAX_API_BYTES)
    try:
        release = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Failure("invalid-release", "GitHub Release情報の形式が不正です") from None
    if not isinstance(release, dict) or release.get("draft") is True or release.get("prerelease") is True:
        raise Failure("invalid-release", "GitHubが安定版Releaseを返しませんでした")
    tag = release.get("tag_name")
    version = str(tag).removeprefix("v")
    version_key = _version(version)
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise Failure("invalid-release", "GitHub Releaseの配布ファイルがありません")
    by_name = {a.get("name"): a for a in assets if isinstance(a, dict)}
    archive_name = f"disport-{version}.zip"
    archive, sums = by_name.get(archive_name), by_name.get("SHA256SUMS")
    if not isinstance(archive, dict) or not isinstance(sums, dict):
        raise Failure("invalid-release", "Releaseにバージョン付きZIPとSHA256SUMSが必要です")
    _asset_url(archive, version, archive_name)
    _asset_url(sums, version, "SHA256SUMS")
    digest = archive.get("digest")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
        raise Failure("invalid-release", "Release assetのdigest形式が不正です")
    return {"version": version, "version_key": version_key, "archive": archive,
            "sums": sums, "digest": digest,
            "release_url": f"https://github.com/{OWNER}/{REPOSITORY}/releases/tag/v{version}",
            "release_notes": str(release.get("body") or "")[:4000]}


def check(root: str | Path) -> dict:
    """Check current/latest stable versions. Performs network access only when called."""
    root = Path(root)
    if _is_link_or_junction(root):
        raise Failure("unsafe-installation", "インストール先がシンボリックリンクまたはjunctionです")
    root = root.resolve()
    _check_managed_paths(root)
    current = _project_version(root)
    release = _latest_release()
    return {"current_version": current, "latest_version": release["version"],
            "update_available": release["version_key"] > _version(current),
            "release_url": release["release_url"], "notes": release["release_notes"],
            "release_notes": release["release_notes"],
            "git_managed": _git_managed(root), "method": "uv-source"}


def _validated_tree(archive_bytes: bytes, expected_version: str, stage: Path) -> Path:
    if len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise Failure("archive-too-large", "Release ZIPが上限サイズを超えています")
    archive_file = stage / "release.zip"
    archive_file.write_bytes(archive_bytes)
    extracted = stage / "unpacked"
    extracted.mkdir()
    total, files, names = 0, 0, set()
    try:
        with zipfile.ZipFile(archive_file) as zf:
            for info in zf.infolist():
                files += 1
                if files > MAX_FILES:
                    raise Failure("archive-too-large", "ZIP内の項目数が上限を超えています")
                with archive_file.open("rb") as raw_zip:
                    raw_zip.seek(info.header_offset + 26)
                    header_lengths = raw_zip.read(4)
                    name_length = int.from_bytes(header_lengths[:2], "little")
                    raw_name = raw_zip.read(name_length)
                if b"\\" in raw_name:
                    raise Failure("unsafe-archive", "ZIPに不正なパス区切りがあります")
                name = info.filename
                if "\\" in name:
                    raise Failure("unsafe-archive", "ZIPに不正なパス区切りがあります")
                path = PurePosixPath(name)
                mode = info.external_attr >> 16
                if (path.is_absolute() or not path.parts or any(part in {"", ".", ".."} or ":" in part or
                        part.endswith((".", " ")) or part.split(".")[0].upper() in
                        {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
                        for part in path.parts)):
                    raise Failure("unsafe-archive", "ZIPに安全でないパスがあります")
                folded = "/".join(path.parts).casefold()
                if folded in names:
                    raise Failure("unsafe-archive", "ZIPに重複するパスがあります")
                names.add(folded)
                if stat.S_ISLNK(mode):
                    raise Failure("unsafe-archive", "ZIP内のシンボリックリンクを拒否しました")
                file_type = stat.S_IFMT(mode)
                if file_type and file_type not in {stat.S_IFREG, stat.S_IFDIR}:
                    raise Failure("unsafe-archive", "ZIP内の特殊ファイルを拒否しました")
                if info.is_dir():
                    continue
                total += info.file_size
                if files > MAX_FILES or total > MAX_EXPANDED_BYTES or info.file_size > MAX_EXPANDED_BYTES:
                    raise Failure("archive-too-large", "ZIPが展開上限を超えています")
                target = extracted.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as source, target.open("wb") as dest:
                    shutil.copyfileobj(source, dest, length=1024 * 1024)
    except Failure:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError):
        raise Failure("invalid-archive", "Release ZIPを安全に読み取れません") from None
    candidates = [p.parent for p in extracted.rglob("pyproject.toml") if (p.parent / "uv.lock").is_file()]
    valid = []
    for candidate in candidates:
        try:
            if _project_version(candidate) == expected_version and (candidate / "src" / "disport").is_dir():
                valid.append(candidate)
        except Failure:
            pass
    if len(valid) != 1:
        raise Failure("invalid-archive", "Release ZIPに対応するdisportソースが1つ必要です")
    candidate = valid[0]
    for path in extracted.rglob("*"):
        if path.is_file():
            try:
                relative = path.relative_to(candidate).as_posix()
            except ValueError:
                raise Failure("unsafe-archive", "ZIPにソースツリー外のファイルがあります") from None
            if relative.split("/", 1)[0] not in UPDATE_FILES:
                raise Failure("unsafe-archive", "ZIPに許可されていないファイルがあります")
    if not all((candidate / name).exists() for name in ("pyproject.toml", "uv.lock", "src")):
        raise Failure("invalid-archive", "Release ZIPの必須ファイルが不足しています")
    return candidate


def _sha256sum(data: bytes, expected_version: str) -> str:
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise Failure("invalid-checksum", "SHA256SUMSの文字コードが不正です") from None
    expected_name = f"disport-{expected_version}.zip"
    found = []
    for line in lines:
        match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?([^\s]+)", line.strip())
        if match and match.group(2) == expected_name:
            found.append(match.group(1).lower())
    if len(found) != 1:
        raise Failure("invalid-checksum", "SHA256SUMSに対象ZIPのチェックサムが1つ必要です")
    return found[0]


def _remove(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _save_json(path: Path, value: dict) -> None:
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _copy_entry(source: Path, destination: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)


def _uv_executable(root: Path) -> str:
    for candidate in (root / ".local" / "bin" / "uv.exe", root / ".local" / "bin" / "uv"):
        if candidate.is_file() and not _is_link_or_junction(candidate):
            return str(candidate)
    located = shutil.which("uv")
    if located:
        return located
    raise Failure("uv-missing", "既存のPATHまたはインストール内にuvがありません")


def _rollback(root: Path, transaction: Path, existed: dict[str, bool]) -> bool:
    backup = transaction / "backup"
    try:
        for name in reversed(UPDATE_FILES):
            target, old = root / name, backup / name
            if existed.get(name, False):
                if old.exists():
                    _remove(target)
                    os.replace(old, target)
            else:
                _remove(target)
        return True
    except OSError:
        return False


def _recover_pending(root: Path, updates: Path) -> None:
    for transaction in updates.glob("transaction-*"):
        backup = transaction / "backup"
        if _is_link_or_junction(transaction) or _is_link_or_junction(backup):
            raise Failure("recovery-required", "更新記録またはバックアップが不正です。更新履歴を確認してください")
        manifest_path = transaction / "transaction.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise Failure("recovery-required", "以前の更新記録を読み取れません。更新履歴を確認してください") from None
        if manifest.get("status") != "applying":
            continue
        existed = manifest.get("existed")
        if (not isinstance(existed, dict) or set(existed) != set(UPDATE_FILES) or
                any(type(v) is not bool for v in existed.values())):
            raise Failure("recovery-required", "以前の更新記録が不正です。更新履歴を確認してください")
        source_restored = _rollback(root, transaction, existed)
        dependencies_restored = False
        if source_restored:
            try:
                result = subprocess.run([_uv_executable(root), "sync", "--frozen", "--no-dev"], cwd=root,
                    env=os.environ.copy(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=600, check=False)
                dependencies_restored = result.returncode == 0
            except (Failure, OSError, subprocess.SubprocessError):
                dependencies_restored = False
        result_data = {"updated": False, "source_restored": source_restored,
                       "dependencies_restored": dependencies_restored, "recovered_after_interruption": True}
        _save_json(transaction / "result.json", result_data)
        manifest["status"] = "rolled-back" if source_restored and dependencies_restored else "rollback-incomplete"
        _save_json(manifest_path, manifest)
        if not source_restored or not dependencies_restored:
            raise Failure("rollback-incomplete", "中断した更新の復旧が完了しませんでした。更新結果を確認してください")


def apply(root: str | Path, expected_version: str | None = None) -> dict:
    """Apply a newer verified stable release; never stops running sessions/hosts."""
    root = Path(root)
    if _is_link_or_junction(root):
        raise Failure("unsafe-installation", "インストール先がシンボリックリンクまたはjunctionです")
    root = root.resolve()
    if _git_managed(root):
        raise Failure("git-managed", "Git管理中のインストールは自動更新できません")
    _check_managed_paths(root)
    current = _project_version(root)
    updates = root / STATE_REL
    updates.mkdir(parents=True, exist_ok=True)
    try:
        lock = FileLock(str(updates / "updater.lock"), timeout=0)
        with lock:
            _recover_pending(root, updates)
            release = _latest_release()
            if expected_version is not None and release["version"] != expected_version.removeprefix("v"):
                raise Failure("release-changed", "確認後に最新版が変わりました。内容を再確認してください")
            if release["version_key"] <= _version(current):
                return {"updated": False, "current_version": current, "latest_version": release["version"],
                        "restart_required": False}
            archive_meta, sums_meta = release["archive"], release["sums"]
            archive_url = _asset_url(archive_meta, release["version"], f"disport-{release['version']}.zip")
            sums_url = _asset_url(sums_meta, release["version"], "SHA256SUMS")
            archive_data, _ = _request(archive_url, MAX_ARCHIVE_BYTES)
            sums_data, _ = _request(sums_url, 1024 * 1024)
            expected = _sha256sum(sums_data, release["version"])
            actual = hashlib.sha256(archive_data).hexdigest()
            if actual != expected or (release["digest"] and actual != release["digest"].split(":", 1)[1].lower()):
                raise Failure("checksum-mismatch", "Release ZIPのチェックサム検証に失敗しました")
            with tempfile.TemporaryDirectory(prefix="disport-update-") as temp_name:
                temp = Path(temp_name)
                source = _validated_tree(archive_data, release["version"], temp)
                uv = _uv_executable(root)
                if any(not (root / name).exists() for name in ("pyproject.toml", "uv.lock", "src")):
                    raise Failure("invalid-installation", "更新に必要なインストールファイルがありません")
                transaction = updates / ("transaction-" + uuid.uuid4().hex)
                backup, staged = transaction / "backup", transaction / "new"
                backup.mkdir(parents=True)
                staged.mkdir()
                existed = {}
                for name in UPDATE_FILES:
                    incoming, target = source / name, root / name
                    existed[name] = target.exists()
                    if incoming.exists(): _copy_entry(incoming, staged / name)
                manifest = {"previous_version": current, "target_version": release["version"],
                            "existed": existed, "status": "prepared"}
                _save_json(transaction / "transaction.json", manifest)
                result_path = transaction / "result.json"
                try:
                    manifest["status"] = "applying"
                    _save_json(transaction / "transaction.json", manifest)
                    for name in UPDATE_FILES:
                        target, old, incoming = root / name, backup / name, staged / name
                        if target.exists(): os.replace(target, old)
                        if incoming.exists(): os.replace(incoming, target)
                    result = subprocess.run([uv, "sync", "--frozen", "--no-dev"], cwd=root,
                                            env=os.environ.copy(), stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            timeout=600, check=False)
                    if result.returncode != 0:
                        raise Failure("sync-failed", "新しい依存関係を同期できませんでした")
                except Exception:
                    source_restored = _rollback(root, transaction, existed)
                    dependencies_restored = False
                    if source_restored:
                        try:
                            old_sync = subprocess.run([uv, "sync", "--frozen", "--no-dev"], cwd=root,
                                env=os.environ.copy(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=600, check=False)
                            dependencies_restored = old_sync.returncode == 0
                        except (OSError, subprocess.SubprocessError):
                            dependencies_restored = False
                    result = {"updated": False, "source_restored": source_restored,
                              "dependencies_restored": dependencies_restored}
                    _save_json(result_path, result)
                    manifest["status"] = "rolled-back" if source_restored and dependencies_restored else "rollback-incomplete"
                    _save_json(transaction / "transaction.json", manifest)
                    if not source_restored or not dependencies_restored:
                        raise Failure("rollback-incomplete", "旧ソースへ戻しましたが、依存関係の復旧に失敗しました。更新結果を確認してください") from None
                    raise Failure("sync-failed", "更新に失敗したため、旧ソースと依存関係へ戻しました") from None
                result = {"updated": True, "previous_version": current, "current_version": release["version"],
                          "restart_required": True}
                manifest["status"] = "complete"
                _save_json(transaction / "transaction.json", manifest)
                _save_json(result_path, result)
            return result
    except Timeout:
        raise Failure("update-in-progress", "別の更新処理が実行中です") from None
