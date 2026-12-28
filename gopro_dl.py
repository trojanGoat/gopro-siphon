#!/usr/bin/env python3
"""gopro-siphon: Full-resolution GoPro Cloud archiver & Google Drive offloader.

Siphons videos (or all media) from your GoPro Cloud library (gopro.com)
without the web interface's 25-file limit. Supports:
  - True 4K/5.3K original source downloads (avoids 1080p proxy downgrades)
  - Direct CDN source streaming with HTTP Range resume + ZIP fallback
  - Bounded local staging buffer + parallel Google Drive API v3 32 MiB resumable uploads
  - Date-based folder organization (YYYY-MM) with original capture timestamps preserved
  - Persistent resume ledger (state.json) so interrupted runs pick right back up
"""

from __future__ import annotations

__version__ = "0.2.0"

import argparse
import concurrent.futures
import datetime as dt
import json
import mimetypes
import os
import queue
import re
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import requests
from tqdm import tqdm

API_HOST = "https://api.gopro.com"
ACCEPT_HEADER = "application/vnd.gopro.jk.media+json; version=2.0.0"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FULL_SEARCH_FIELDS = (
    "id,captured_at,created_at,content_title,filename,file_extension,"
    "file_size,type,ready_to_view,source_duration"
)
FALLBACK_SEARCH_FIELDS = "id,created_at,content_title,filename,file_extension,type"

VIDEO_TYPES = {
    "video",
    "timelapsevideo",
    "chaptered",
    "multiclipedit",
    "externalvideo",
    "loopedvideo",
    "highlightvideo",
    "multi_clip_edit",
}
PHOTO_TYPES = {
    "photo",
    "burst",
    "timelapse",
    "liveburst",
    "continuous",
}
VIDEO_EXTENSIONS = {"mp4", "mov", "360", "avi", "mkv", "m4v"}
PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "gpr", "dng", "heic", "webp"}


class AuthExpiredError(RuntimeError):
    """Raised when GoPro rejects the session token (HTTP 401/403)."""


@dataclass
class AuthCredentials:
    access_token: str
    user_id: str | None = None


@dataclass
class MediaItem:
    id: str
    filename: str
    media_type: str = ""
    file_extension: str = ""
    file_size: int = 0
    captured_at: str = ""
    created_at: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def timestamp_str(self) -> str:
        return self.captured_at or self.created_at

    @property
    def captured_dt(self) -> dt.datetime | None:
        raw_ts = self.timestamp_str
        if not raw_ts:
            return None
        try:
            # Handle trailing 'Z'
            return dt.datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            return None

    @property
    def is_video(self) -> bool:
        t = self.media_type.lower().strip()
        if t in VIDEO_TYPES:
            return True
        if t in PHOTO_TYPES:
            return False
        ext = self.normalized_extension
        if ext in VIDEO_EXTENSIONS:
            return True
        if ext in PHOTO_EXTENSIONS:
            return False
        return True  # Default unknown items to included if ambiguous

    @property
    def is_photo(self) -> bool:
        t = self.media_type.lower().strip()
        if t in PHOTO_TYPES:
            return True
        if t in VIDEO_TYPES:
            return False
        return self.normalized_extension in PHOTO_EXTENSIONS

    @property
    def normalized_extension(self) -> str:
        if self.file_extension:
            return self.file_extension.lower().lstrip(".")
        suffix = Path(self.filename).suffix.lower().lstrip(".")
        return suffix


def parse_auth_input(raw: str) -> AuthCredentials:
    """Extract gp_access_token (and optional gp_user_id) from raw token,
    Bearer header, or full browser Cookie header."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty authentication token.")

    # Strip surrounding quotes if user copied with quotes
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()

    user_id: str | None = None
    uid_match = re.search(r"gp_user_id=([^;\s]+)", text)
    if uid_match:
        user_id = uid_match.group(1).strip()

    cookie_match = re.search(r"gp_access_token=([^;\s]+)", text)
    if cookie_match:
        return AuthCredentials(access_token=cookie_match.group(1).strip(), user_id=user_id)

    bearer_match = re.match(r"^(?:Authorization:\s*)?Bearer\s+(\S+)$", text, flags=re.IGNORECASE)
    if bearer_match:
        return AuthCredentials(access_token=bearer_match.group(1).strip(), user_id=user_id)

    # Otherwise assume it's the bare token itself (strip any trailing semicolon)
    token = text.rstrip(";").strip()
    if not token or any(ch.isspace() for ch in token):
        raise ValueError(
            "Could not parse gp_access_token from input. Paste either the bare "
            "gp_access_token value or the full Cookie header from gopro.com."
        )
    return AuthCredentials(access_token=token, user_id=user_id)


def load_credentials(
    token_arg: str | None = None,
    token_file: Path | None = None,
    interactive: bool = True,
) -> AuthCredentials:
    """Resolve GoPro credentials from CLI arg, env var, token file, or prompt."""
    if token_arg:
        return parse_auth_input(token_arg)

    for env_key in ("GOPRO_AUTH_TOKEN", "AUTH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            creds = parse_auth_input(val)
            if not creds.user_id:
                env_uid = os.environ.get("GOPRO_USER_ID") or os.environ.get("USER_ID")
                if env_uid:
                    creds.user_id = env_uid.strip()
            return creds

    if token_file and token_file.exists():
        content = token_file.read_text(encoding="utf-8", errors="ignore").strip()
        if content:
            return parse_auth_input(content)

    if not interactive:
        raise ValueError(
            "No GoPro token found. Pass --token, set GOPRO_AUTH_TOKEN, "
            f"or save it in {token_file or 'token.txt'}."
        )

    print(
        "\nPaste your GoPro 'gp_access_token' cookie value (or full Cookie header)\n"
        "from DevTools -> Application -> Cookies -> https://gopro.com:\n"
    )
    entered = input("Token: ").strip()
    return parse_auth_input(entered)


def sanitize_filename(name: str, fallback_id: str, extension: str = "") -> str:
    """Clean a filename for safe local filesystem storage."""
    base = os.path.basename(name.strip()) if name else ""
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip(" .")
    if not base:
        base = f"gopro_{fallback_id}"
    if extension:
        ext = extension.lstrip(".")
        if ext and not Path(base).suffix:
            base = f"{base}.{ext}"
    return base


def format_bytes(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.2f} TB"


class StateLedger:
    """Thread-safe JSON ledger tracking completed media IDs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.completed: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("completed"), dict):
                self.completed = data["completed"]
        except (OSError, json.JSONDecodeError):
            # Keep empty ledger if corrupted rather than crashing
            self.completed = {}

    def is_done(self, media_id: str) -> bool:
        with self._lock:
            return media_id in self.completed

    def mark_done(
        self,
        media_id: str,
        files: list[str],
        method: str,
        relpaths: list[str] | None = None,
    ) -> None:
        with self._lock:
            entry: dict[str, Any] = {
                "files": files,
                "method": method,
                "downloaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            if relpaths is not None:
                entry["relpaths"] = relpaths
            self.completed[media_id] = entry
            self._save_unlocked()

    def claimed_relpaths(self) -> set[str]:
        """Return relative paths (e.g. '2025-09/GX010001.MP4') already claimed by completed items."""
        claimed: set[str] = set()
        with self._lock:
            for entry in self.completed.values():
                if not isinstance(entry, dict):
                    continue
                relpaths = entry.get("relpaths")
                if isinstance(relpaths, list):
                    for rp in relpaths:
                        if isinstance(rp, str) and rp:
                            claimed.add(rp)
                    continue
                files = entry.get("files")
                if isinstance(files, list):
                    for fpath in files:
                        if not isinstance(fpath, str) or not fpath:
                            continue
                        p = Path(fpath)
                        if p.parent.name and re.match(r"^(\d{4}-\d{2}|undated)$", p.parent.name):
                            claimed.add(f"{p.parent.name}/{p.name}")
                        elif p.name:
                            claimed.add(p.name)
        return claimed

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"version": 1, "completed": self.completed}, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)


class StagingBudget:
    """Thread-safe local disk budget capping staged + in-flight download bytes."""

    def __init__(self, staging_dir: Path, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive.")
        self.staging_dir = staging_dir
        self.max_bytes = int(max_bytes)
        self._cond = threading.Condition()
        self._in_flight: dict[str, int] = {}
        self._closed = False

    def _non_temp_disk_bytes(self) -> int:
        if not self.staging_dir.exists():
            return 0
        total = 0
        for root, _, filenames in os.walk(self.staging_dir):
            for name in filenames:
                if name.endswith(".part") or name.endswith(".zip"):
                    continue
                try:
                    total += os.stat(os.path.join(root, name)).st_size
                except OSError:
                    pass
        return total

    def current_usage_bytes(self) -> int:
        with self._cond:
            return self._non_temp_disk_bytes() + sum(self._in_flight.values())

    def acquire(
        self,
        media_id: str,
        expected_bytes: int,
        stop_event: threading.Event | None = None,
        has_pending_drain: Any = None,
    ) -> bool:
        need = max(1, int(expected_bytes))
        with self._cond:
            while True:
                if self._closed or (stop_event is not None and stop_event.is_set()):
                    return False
                used = self._non_temp_disk_bytes() + sum(self._in_flight.values())
                no_drain_active = (
                    not self._in_flight
                    and (
                        used == 0
                        or (has_pending_drain is not None and not has_pending_drain())
                    )
                )
                if no_drain_active or (used + need <= self.max_bytes):
                    self._in_flight[media_id] = need
                    return True
                self._cond.wait(timeout=1.0)

    def release_in_flight(self, media_id: str) -> None:
        with self._cond:
            self._in_flight.pop(media_id, None)
            self._cond.notify_all()

    def notify_freed(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


def ensure_dbus_session_env() -> None:
    """Ensure XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS are populated for GVFS/GIO."""
    if not hasattr(os, "getuid"):
        return
    uid = os.getuid()
    default_runtime = f"/run/user/{uid}"
    if "XDG_RUNTIME_DIR" not in os.environ and os.path.isdir(default_runtime):
        os.environ["XDG_RUNTIME_DIR"] = default_runtime
    runtime = os.environ.get("XDG_RUNTIME_DIR", default_runtime)
    default_bus = f"{runtime}/bus"
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ and os.path.exists(default_bus):
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={default_bus}"


class GioDestinationMover:
    """Moves staged local files to a GIO/GVFS destination (e.g. Google Drive)
    with remote size verification before deleting local copies."""

    def __init__(
        self,
        dest_spec: str,
        ledger: StateLedger,
        retries: int = 3,
    ) -> None:
        ensure_dbus_session_env()
        from gi.repository import GLib, Gio  # type: ignore

        self._Gio = Gio
        self._GLib = GLib
        self.dest_spec = dest_spec
        self.retries = max(1, int(retries))
        if "://" in dest_spec:
            self.root_gfile = Gio.File.new_for_uri(dest_spec)
        else:
            self.root_gfile = Gio.File.new_for_path(str(Path(dest_spec)))

        self._lock = threading.Lock()
        self._dir_cache: dict[str, Any] = {}
        self._remote_entries: dict[str, dict[str, tuple[str, int]]] = {}
        self._claimed_relpaths: set[str] = ledger.claimed_relpaths()

    def validate(self) -> dict[str, Any]:
        """Verify destination exists, is a directory, and is writable."""
        Gio = self._Gio
        GLib = self._GLib
        try:
            info = self.root_gfile.query_info(
                "standard::type,standard::display-name,access::can-write",
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
        except GLib.Error as exc:
            raise RuntimeError(
                f"Destination '{self.dest_spec}' is unavailable or unmounted: {exc.message}"
            ) from exc

        if info.get_file_type() != Gio.FileType.DIRECTORY:
            raise RuntimeError(f"Destination '{self.dest_spec}' is not a directory.")
        if info.has_attribute("access::can-write") and not info.get_attribute_boolean("access::can-write"):
            raise RuntimeError(f"Destination '{self.dest_spec}' is not writable.")

        free_bytes: int | None = None
        try:
            fs_info = self.root_gfile.query_filesystem_info("filesystem::free", None)
            if fs_info.has_attribute("filesystem::free"):
                free_bytes = int(fs_info.get_attribute_uint64("filesystem::free"))
        except GLib.Error:
            free_bytes = None

        return {
            "uri": self.root_gfile.get_uri(),
            "display_name": info.get_display_name(),
            "free_bytes": free_bytes,
        }

    def _enumerate_dir(self, dir_gfile: Any) -> dict[str, tuple[str, int, Any]]:
        Gio = self._Gio
        entries: dict[str, tuple[str, int, Any]] = {}
        enum = dir_gfile.enumerate_children(
            "standard::name,standard::display-name,standard::size,standard::type",
            Gio.FileQueryInfoFlags.NONE,
            None,
        )
        try:
            for info in enum:
                display_name = info.get_display_name()
                std_name = info.get_name()
                size = int(info.get_size()) if info.has_attribute("standard::size") else 0
                ftype = info.get_file_type()
                entries[display_name] = (std_name, size, ftype)
        finally:
            enum.close(None)
        return entries

    def _ensure_subdir(self, subdir: str) -> Any:
        Gio = self._Gio
        GLib = self._GLib
        if subdir in self._dir_cache:
            return self._dir_cache[subdir]

        if not subdir:
            entries = self._enumerate_dir(self.root_gfile)
            self._remote_entries[""] = {
                dn: (sn, sz)
                for dn, (sn, sz, ft) in entries.items()
                if ft != Gio.FileType.DIRECTORY
            }
            self._dir_cache[""] = self.root_gfile
            return self.root_gfile

        root_entries = self._enumerate_dir(self.root_gfile)
        std_name: str | None = None
        if subdir in root_entries and root_entries[subdir][2] == Gio.FileType.DIRECTORY:
            std_name = root_entries[subdir][0]
        else:
            candidate = self.root_gfile.get_child_for_display_name(subdir)
            try:
                candidate.make_directory(None)
            except GLib.Error as exc:
                if not exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.EXISTS):
                    raise
            refreshed = self._enumerate_dir(self.root_gfile)
            if subdir in refreshed and refreshed[subdir][2] == Gio.FileType.DIRECTORY:
                std_name = refreshed[subdir][0]
            else:
                cinfo = candidate.query_info("standard::name", Gio.FileQueryInfoFlags.NONE, None)
                std_name = cinfo.get_name()

        dir_gfile = self.root_gfile.get_child(std_name)
        sub_entries = self._enumerate_dir(dir_gfile)
        self._remote_entries[subdir] = {
            dn: (sn, sz)
            for dn, (sn, sz, ft) in sub_entries.items()
            if ft != Gio.FileType.DIRECTORY
        }
        self._dir_cache[subdir] = dir_gfile
        return dir_gfile

    def _choose_remote_name(
        self,
        subdir: str,
        desired_name: str,
        media_id: str,
        local_size: int,
    ) -> tuple[str, str | None, bool]:
        """Return (final_display_name, existing_std_name_or_None, already_uploaded_exact)."""
        entries = self._remote_entries.get(subdir, {})
        stem = Path(desired_name).stem
        suffix = Path(desired_name).suffix
        id_tag = f"_{media_id[:8]}"

        candidates = [desired_name, f"{stem}{id_tag}{suffix}"]
        counter = 2
        while True:
            for candidate in candidates:
                rel_key = f"{subdir}/{candidate}" if subdir else candidate
                if rel_key in self._claimed_relpaths:
                    continue
                if candidate in entries:
                    std_name, remote_size = entries[candidate]
                    if remote_size == local_size and local_size > 0:
                        return candidate, std_name, True
                    if remote_size == 0 or id_tag in Path(candidate).stem:
                        return candidate, std_name, False
                    continue
                return candidate, None, False
            candidates = [f"{stem}{id_tag}_{counter}{suffix}"]
            counter += 1

    def _copy_to_remote(
        self,
        local_path: Path,
        remote_gfile: Any,
        display_label: str,
        local_size: int,
        position: int | None = None,
    ) -> None:
        Gio = self._Gio
        local_gf = Gio.File.new_for_path(str(local_path))
        flags = (
            Gio.FileCopyFlags.OVERWRITE
            | Gio.FileCopyFlags.TARGET_DEFAULT_PERMS
            | Gio.FileCopyFlags.TARGET_DEFAULT_MODIFIED_TIME
        )
        last_bytes = [0]
        with tqdm(
            total=local_size,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=f"[gdrive] {display_label}"[:36],
            leave=False,
            position=position,
        ) as pbar:
            def _progress(current_num_bytes: int, _total_num_bytes: int, *_user_data: Any) -> None:
                delta = current_num_bytes - last_bytes[0]
                if delta > 0:
                    pbar.update(delta)
                    last_bytes[0] = current_num_bytes

            local_gf.copy(remote_gfile, flags, None, _progress, None)

    def _verify_remote_file(
        self,
        remote_dir: Any,
        remote_gfile: Any,
        final_name: str,
        expected_size: int,
    ) -> tuple[str, int]:
        Gio = self._Gio
        GLib = self._GLib
        try:
            info = remote_gfile.query_info(
                "standard::name,standard::display-name,standard::size",
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
            size = int(info.get_size()) if info.has_attribute("standard::size") else -1
            if size == expected_size:
                return info.get_name(), size
        except GLib.Error:
            pass

        entries = self._enumerate_dir(remote_dir)
        if final_name in entries:
            std_name, size, _ = entries[final_name]
            return std_name, size
        return final_name, -1

    def move_item(
        self,
        item: MediaItem,
        local_files: list[Path],
        base_out: Path,
        flat: bool,
        position: int | None = None,
    ) -> tuple[list[str], list[str]]:
        """Upload each staged file, verify exact remote size, then remove local copy."""
        remote_uris: list[str] = []
        relpaths: list[str] = []
        base_resolved = base_out.resolve()

        with self._lock:
            for local_path in local_files:
                if not local_path.exists():
                    raise RuntimeError(f"Staged file missing before upload: {local_path}")
                local_size = local_path.stat().st_size
                if local_size <= 0:
                    raise RuntimeError(f"Refusing to upload empty file: {local_path}")

                if flat or local_path.parent.resolve() == base_resolved:
                    subdir = ""
                else:
                    subdir = local_path.parent.name

                last_err: Exception | None = None
                for attempt in range(1, self.retries + 1):
                    try:
                        remote_dir = self._ensure_subdir(subdir)
                        final_name, existing_std_name, already_exact = self._choose_remote_name(
                            subdir, local_path.name, item.id, local_size
                        )
                        remote_gf = (
                            remote_dir.get_child(existing_std_name)
                            if existing_std_name
                            else remote_dir.get_child_for_display_name(final_name)
                        )
                        if not already_exact:
                            self._copy_to_remote(
                                local_path, remote_gf, final_name, local_size, position=position
                            )

                        verified_std_name, verified_size = self._verify_remote_file(
                            remote_dir, remote_gf, final_name, local_size
                        )
                        if verified_size != local_size:
                            raise RuntimeError(
                                f"Remote size mismatch for {final_name}: "
                                f"expected {local_size}, got {verified_size}"
                            )

                        rel_key = f"{subdir}/{final_name}" if subdir else final_name
                        self._remote_entries.setdefault(subdir, {})[final_name] = (
                            verified_std_name,
                            verified_size,
                        )
                        self._claimed_relpaths.add(rel_key)
                        verified_gf = remote_dir.get_child(verified_std_name)

                        local_path.unlink()
                        if local_path.parent.resolve() != base_resolved:
                            try:
                                local_path.parent.rmdir()
                            except OSError:
                                pass

                        remote_uris.append(verified_gf.get_uri())
                        relpaths.append(rel_key)
                        last_err = None
                        break
                    except Exception as exc:
                        last_err = exc
                        self._dir_cache.pop(subdir, None)
                        self._remote_entries.pop(subdir, None)
                        if attempt < self.retries:
                            time.sleep(min(2**attempt, 10))

                if last_err is not None:
                    raise RuntimeError(
                        f"Failed uploading {local_path.name} after {self.retries} attempt(s): {last_err}"
                    ) from last_err

        return remote_uris, relpaths


DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API_BASE = "https://www.googleapis.com/upload/drive/v3"
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
DEFAULT_DRIVE_CHUNK_SIZE = 32 * 1024 * 1024  # 32 MiB (multiple of 256 KiB)


def parse_gdrive_destination(dest_spec: str) -> tuple[str, str | None] | None:
    """Extract (folder_id, account_hint) from GVFS Google Drive paths or URIs.

    Supports:
      - /run/user/<uid>/gvfs/google-drive:host=<host>,user=<user>/<ids...>/<folder_id>
      - google-drive://<user>@<host>/<ids...>/<folder_id>
      - gdrive://<folder_id> or gdrive://<user>@<host>/<folder_id>
    Returns None for non-Google-Drive paths.
    """
    spec = dest_spec.strip().rstrip("/")
    if not spec:
        return None

    gvfs_match = re.search(
        r"/gvfs/google-drive:host=([^,/]+),user=([^/]+)/(.+)$", spec
    )
    if gvfs_match:
        host, user, rest = gvfs_match.groups()
        folder_id = PurePosixPath(rest).name
        if folder_id:
            return folder_id, f"{user}@{host}"

    uri_match = re.match(r"^google-drive://([^/]+)/(.+)$", spec)
    if uri_match:
        authority, rest = uri_match.groups()
        folder_id = PurePosixPath(rest).name
        if folder_id:
            return folder_id, authority or None

    gdrive_match = re.match(r"^gdrive://(.+)$", spec)
    if gdrive_match:
        rest = gdrive_match.group(1).strip("/")
        if not rest:
            return None
        if "/" in rest:
            first, tail = rest.split("/", 1)
            folder_id = PurePosixPath(tail).name
            account_hint = first if "@" in first else None
            return (folder_id, account_hint) if folder_id else None
        return rest, None

    return None


class GoaTokenProvider:
    """Thread-safe auto-refreshing Google OAuth2 token provider via GNOME Online Accounts D-Bus."""

    def __init__(self, account_hint: str | None = None) -> None:
        self.account_hint = account_hint.lower() if account_hint else None
        self._lock = threading.Lock()
        self._obj_path: str | None = None
        self._account_email: str | None = account_hint
        self._token: str | None = None
        self._expires_at: float = 0.0

    @property
    def account_email(self) -> str | None:
        return self._account_email

    def _discover_account_unlocked(self) -> str:
        ensure_dbus_session_env()
        from gi.repository import GLib, Gio  # type: ignore

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        mgr = bus.call_sync(
            "org.gnome.OnlineAccounts",
            "/org/gnome/OnlineAccounts",
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
            None,
            GLib.VariantType.new("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        objects = mgr.unpack()[0]
        matches: list[tuple[str, str]] = []
        for obj_path, ifaces in objects.items():
            acct = ifaces.get("org.gnome.OnlineAccounts.Account", {})
            if (
                acct.get("ProviderType") == "google"
                and "org.gnome.OnlineAccounts.OAuth2Based" in ifaces
            ):
                ident = str(
                    acct.get("PresentationIdentity") or acct.get("Identity") or ""
                )
                matches.append((obj_path, ident))

        if not matches:
            raise RuntimeError(
                "No Google account found in GNOME Online Accounts (org.gnome.OnlineAccounts)."
            )

        if self.account_hint:
            for obj_path, ident in matches:
                if ident.lower() == self.account_hint:
                    self._obj_path = obj_path
                    self._account_email = ident
                    return obj_path

        self._obj_path, self._account_email = matches[0]
        return self._obj_path

    def get_token(self, force_refresh: bool = False) -> str:
        env_tok = os.environ.get("GOOGLE_DRIVE_ACCESS_TOKEN", "").strip()
        if env_tok:
            return env_tok

        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._token and now < self._expires_at - 300:
                return self._token

            ensure_dbus_session_env()
            from gi.repository import GLib, Gio  # type: ignore

            obj_path = self._obj_path or self._discover_account_unlocked()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            res = bus.call_sync(
                "org.gnome.OnlineAccounts",
                obj_path,
                "org.gnome.OnlineAccounts.OAuth2Based",
                "GetAccessToken",
                None,
                GLib.VariantType.new("(si)"),
                Gio.DBusCallFlags.NONE,
                15000,
                None,
            )
            token, expires_in = res.unpack()
            self._token = str(token)
            self._expires_at = time.monotonic() + max(60, int(expires_in))
            return self._token


class GoogleDriveApiMover:
    """Direct Google Drive REST API v3 resumable chunked uploader.

    Streams files in constant-memory 32 MiB chunks directly to Google Drive,
    supporting multi-GB files (including >4 GiB) and parallel upload workers
    without gvfsd-google's in-memory buffer bottleneck.
    """

    def __init__(
        self,
        root_folder_id: str,
        ledger: StateLedger,
        token_provider: Any,
        retries: int = 3,
        chunk_size: int = DEFAULT_DRIVE_CHUNK_SIZE,
        timeout: int = 300,
    ) -> None:
        self.root_folder_id = root_folder_id
        self.token_provider = token_provider
        self.retries = max(1, int(retries))
        self.chunk_size = max(1, int(chunk_size))
        self.timeout = timeout

        self._tls = threading.local()
        self._meta_lock = threading.Lock()
        self._dir_cache: dict[str, str] = {"": root_folder_id}
        self._remote_entries: dict[str, dict[str, tuple[str, int]]] = {}
        self._claimed_relpaths: set[str] = ledger.claimed_relpaths()
        self._in_flight_relpaths: set[str] = set()

    def _session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            self._tls.session = sess
        return sess

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int | tuple[int, int] = 60,
    ) -> requests.Response:
        last_err: Exception | None = None
        for attempt in range(1, 5):
            token = self.token_provider.get_token(force_refresh=(attempt > 1))
            req_headers = {"Authorization": f"Bearer {token}"}
            if headers:
                req_headers.update(headers)
            try:
                resp = self._session().request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=req_headers,
                    timeout=timeout,
                )
                if resp.status_code == 401 and attempt < 4:
                    self.token_provider.get_token(force_refresh=True)
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(min(2**attempt, 20))
                    continue
                if resp.status_code == 403 and attempt < 4:
                    body_lower = (resp.text or "").lower()
                    if "ratelimit" in body_lower or "userratelimit" in body_lower:
                        time.sleep(min(2**attempt, 20))
                        continue
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                last_err = exc
                if attempt < 4:
                    time.sleep(min(2**attempt, 20))
                    continue
                raise
        raise RuntimeError(f"Google Drive API request failed: {last_err}")

    def validate(self) -> dict[str, Any]:
        resp = self._api_request(
            "GET",
            f"{DRIVE_API_BASE}/files/{self.root_folder_id}",
            params={
                "fields": "id,name,mimeType,trashed",
                "supportsAllDrives": "true",
            },
        )
        data = resp.json()
        if data.get("trashed"):
            raise RuntimeError(f"Google Drive folder '{self.root_folder_id}' is in trash.")
        if data.get("mimeType") != DRIVE_FOLDER_MIME:
            raise RuntimeError(f"Google Drive destination '{self.root_folder_id}' is not a folder.")

        free_bytes: int | None = None
        try:
            qresp = self._api_request(
                "GET",
                f"{DRIVE_API_BASE}/about",
                params={"fields": "storageQuota"},
            )
            quota = qresp.json().get("storageQuota") or {}
            if quota.get("limit") and quota.get("usage") is not None:
                free_bytes = max(0, int(quota["limit"]) - int(quota["usage"]))
        except Exception:
            free_bytes = None

        return {
            "uri": f"gdrive://{self.root_folder_id}",
            "display_name": str(data.get("name") or self.root_folder_id),
            "free_bytes": free_bytes,
        }

    def _list_folder(self, folder_id: str) -> dict[str, tuple[str, int, str]]:
        entries: dict[str, tuple[str, int, str]] = {}
        page_token: str | None = None
        safe_id = folder_id.replace("\\", "\\\\").replace("'", "\\'")
        while True:
            params: dict[str, Any] = {
                "q": f"'{safe_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,size)",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self._api_request("GET", f"{DRIVE_API_BASE}/files", params=params)
            payload = resp.json()
            for f in payload.get("files") or []:
                name = str(f.get("name") or "")
                fid = str(f.get("id") or "")
                if not name or not fid:
                    continue
                size = int(f.get("size") or 0)
                mime = str(f.get("mimeType") or "")
                entries[name] = (fid, size, mime)
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return entries

    def _ensure_subdir_unlocked(self, subdir: str) -> str:
        if subdir in self._dir_cache and subdir in self._remote_entries:
            return self._dir_cache[subdir]

        if not subdir:
            root_entries = self._list_folder(self.root_folder_id)
            self._remote_entries[""] = {
                name: (fid, sz)
                for name, (fid, sz, mime) in root_entries.items()
                if mime != DRIVE_FOLDER_MIME
            }
            self._dir_cache[""] = self.root_folder_id
            return self.root_folder_id

        root_entries = self._list_folder(self.root_folder_id)
        if subdir in root_entries and root_entries[subdir][2] == DRIVE_FOLDER_MIME:
            folder_id = root_entries[subdir][0]
        else:
            resp = self._api_request(
                "POST",
                f"{DRIVE_API_BASE}/files",
                params={"supportsAllDrives": "true", "fields": "id,name"},
                json_body={
                    "name": subdir,
                    "mimeType": DRIVE_FOLDER_MIME,
                    "parents": [self.root_folder_id],
                },
            )
            folder_id = str(resp.json()["id"])

        sub_entries = self._list_folder(folder_id)
        self._remote_entries[subdir] = {
            name: (fid, sz)
            for name, (fid, sz, mime) in sub_entries.items()
            if mime != DRIVE_FOLDER_MIME
        }
        self._dir_cache[subdir] = folder_id
        return folder_id

    def _reserve_target(
        self,
        subdir: str,
        desired_name: str,
        media_id: str,
        local_size: int,
    ) -> tuple[str, str, str | None, bool, str]:
        with self._meta_lock:
            folder_id = self._ensure_subdir_unlocked(subdir)
            entries = self._remote_entries.get(subdir, {})
            stem = Path(desired_name).stem
            suffix = Path(desired_name).suffix
            id_tag = f"_{media_id[:8]}"

            candidates = [desired_name, f"{stem}{id_tag}{suffix}"]
            counter = 2
            while True:
                for candidate in candidates:
                    rel_key = f"{subdir}/{candidate}" if subdir else candidate
                    if rel_key in self._claimed_relpaths or rel_key in self._in_flight_relpaths:
                        continue
                    if candidate in entries:
                        file_id, remote_size = entries[candidate]
                        if remote_size == local_size and local_size > 0:
                            self._in_flight_relpaths.add(rel_key)
                            return folder_id, candidate, file_id, True, rel_key
                        if remote_size == 0 or id_tag in Path(candidate).stem:
                            self._in_flight_relpaths.add(rel_key)
                            return folder_id, candidate, file_id, False, rel_key
                        continue
                    self._in_flight_relpaths.add(rel_key)
                    return folder_id, candidate, None, False, rel_key
                candidates = [f"{stem}{id_tag}_{counter}{suffix}"]
                counter += 1

    def _verify_file_by_id(self, file_id: str) -> tuple[str, int]:
        resp = self._api_request(
            "GET",
            f"{DRIVE_API_BASE}/files/{file_id}",
            params={"fields": "id,name,size,trashed", "supportsAllDrives": "true"},
        )
        data = resp.json()
        if data.get("trashed"):
            return file_id, -1
        return str(data.get("id") or file_id), int(data.get("size") or -1)

    def _probe_resumable_offset(
        self,
        session_uri: str,
        local_size: int,
    ) -> tuple[int, dict[str, Any] | None]:
        """Query Google Drive for the last committed byte on a resumable upload session."""
        resp = self._session().request(
            "PUT",
            session_uri,
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{local_size}",
            },
            timeout=(30, 60),
        )
        if resp.status_code in (200, 201):
            return local_size, resp.json()
        if resp.status_code == 308:
            range_hdr = resp.headers.get("Range") or resp.headers.get("range")
            if range_hdr and "-" in range_hdr:
                return int(range_hdr.rsplit("-", 1)[1]) + 1, None
            return 0, None
        resp.raise_for_status()
        return 0, None

    def _upload_resumable(
        self,
        local_path: Path,
        parent_folder_id: str,
        final_name: str,
        existing_file_id: str | None,
        local_size: int,
        item: MediaItem,
        position: int | None = None,
    ) -> tuple[str, int]:
        mime_type, _ = mimetypes.guess_type(final_name)
        content_type = mime_type or "application/octet-stream"

        metadata: dict[str, Any] = {"name": final_name}
        if item.captured_dt is not None:
            metadata["modifiedTime"] = (
                item.captured_dt.astimezone(dt.timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        init_headers = {
            "X-Upload-Content-Type": content_type,
            "X-Upload-Content-Length": str(local_size),
            "Content-Type": "application/json; charset=UTF-8",
        }
        init_params = {
            "uploadType": "resumable",
            "supportsAllDrives": "true",
            "fields": "id,name,size",
        }
        if existing_file_id:
            init_resp = self._api_request(
                "PATCH",
                f"{DRIVE_UPLOAD_API_BASE}/files/{existing_file_id}",
                params=init_params,
                json_body=metadata,
                headers=init_headers,
            )
        else:
            metadata["parents"] = [parent_folder_id]
            init_resp = self._api_request(
                "POST",
                f"{DRIVE_UPLOAD_API_BASE}/files",
                params=init_params,
                json_body=metadata,
                headers=init_headers,
            )

        session_uri = init_resp.headers.get("Location") or init_resp.headers.get("location")
        if not session_uri:
            raise RuntimeError(f"Google Drive did not return resumable upload Location for {final_name}")

        sess = self._session()
        offset = 0
        final_json: dict[str, Any] | None = None

        with open(local_path, "rb") as fh, tqdm(
            total=local_size,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=f"[gdrive] {final_name}"[:36],
            leave=False,
            position=position,
        ) as pbar:
            while offset < local_size:
                fh.seek(offset)
                chunk = fh.read(self.chunk_size)
                if not chunk:
                    raise RuntimeError(f"Unexpected EOF reading {local_path} at offset {offset}")
                chunk_len = len(chunk)
                end_byte = offset + chunk_len - 1
                chunk_headers = {
                    "Content-Length": str(chunk_len),
                    "Content-Range": f"bytes {offset}-{end_byte}/{local_size}",
                }

                chunk_ok = False
                last_chunk_err: Exception | None = None
                for chunk_attempt in range(1, 6):
                    try:
                        resp = sess.request(
                            "PUT",
                            session_uri,
                            data=chunk,
                            headers=chunk_headers,
                            timeout=(30, self.timeout),
                        )
                        if resp.status_code in (200, 201):
                            final_json = resp.json()
                            pbar.update(local_size - offset)
                            offset = local_size
                            chunk_ok = True
                            break
                        if resp.status_code == 308:
                            range_hdr = resp.headers.get("Range") or resp.headers.get("range")
                            if range_hdr and "-" in range_hdr:
                                new_offset = int(range_hdr.rsplit("-", 1)[1]) + 1
                            else:
                                new_offset = offset + chunk_len
                            delta = new_offset - offset
                            if delta > 0:
                                pbar.update(delta)
                            offset = new_offset
                            chunk_ok = True
                            break
                        if resp.status_code in (429, 500, 502, 503, 504):
                            raise requests.HTTPError(
                                f"Transient upload HTTP {resp.status_code}", response=resp
                            )
                        resp.raise_for_status()
                    except (requests.RequestException, OSError) as exc:
                        last_chunk_err = exc
                        if chunk_attempt >= 5:
                            break
                        time.sleep(min(2**chunk_attempt, 20))
                        # Probe server for exact committed byte offset before resending
                        try:
                            probed_offset, probed_json = self._probe_resumable_offset(
                                session_uri, local_size
                            )
                            if probed_json is not None:
                                final_json = probed_json
                                pbar.update(max(0, local_size - offset))
                                offset = local_size
                                chunk_ok = True
                                break
                            if probed_offset != offset:
                                delta = probed_offset - offset
                                if delta > 0:
                                    pbar.update(delta)
                                offset = probed_offset
                                # Re-read chunk from the server-confirmed offset
                                chunk_ok = True
                                break
                        except Exception:
                            pass

                if not chunk_ok:
                    raise RuntimeError(
                        f"Chunk upload failed at offset {offset}/{local_size}: {last_chunk_err}"
                    )

        if not final_json or not final_json.get("id"):
            raise RuntimeError(f"Upload finished for {final_name} without file metadata.")

        file_id = str(final_json["id"])
        raw_size = final_json.get("size")
        if raw_size is not None:
            return file_id, int(raw_size)
        return self._verify_file_by_id(file_id)

    def move_item(
        self,
        item: MediaItem,
        local_files: list[Path],
        base_out: Path,
        flat: bool,
        position: int | None = None,
    ) -> tuple[list[str], list[str]]:
        remote_uris: list[str] = []
        relpaths: list[str] = []
        base_resolved = base_out.resolve()

        for local_path in local_files:
            if not local_path.exists():
                raise RuntimeError(f"Staged file missing before upload: {local_path}")
            local_size = local_path.stat().st_size
            if local_size <= 0:
                raise RuntimeError(f"Refusing to upload empty file: {local_path}")

            if flat or local_path.parent.resolve() == base_resolved:
                subdir = ""
            else:
                subdir = local_path.parent.name

            last_err: Exception | None = None
            for attempt in range(1, self.retries + 1):
                rel_key: str | None = None
                try:
                    folder_id, final_name, existing_file_id, already_exact, rel_key = (
                        self._reserve_target(subdir, local_path.name, item.id, local_size)
                    )
                    if already_exact and existing_file_id:
                        verified_id, verified_size = self._verify_file_by_id(existing_file_id)
                    else:
                        verified_id, verified_size = self._upload_resumable(
                            local_path,
                            folder_id,
                            final_name,
                            existing_file_id,
                            local_size,
                            item,
                            position=position,
                        )

                    if verified_size != local_size:
                        raise RuntimeError(
                            f"Remote size mismatch for {final_name}: "
                            f"expected {local_size}, got {verified_size}"
                        )

                    with self._meta_lock:
                        self._remote_entries.setdefault(subdir, {})[final_name] = (
                            verified_id,
                            verified_size,
                        )
                        self._in_flight_relpaths.discard(rel_key)
                        self._claimed_relpaths.add(rel_key)

                    local_path.unlink()
                    if local_path.parent.resolve() != base_resolved:
                        try:
                            local_path.parent.rmdir()
                        except OSError:
                            pass

                    remote_uris.append(f"gdrive://{self.root_folder_id}/{rel_key}?id={verified_id}")
                    relpaths.append(rel_key)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    with self._meta_lock:
                        if rel_key is not None:
                            self._in_flight_relpaths.discard(rel_key)
                        if attempt < self.retries:
                            self._dir_cache.pop(subdir, None)
                            self._remote_entries.pop(subdir, None)
                    if attempt < self.retries:
                        time.sleep(min(2**attempt, 10))

            if last_err is not None:
                raise RuntimeError(
                    f"Failed uploading {local_path.name} after {self.retries} attempt(s): {last_err}"
                ) from last_err

        return remote_uris, relpaths


def create_destination_mover(
    dest_spec: str,
    ledger: StateLedger,
    retries: int = 3,
) -> GoogleDriveApiMover | GioDestinationMover:
    """Create the best offload mover: direct Google Drive API v3 for Google Drive
    destinations, or GIO mover for local/other GVFS destinations."""
    parsed = parse_gdrive_destination(dest_spec)
    if parsed is not None:
        folder_id, account_hint = parsed
        provider = GoaTokenProvider(account_hint=account_hint)
        return GoogleDriveApiMover(
            root_folder_id=folder_id,
            ledger=ledger,
            token_provider=provider,
            retries=retries,
        )
    return GioDestinationMover(dest_spec, ledger=ledger, retries=retries)


def load_config(config_path: Path | None) -> dict[str, Any]:
    """Load optional JSON config defaults (e.g. move_to, max_staging_gb)."""
    if not config_path or not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_move_settings(
    args: argparse.Namespace,
    cfg: dict[str, Any],
) -> tuple[str | None, float]:
    """Combine CLI flags and config.json into (move_to, max_staging_gb)."""
    if getattr(args, "no_move", False):
        move_to = None
    elif getattr(args, "move_to", None) is not None:
        move_to = str(args.move_to).strip() or None
    else:
        raw_cfg_move = cfg.get("move_to")
        move_to = str(raw_cfg_move).strip() if raw_cfg_move else None

    if getattr(args, "max_staging_gb", None) is not None:
        max_gb = float(args.max_staging_gb)
    else:
        max_gb = float(cfg.get("max_staging_gb", 24.0))

    if max_gb <= 0:
        raise ValueError("--max-staging-gb must be greater than 0.")
    return move_to, max_gb


def append_log(
    log_file: Path | None,
    level: str,
    message: str,
    lock: threading.Lock | None = None,
) -> None:
    if not log_file:
        return
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {level}: {message}\n"
    if lock is not None:
        with lock:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(line)
    else:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line)


class GoProCloudClient:
    """HTTP client for GoPro Cloud's media API."""

    def __init__(self, creds: AuthCredentials, timeout: int = 60) -> None:
        self.creds = creds
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(self._build_headers())
        self.session.cookies.set("gp_access_token", creds.access_token)
        if creds.user_id:
            self.session.cookies.set("gp_user_id", creds.user_id)

    def _build_headers(self) -> dict[str, str]:
        return {
            "Accept": ACCEPT_HEADER,
            "Authorization": f"Bearer {self.creds.access_token}",
            "User-Agent": USER_AGENT,
        }

    def validate(self) -> dict[str, Any]:
        resp = self.session.get(f"{API_HOST}/media/user", timeout=self.timeout)
        if resp.status_code in (401, 403):
            raise AuthExpiredError(
                f"GoPro rejected your auth token (HTTP {resp.status_code}). "
                "Log in to gopro.com and copy a fresh 'gp_access_token'."
            )
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError:
            return {}

    def list_media(self, per_page: int = 100, max_pages: int | None = None) -> list[MediaItem]:
        items: list[MediaItem] = []
        seen_ids: set[str] = set()
        page = 1
        total_pages = 1
        fields = FULL_SEARCH_FIELDS

        while page <= total_pages:
            if max_pages is not None and page > max_pages:
                break

            params = {"per_page": per_page, "page": page, "fields": fields}
            resp = self.session.get(
                f"{API_HOST}/media/search", params=params, timeout=self.timeout
            )
            if resp.status_code in (401, 403):
                raise AuthExpiredError(
                    f"GoPro auth expired while listing page {page} (HTTP {resp.status_code})."
                )
            if resp.status_code != 200 and fields == FULL_SEARCH_FIELDS:
                fields = FALLBACK_SEARCH_FIELDS
                continue
            resp.raise_for_status()

            payload = resp.json()
            pages_info = payload.get("_pages") or {}
            total_pages = int(pages_info.get("total_pages") or 1)
            raw_media = (payload.get("_embedded") or {}).get("media") or []

            for entry in raw_media:
                mid = str(entry.get("id") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                fname = (
                    entry.get("filename")
                    or entry.get("content_title")
                    or f"gopro_{mid}"
                )
                ext = str(entry.get("file_extension") or "").strip()
                items.append(
                    MediaItem(
                        id=mid,
                        filename=sanitize_filename(str(fname), mid, ext),
                        media_type=str(entry.get("type") or ""),
                        file_extension=ext,
                        file_size=int(entry.get("file_size") or 0),
                        captured_at=str(entry.get("captured_at") or ""),
                        created_at=str(entry.get("created_at") or ""),
                        raw=entry,
                    )
                )

            print(
                f"\rScanning library: page {page}/{total_pages} ({len(items)} items found)...",
                end="",
                flush=True,
            )
            page += 1

        print()
        return items

    def list_deleted_media(self, per_page: int = 100) -> list[dict[str, Any]]:
        """List all items currently in GoPro Cloud's Recently Deleted (/media/deleted)."""
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        page = 1
        total_pages = 1

        while page <= total_pages:
            resp = self.session.get(
                f"{API_HOST}/media/deleted",
                params={"per_page": per_page, "page": page, "fields": "id,filename,type"},
                timeout=self.timeout,
            )
            if resp.status_code in (401, 403):
                raise AuthExpiredError(
                    f"GoPro auth expired while listing Recently Deleted (HTTP {resp.status_code})."
                )
            resp.raise_for_status()
            payload = resp.json()
            pages_info = payload.get("_pages") or {}
            total_pages = int(pages_info.get("total_pages") or 0)
            raw_deleted = (
                payload.get("deleted_media")
                or (payload.get("_embedded") or {}).get("media")
                or []
            )
            for entry in raw_deleted:
                mid = str(entry.get("id") or "").strip()
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    items.append(entry)
            if not raw_deleted or total_pages == 0:
                break
            page += 1

        return items

    def delete_media_batch(
        self,
        media_ids: list[str],
        permanent: bool = False,
        retries: int = 3,
    ) -> None:
        """Delete a batch of GoPro Cloud media IDs (soft-delete or permanent trash purge)."""
        if not media_ids:
            return
        params: dict[str, str] = {"ids": ",".join(media_ids)}
        if permanent:
            params["permanent"] = "true"

        last_err: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = self.session.delete(
                    f"{API_HOST}/media",
                    params=params,
                    timeout=self.timeout,
                )
                if resp.status_code in (401, 403):
                    raise AuthExpiredError(
                        f"GoPro auth expired during delete (HTTP {resp.status_code})."
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(min(2**attempt, 15))
                    continue
                if resp.status_code == 404:
                    # Already deleted
                    return
                resp.raise_for_status()
                return
            except AuthExpiredError:
                raise
            except requests.RequestException as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(min(2**attempt, 15))
                    continue
                raise
        if last_err is not None:
            raise last_err

    def get_direct_download_urls(self, item: MediaItem) -> list[tuple[str, str]]:
        """Query /media/{id}/download and return [(url, suggested_filename), ...]."""
        resp = self.session.get(
            f"{API_HOST}/media/{item.id}/download", timeout=self.timeout
        )
        if resp.status_code in (401, 403):
            raise AuthExpiredError(f"Auth expired (HTTP {resp.status_code}).")
        if resp.status_code != 200:
            return []

        try:
            payload = resp.json()
        except ValueError:
            return []

        return extract_source_urls(payload, item)

    def stream_file(
        self,
        url: str,
        dest: Path,
        desc: str = "",
        use_auth: bool = False,
        position: int | None = None,
    ) -> Path:
        """Stream a file to dest via a .part temp file with HTTP Range resume."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest.with_name(dest.name + ".part")
        existing = part_path.stat().st_size if part_path.exists() else 0

        headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"

        getter = self.session.get if use_auth else requests.get
        with getter(url, headers=headers, stream=True, timeout=self.timeout) as resp:
            if resp.status_code in (401, 403):
                raise AuthExpiredError(f"Download unauthorized (HTTP {resp.status_code}).")
            if resp.status_code == 416:
                # Already complete on disk
                if part_path.exists():
                    part_path.replace(dest)
                return dest
            resp.raise_for_status()

            if resp.status_code == 206:
                mode = "ab"
                initial = existing
                remaining = int(resp.headers.get("Content-Length") or 0)
                total = initial + remaining if remaining else None
            else:
                mode = "wb"
                initial = 0
                cl = int(resp.headers.get("Content-Length") or 0)
                total = cl if cl else None

            with open(part_path, mode) as fh, tqdm(
                total=total,
                initial=initial,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                desc=desc[:36],
                leave=False,
                position=position,
            ) as pbar:
                for chunk in resp.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
                        pbar.update(len(chunk))

        part_path.replace(dest)
        return dest

    def download_via_zip(self, item: MediaItem, dest_dir: Path, position: int | None = None) -> list[Path]:
        """Fallback: download a single media item via /media/x/zip/source and extract it."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = f"{API_HOST}/media/x/zip/source"
        params = {"ids": item.id}

        fd, tmp_name = tempfile.mkstemp(prefix=f"gopro_{item.id}_", suffix=".zip", dir=str(dest_dir))
        os.close(fd)
        tmp_zip = Path(tmp_name)

        try:
            with self.session.get(url, params=params, stream=True, timeout=self.timeout) as resp:
                if resp.status_code in (401, 403):
                    raise AuthExpiredError(f"Auth expired during ZIP download (HTTP {resp.status_code}).")
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0) or None

                with open(tmp_zip, "wb") as fh, tqdm(
                    total=total,
                    unit="B",
                    unit_scale=True,
                    unit_divisor=1024,
                    desc=f"[zip] {item.filename}"[:36],
                    leave=False,
                    position=position,
                ) as pbar:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            fh.write(chunk)
                            pbar.update(len(chunk))

            extracted: list[Path] = []
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    safe_name = sanitize_filename(info.filename, item.id, item.file_extension)
                    target = resolve_collision(dest_dir / safe_name, item.id)
                    with zf.open(info, "r") as src, open(target, "wb") as dst:
                        while True:
                            buf = src.read(1024 * 256)
                            if not buf:
                                break
                            dst.write(buf)
                    apply_timestamp(target, item)
                    extracted.append(target)

            if not extracted:
                raise RuntimeError(f"ZIP archive for {item.id} contained no files.")
            return extracted
        finally:
            if tmp_zip.exists():
                tmp_zip.unlink(missing_ok=True)


def extract_source_urls(payload: dict[str, Any], item: MediaItem) -> list[tuple[str, str]]:
    """Parse GoPro's /media/{id}/download JSON into [(url, filename), ...].

    Prefers true original source streams in `_embedded.variations` (`source`,
    `baked_source`, or `*_source`) over `_embedded.files` (which often points
    to lower-resolution `high_res_proxy_mp4` streams for videos).
    """
    embedded = payload.get("_embedded")
    if not isinstance(embedded, dict):
        return []

    stem = Path(item.filename).stem if item.filename else f"gopro_{item.id}"

    def _infer_suffix(entry: dict[str, Any], url: str) -> str:
        vtype = str(entry.get("type") or "").strip().lower().lstrip(".")
        url_suffix = Path(url.split("?", 1)[0]).suffix
        existing_suffix = Path(item.filename).suffix

        # GoPro MultiClipEdit items report file_extension='json' while baked_source is mp4
        if existing_suffix.lower() == ".json":
            if vtype and vtype != "json":
                return f".{vtype}"
            if url_suffix and url_suffix.lower() != ".json":
                return url_suffix

        if existing_suffix:
            return existing_suffix
        if item.normalized_extension and item.normalized_extension != "json":
            return f".{item.normalized_extension}"
        if vtype:
            return f".{vtype}"
        if url_suffix:
            return url_suffix
        return ".mp4" if item.is_video else ""

    def _format_entries(entries: list[dict[str, Any]]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        total = len(entries)
        for idx, entry in enumerate(entries, start=1):
            url = entry.get("url")
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            suffix = _infer_suffix(entry, url)
            if total == 1:
                fname = f"{stem}{suffix}"
            else:
                part_num = entry.get("item_number") or idx
                fname = f"{stem}_part{part_num}{suffix}"
            fallback_ext = "" if suffix else item.file_extension
            out.append((url, sanitize_filename(fname, item.id, fallback_ext)))
        return out

    # 1. Prefer original source variations over _embedded.files (which often hold 1080p proxies)
    variations = embedded.get("variations")
    if isinstance(variations, list) and variations:
        valid_vars = [
            v
            for v in variations
            if isinstance(v, dict)
            and v.get("available") is not False
            and isinstance(v.get("url"), str)
            and str(v.get("url")).startswith("http")
        ]
        tiers = [
            [v for v in valid_vars if str(v.get("label") or "").lower() == "source"],
            [v for v in valid_vars if str(v.get("label") or "").lower() == "baked_source"],
            [
                v
                for v in valid_vars
                if str(v.get("label") or "").lower().endswith("_source")
                and "proxy" not in str(v.get("label") or "").lower()
            ],
        ]
        for tier in tiers:
            if tier:
                results = _format_entries(tier)
                if results:
                    return results

    # 2. Fallback to _embedded.files only when URLs are non-proxy originals
    files = embedded.get("files")
    if isinstance(files, list) and files:
        non_proxy_files = [
            f
            for f in files
            if isinstance(f, dict)
            and f.get("available") is not False
            and isinstance(f.get("url"), str)
            and str(f.get("url")).startswith("http")
            and "proxy" not in str(f.get("url")).split("?", 1)[0].lower()
        ]
        if non_proxy_files:
            results = _format_entries(non_proxy_files)
            if results:
                return results

    return []


def filter_media(items: list[MediaItem], media_filter: str) -> list[MediaItem]:
    if media_filter == "all":
        return list(items)
    if media_filter == "videos":
        return [m for m in items if m.is_video]
    if media_filter == "photos":
        return [m for m in items if m.is_photo]
    raise ValueError(f"Unknown media filter: {media_filter}")


def target_directory(base_out: Path, item: MediaItem, flat: bool) -> Path:
    if flat:
        return base_out
    captured = item.captured_dt
    if captured:
        return base_out / f"{captured.year:04d}-{captured.month:02d}"
    return base_out / "undated"


def resolve_collision(path: Path, media_id: str) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    candidate = path.with_name(f"{stem}_{media_id[:8]}{suffix}")
    counter = 2
    while candidate.exists():
        candidate = path.with_name(f"{stem}_{media_id[:8]}_{counter}{suffix}")
        counter += 1
    return candidate


def apply_timestamp(path: Path, item: MediaItem) -> None:
    captured = item.captured_dt
    if not captured:
        return
    ts = captured.timestamp()
    try:
        os.utime(path, (ts, ts))
    except OSError:
        pass


def download_one_item(
    client: GoProCloudClient,
    item: MediaItem,
    base_out: Path,
    flat: bool,
    retries: int = 3,
    position: int | None = None,
    reuse_staged: bool = False,
) -> tuple[list[Path], str]:
    """Download a single media item with retries (direct CDN first, ZIP fallback)."""
    dest_dir = target_directory(base_out, item, flat)
    last_err: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            direct_urls = client.get_direct_download_urls(item)
            if direct_urls:
                if (
                    reuse_staged
                    and len(direct_urls) == 1
                    and item.file_size > 0
                ):
                    existing = dest_dir / direct_urls[0][1]
                    if existing.exists() and existing.stat().st_size == item.file_size:
                        return [existing], "staged-local"

                saved: list[Path] = []
                for url, fname in direct_urls:
                    dest = resolve_collision(dest_dir / fname, item.id)
                    client.stream_file(url, dest, desc=fname, use_auth=False, position=position)
                    apply_timestamp(dest, item)
                    saved.append(dest)
                return saved, "direct"

            # No direct source URL returned -> use ZIP source endpoint
            saved = client.download_via_zip(item, dest_dir, position=position)
            return saved, "zip"

        except AuthExpiredError:
            raise
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(min(2**attempt, 10))

    raise RuntimeError(f"Failed after {retries} attempts: {last_err}")


def default_workdir() -> Path:
    """Resolve default data directory (token.txt, config.json, state.json, downloads/).

    Uses the repository directory when run directly from a source checkout,
    or the current working directory when installed into site-packages.
    """
    script_dir = Path(__file__).resolve().parent
    if "site-packages" in script_dir.parts or "dist-packages" in script_dir.parts:
        return Path.cwd()
    return script_dir


def build_parser() -> argparse.ArgumentParser:
    workdir = default_workdir()
    invoked = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    prog = "gopro-dl" if invoked == "gopro-dl" else "gopro-siphon"
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Siphon your GoPro Cloud library at full 4K/5K source quality "
            "(bypasses the 25-file web limit, with bounded staging + Google Drive offload)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=["download", "list", "purge"],
        default="download",
        help="Action to run: 'download' (default), 'list' (dry-run inventory), or 'purge' (delete archived cloud media).",
    )
    parser.add_argument(
        "--type",
        dest="media_type",
        choices=["videos", "photos", "all"],
        default=None,
        help="Which media types to include (default: videos for download/list, all for purge).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=workdir / "downloads",
        help=f"Output/staging folder for downloaded files (default: {workdir / 'downloads'}).",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Save all files directly in --out instead of YYYY-MM subfolders.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=2,
        help="Number of concurrent downloads (default: 2, max recommended: 4).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Retries per file on transient errors (default: 3).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional cap on number of items to download (useful for testing).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="GoPro gp_access_token (or full Cookie header). Also reads GOPRO_AUTH_TOKEN or token.txt.",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=workdir / "token.txt",
        help=f"Path to a file containing your token/cookie (default: {workdir / 'token.txt'}).",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=workdir / "state.json",
        help=f"Resume ledger file (default: {workdir / 'state.json'}).",
    )
    parser.add_argument(
        "--move-to",
        "--gdrive-dest",
        dest="move_to",
        default=None,
        help="Destination path or GIO/gdrive URI (e.g. gdrive://<FOLDER_ID> or GVFS path) to offload staged files into.",
    )
    parser.add_argument(
        "--no-move",
        action="store_true",
        help="Keep downloaded files in --out even if config.json defines move_to.",
    )
    parser.add_argument(
        "--max-staging-gb",
        type=float,
        default=None,
        help="Max local staging size in GB (1 GB = 1e9 bytes, default: 24.0) when --move-to is active.",
    )
    parser.add_argument(
        "--upload-workers",
        type=int,
        default=None,
        help="Concurrent offload upload workers (default: 2 for Google Drive API, 1 for GIO/local).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=workdir / "config.json",
        help=f"Optional JSON config for default move_to/max_staging_gb (default: {workdir / 'config.json'}).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=workdir / "download.log",
        help=f"Log file for clean per-item completion status (default: {workdir / 'download.log'}).",
    )
    parser.add_argument(
        "--permanent",
        action="store_true",
        help="(purge only) Also permanently empty Recently Deleted so zero items remain on GoPro servers.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="(purge only) Confirm cloud deletion without an interactive prompt.",
    )
    parser.add_argument(
        "--include-unverified",
        action="store_true",
        help="(purge only) Allow deleting active cloud items even if not recorded in state.json.",
    )
    parser.add_argument(
        "--delete-batch-size",
        type=int,
        default=25,
        help="(purge only) Number of media IDs per DELETE API request (default: 25).",
    )
    return parser


def _chunked(seq: list[str], size: int) -> list[list[str]]:
    step = max(1, int(size))
    return [seq[i : i + step] for i in range(0, len(seq), step)]


def run_purge(
    args: argparse.Namespace,
    client: GoProCloudClient,
    ledger: StateLedger,
    all_items: list[MediaItem],
    media_type: str,
) -> int:
    """Safely delete verified archived items from GoPro Cloud (and optionally permanently purge trash)."""
    target_active = filter_media(all_items, media_type)
    unverified = [m for m in target_active if not ledger.is_done(m.id)]
    if unverified and not args.include_unverified:
        sample = ", ".join(m.filename for m in unverified[:5])
        print(
            f"Refusing to purge: {len(unverified)} active item(s) are NOT recorded as archived "
            f"in {args.state_file} (e.g. {sample}).\n"
            "Run a download first, or pass --include-unverified to override.",
            file=sys.stderr,
        )
        return 1

    initial_trashed: list[dict[str, Any]] = []
    if args.permanent:
        initial_trashed = client.list_deleted_media()

    if not target_active and not initial_trashed:
        print("GoPro Cloud is already empty (0 active items, 0 trashed items).")
        return 0

    mode_desc = (
        "PERMANENTLY DELETE (active library + Recently Deleted trash)"
        if args.permanent
        else "move to Recently Deleted (60-day trash)"
    )
    print(
        f"\nReady to {mode_desc}:\n"
        f"  Active items to delete : {len(target_active)} (all verified in state.json: {not unverified})\n"
        + (f"  Existing trashed items : {len(initial_trashed)}\n" if args.permanent else "")
    )

    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "Refusing to delete in non-interactive mode without --yes.",
                file=sys.stderr,
            )
            return 1
        confirm = input("Type DELETE to confirm wiping these items from GoPro Cloud: ").strip()
        if confirm != "DELETE":
            print("Aborted — nothing deleted.")
            return 1

    batch_size = max(1, min(int(args.delete_batch_size), 100))
    active_ids = [m.id for m in target_active]
    append_log(
        args.log_file,
        "PURGE_START",
        f"Purging {len(active_ids)} active + {len(initial_trashed)} trashed items (permanent={args.permanent})",
    )

    # Stage 1: Move active items to Recently Deleted
    if active_ids:
        batches = _chunked(active_ids, batch_size)
        with tqdm(total=len(active_ids), unit="item", desc="Deleting active") as pbar:
            for batch in batches:
                client.delete_media_batch(batch, permanent=False, retries=args.retries)
                pbar.update(len(batch))

    # Stage 2: Permanently purge all deleted items from Recently Deleted
    if args.permanent:
        seen_perm: set[str] = set()
        perm_ids: list[str] = []
        for mid in active_ids + [str(d.get("id") or "") for d in initial_trashed]:
            if mid and mid not in seen_perm:
                seen_perm.add(mid)
                perm_ids.append(mid)

        if perm_ids:
            batches = _chunked(perm_ids, batch_size)
            with tqdm(total=len(perm_ids), unit="item", desc="Purging trash  ") as pbar:
                for batch in batches:
                    client.delete_media_batch(batch, permanent=True, retries=args.retries)
                    pbar.update(len(batch))

        # Settle & sweep any stragglers that finished indexing asynchronously
        for _ in range(4):
            time.sleep(2.0)
            leftover_active = [
                m.id
                for m in filter_media(client.list_media(), media_type)
                if args.include_unverified or ledger.is_done(m.id)
            ]
            leftover_trash = [
                str(d.get("id") or "")
                for d in client.list_deleted_media()
                if d.get("id")
            ]
            if not leftover_active and not leftover_trash:
                break
            if leftover_active:
                for batch in _chunked(leftover_active, batch_size):
                    client.delete_media_batch(batch, permanent=False, retries=args.retries)
            sweep_perm = list(dict.fromkeys(leftover_active + leftover_trash))
            if sweep_perm:
                for batch in _chunked(sweep_perm, batch_size):
                    client.delete_media_batch(batch, permanent=True, retries=args.retries)

    done_msg = (
        f"Purge complete: {len(active_ids)} active items deleted"
        + (f", Recently Deleted permanently emptied." if args.permanent else " (moved to Recently Deleted).")
    )
    print(f"\n{done_msg}")
    append_log(args.log_file, "PURGE_DONE", done_msg)
    return 0


def find_prestaged_file(item: MediaItem, base_out: Path, flat: bool) -> Path | None:
    """Return local staged file path if item is already completely downloaded on disk."""
    if item.file_size <= 0 or not item.filename:
        return None
    candidate = target_directory(base_out, item, flat) / item.filename
    try:
        if candidate.exists() and candidate.stat().st_size == item.file_size:
            return candidate
    except OSError:
        return None
    return None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    try:
        move_to, max_staging_gb = resolve_move_settings(args, cfg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        creds = load_credentials(
            token_arg=args.token,
            token_file=args.token_file,
            interactive=sys.stdin.isatty(),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    ledger = StateLedger(args.state_file)
    mover: GoogleDriveApiMover | GioDestinationMover | None = None
    if move_to and args.action == "download":
        try:
            mover = create_destination_mover(move_to, ledger=ledger, retries=args.retries)
            dest_meta = mover.validate()
        except Exception as exc:
            print(f"Destination error: {exc}", file=sys.stderr)
            return 1
        free_str = (
            f" ({format_bytes(dest_meta['free_bytes'])} free)"
            if dest_meta.get("free_bytes") is not None
            else ""
        )
        backend_label = (
            "Google Drive API v3 (32 MiB resumable chunks)"
            if isinstance(mover, GoogleDriveApiMover)
            else "GIO"
        )
        print(
            f"Offload destination: {dest_meta['display_name']} -> {dest_meta['uri']}{free_str} [{backend_label}]\n"
            f"Local staging cap: {max_staging_gb:.2f} GB ({format_bytes(int(max_staging_gb * 1_000_000_000))}) in {args.out}"
        )

    client = GoProCloudClient(creds)

    try:
        print("Validating GoPro Cloud session...")
        client.validate()
        print("Session valid.")
        all_items = client.list_media()
    except AuthExpiredError as exc:
        print(f"Auth error: {exc}", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        return 1

    media_type = args.media_type or ("all" if args.action == "purge" else "videos")

    if args.action == "purge":
        try:
            return run_purge(args, client, ledger, all_items, media_type)
        except AuthExpiredError as exc:
            print(f"Auth error: {exc}", file=sys.stderr)
            return 2
        except requests.RequestException as exc:
            print(f"Network error during purge: {exc}", file=sys.stderr)
            return 1

    filtered = filter_media(all_items, media_type)
    pending = [item for item in filtered if not ledger.is_done(item.id)]
    total_bytes = sum(item.file_size for item in pending)

    video_count = sum(1 for m in all_items if m.is_video)
    photo_count = sum(1 for m in all_items if m.is_photo)
    print(
        f"\nLibrary summary: {len(all_items)} total "
        f"({video_count} videos, {photo_count} photos)"
    )
    print(
        f"Selected (--type {media_type}): {len(filtered)} items | "
        f"Already downloaded: {len(filtered) - len(pending)} | "
        f"Remaining: {len(pending)}"
        + (f" (~{format_bytes(total_bytes)})" if total_bytes else "")
    )

    if args.action == "list":
        for item in pending[:50]:
            dt_label = item.captured_dt.strftime("%Y-%m-%d") if item.captured_dt else "undated   "
            size_label = format_bytes(item.file_size) if item.file_size else "?"
            print(f"  {dt_label}  {item.media_type or '-':14s}  {size_label:>10s}  {item.filename}  ({item.id})")
        if len(pending) > 50:
            print(f"  ... and {len(pending) - 50} more.")
        return 0

    if not pending:
        print("\nEverything selected is already downloaded.")
        return 0

    if mover is not None:
        # Flush already-staged local files first so restarts never stall near max_staging_gb
        pending.sort(
            key=lambda m: 0 if find_prestaged_file(m, args.out, args.flat) is not None else 1
        )

    if args.limit is not None:
        pending = pending[: args.limit]
        print(f"Limiting this run to {len(pending)} items (--limit {args.limit}).")

    args.out.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(args.workers, 8))
    log_lock = threading.Lock()
    append_log(
        args.log_file,
        "START",
        f"Downloading {len(pending)} items (workers={workers}, move_to={move_to or 'local-only'}, max_staging_gb={max_staging_gb})",
        log_lock,
    )

    succeeded = 0
    failed: list[tuple[MediaItem, str]] = []
    auth_expired = False

    if mover is not None:
        default_uploaders = 2 if isinstance(mover, GoogleDriveApiMover) else 1
        num_uploaders = max(
            1,
            min(
                args.upload_workers if args.upload_workers is not None else default_uploaders,
                6,
            ),
        )
        print(
            f"\nDownloading {len(pending)} items via local staging {args.out} "
            f"(cap {max_staging_gb:.2f} GB, {workers} download worker(s) + {num_uploaders} offload worker(s))...\n"
        )
        budget = StagingBudget(args.out, max_bytes=int(max_staging_gb * 1_000_000_000))
        upload_queue: queue.Queue[tuple[MediaItem, list[Path], str] | None] = queue.Queue()
        stop_event = threading.Event()
        state_lock = threading.Lock()
        done_count = [0]
        pending_uploads = [0]
        consecutive_upload_errors = [0]

        def uploader_loop(up_idx: int) -> None:
            nonlocal succeeded
            while True:
                entry = upload_queue.get()
                if entry is None:
                    upload_queue.task_done()
                    break
                item, saved_paths, dl_method = entry
                try:
                    remote_uris, relpaths = mover.move_item(
                        item, saved_paths, args.out, args.flat, position=workers + up_idx
                    )
                    ledger.mark_done(
                        item.id,
                        remote_uris,
                        f"{dl_method}+gdrive",
                        relpaths=relpaths,
                    )
                    with state_lock:
                        succeeded += 1
                        done_count[0] += 1
                        consecutive_upload_errors[0] = 0
                        cur_done = done_count[0]
                    msg = f"[{cur_done}/{len(pending)}] OK ({dl_method}->gdrive): {', '.join(relpaths)}"
                    tqdm.write(msg)
                    append_log(args.log_file, "OK", msg, log_lock)
                except Exception as exc:
                    with state_lock:
                        done_count[0] += 1
                        cur_done = done_count[0]
                        failed.append((item, f"upload failed: {exc}"))
                        consecutive_upload_errors[0] += 1
                        too_many = consecutive_upload_errors[0] >= 3
                    msg = f"[{cur_done}/{len(pending)}] FAILED upload {item.filename} ({item.id}): {exc}"
                    tqdm.write(msg)
                    append_log(args.log_file, "FAILED", msg, log_lock)
                    if too_many:
                        abort_msg = "Stopping downloads after 3 consecutive Google Drive upload failures."
                        tqdm.write(abort_msg)
                        append_log(args.log_file, "ERROR", abort_msg, log_lock)
                        stop_event.set()
                        budget.close()
                finally:
                    with state_lock:
                        pending_uploads[0] = max(0, pending_uploads[0] - 1)
                    budget.notify_freed()
                    upload_queue.task_done()

        uploader_threads = [
            threading.Thread(target=uploader_loop, args=(up_idx,), daemon=False)
            for up_idx in range(num_uploaders)
        ]
        for ut in uploader_threads:
            ut.start()

        def download_worker(slot_idx: int, item: MediaItem) -> None:
            nonlocal auth_expired
            if stop_event.is_set():
                return
            prestaged = find_prestaged_file(item, args.out, args.flat)
            if prestaged is not None:
                with state_lock:
                    pending_uploads[0] += 1
                upload_queue.put((item, [prestaged], "staged-local"))
                return

            expected = max(item.file_size, 256 * 1024 * 1024)
            if not budget.acquire(
                item.id,
                expected,
                stop_event=stop_event,
                has_pending_drain=lambda: pending_uploads[0] > 0,
            ):
                return
            try:
                saved, dl_method = download_one_item(
                    client,
                    item,
                    args.out,
                    args.flat,
                    retries=args.retries,
                    position=slot_idx % workers,
                    reuse_staged=True,
                )
            except AuthExpiredError as exc:
                with state_lock:
                    if not auth_expired:
                        auth_expired = True
                        tqdm.write(f"\nAuth expired: {exc} (draining staged uploads before exit...)")
                        append_log(args.log_file, "AUTH_EXPIRED", str(exc), log_lock)
                stop_event.set()
                budget.close()
                return
            except Exception as exc:
                with state_lock:
                    done_count[0] += 1
                    cur_done = done_count[0]
                    failed.append((item, str(exc)))
                msg = f"[{cur_done}/{len(pending)}] FAILED download {item.filename} ({item.id}): {exc}"
                tqdm.write(msg)
                append_log(args.log_file, "FAILED", msg, log_lock)
                return
            finally:
                budget.release_in_flight(item.id)

            with state_lock:
                pending_uploads[0] += 1
            upload_queue.put((item, saved, dl_method))

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(download_worker, idx, item)
                    for idx, item in enumerate(pending)
                ]
                for future in concurrent.futures.as_completed(futures):
                    future.result()
        except KeyboardInterrupt:
            tqdm.write("\nInterrupted — finishing any queued Google Drive uploads...")
            append_log(args.log_file, "INTERRUPTED", "KeyboardInterrupt received; draining uploads", log_lock)
            stop_event.set()
            budget.close()
        finally:
            for _ in range(num_uploaders):
                upload_queue.put(None)
            for ut in uploader_threads:
                ut.join()
    else:
        print(f"\nDownloading {len(pending)} items to {args.out} ({workers} worker(s))...\n")
        if workers == 1:
            for idx, item in enumerate(pending, start=1):
                try:
                    saved, method = download_one_item(
                        client, item, args.out, args.flat, retries=args.retries, position=0
                    )
                    ledger.mark_done(item.id, [str(p) for p in saved], method)
                    succeeded += 1
                    msg = f"[{idx}/{len(pending)}] OK ({method}): {', '.join(p.name for p in saved)}"
                    print(msg)
                    append_log(args.log_file, "OK", msg, log_lock)
                except AuthExpiredError as exc:
                    auth_expired = True
                    print(f"\nAuth expired: {exc}", file=sys.stderr)
                    append_log(args.log_file, "AUTH_EXPIRED", str(exc), log_lock)
                    break
                except Exception as exc:
                    failed.append((item, str(exc)))
                    msg = f"[{idx}/{len(pending)}] FAILED {item.filename} ({item.id}): {exc}"
                    print(msg, file=sys.stderr)
                    append_log(args.log_file, "FAILED", msg, log_lock)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(
                        download_one_item,
                        client,
                        item,
                        args.out,
                        args.flat,
                        args.retries,
                        idx % workers,
                    ): item
                    for idx, item in enumerate(pending)
                }
                done_count_local = 0
                for future in concurrent.futures.as_completed(future_map):
                    item = future_map[future]
                    done_count_local += 1
                    try:
                        saved, method = future.result()
                        ledger.mark_done(item.id, [str(p) for p in saved], method)
                        succeeded += 1
                        msg = (
                            f"[{done_count_local}/{len(pending)}] OK ({method}): "
                            f"{', '.join(p.name for p in saved)}"
                        )
                        tqdm.write(msg)
                        append_log(args.log_file, "OK", msg, log_lock)
                    except AuthExpiredError as exc:
                        auth_expired = True
                        tqdm.write(f"\nAuth expired: {exc}")
                        append_log(args.log_file, "AUTH_EXPIRED", str(exc), log_lock)
                        for f in future_map:
                            f.cancel()
                        break
                    except Exception as exc:
                        failed.append((item, str(exc)))
                        msg = (
                            f"[{done_count_local}/{len(pending)}] FAILED "
                            f"{item.filename} ({item.id}): {exc}"
                        )
                        tqdm.write(msg)
                        append_log(args.log_file, "FAILED", msg, log_lock)

    summary_msg = f"Done: {succeeded} downloaded, {len(failed)} failed."
    print(f"\n{summary_msg}")
    append_log(args.log_file, "DONE", summary_msg, log_lock)
    if auth_expired:
        print(
            "Your GoPro session token expired mid-run. Update token.txt with a fresh "
            "gp_access_token and re-run — already-downloaded files will be skipped automatically."
        )
        return 2
    if failed:
        print("Re-run the same command to retry failed items.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
