#!/opt/hf-venv/bin/python3
"""Sync FreshRSS data, extensions, and optional overlays with a private Hugging Face Dataset."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from huggingface_hub import HfApi, snapshot_download

DEFAULT_FRESHRSS_DIR = "/var/www/FreshRSS"
DEFAULT_SYNC_INTERVAL = 300
DEFAULT_STATE_FILE = "/tmp/hf_last_fingerprint"
BACKUP_COUNT_FILE = Path("/tmp/hf_backup_count")
SQUASH_EVERY_N_UPLOADS = 40

IGNORED_FILENAMES = {".gitkeep", "do-install.txt"}
IGNORED_SUFFIXES = (".log", ".tmp")
SQLITE_SIDECAR_SUFFIXES = (".sqlite-wal", ".sqlite-shm", ".sqlite-journal")


def get_config() -> tuple[str, str, Path, int, Path]:
    token = os.environ.get("HF_TOKEN", "").strip()
    repo_id = os.environ.get("HF_REPO_ID", "").strip()
    freshrss_dir = Path(os.environ.get("FRESHRSS_DIR", DEFAULT_FRESHRSS_DIR))
    try:
        interval = max(10, int(os.environ.get("HF_SYNC_INTERVAL", str(DEFAULT_SYNC_INTERVAL))))
    except ValueError:
        interval = DEFAULT_SYNC_INTERVAL
    state_file = Path(os.environ.get("STATE_FILE", DEFAULT_STATE_FILE))
    return token, repo_id, freshrss_dir, interval, state_file


def ensure_private_dataset_repo(api: HfApi, repo_id: str) -> None:
    api.create_repo(repo_id=repo_id, repo_type="dataset", private=True, exist_ok=True)
    info = api.repo_info(repo_id=repo_id, repo_type="dataset")
    if not getattr(info, "private", True):
        print(
            f"⚠️ WARNING: Dataset '{repo_id}' is public! FreshRSS data contains credentials and "
            "feeds and MUST stay private. Attempting to set private=True...",
            file=sys.stderr,
            flush=True,
        )
        try:
            api.update_repo_settings(repo_id=repo_id, repo_type="dataset", private=True)
        except Exception:
            try:
                api.update_repo_visibility(repo_id=repo_id, repo_type="dataset", private=True)
            except Exception as exc:
                print(
                    f"❌ WARNING: Failed to enforce private visibility on '{repo_id}': {exc}. "
                    "Please make the dataset private manually in Hugging Face settings!",
                    file=sys.stderr,
                    flush=True,
                )


def _is_in_data_cache(rel_path: Path) -> bool:
    parts = rel_path.parts
    return len(parts) >= 2 and parts[0] == "data" and parts[1] == "cache"


def _should_ignore_for_fingerprint(rel_path: Path) -> bool:
    name = rel_path.name
    if _is_in_data_cache(rel_path):
        return True
    if name in IGNORED_FILENAMES:
        return True
    if name.endswith(IGNORED_SUFFIXES) or name.endswith(".sqlite-shm"):
        return True
    return False


def compute_fingerprint(freshrss_dir: Path) -> str:
    hasher = hashlib.sha256()
    entries: list[tuple[str, int, int]] = []

    for subdir_name in ("data", "extensions"):
        subdir = freshrss_dir / subdir_name
        if not subdir.is_dir():
            continue
        for root, dirs, files in os.walk(subdir):
            root_path = Path(root)
            rel_dir = root_path.relative_to(freshrss_dir)
            if _is_in_data_cache(rel_dir) or rel_dir == Path("data/cache"):
                dirs[:] = []
                continue
            # Prune cache directory early
            if rel_dir == Path("data") and "cache" in dirs:
                dirs.remove("cache")
            dirs.sort()

            for fname in sorted(files):
                file_path = root_path / fname
                rel_path = file_path.relative_to(freshrss_dir)
                if _should_ignore_for_fingerprint(rel_path):
                    continue
                try:
                    st = file_path.stat()
                except OSError:
                    continue
                # Include *.sqlite-wal and *.sqlite-journal mtime_ns + size so WAL writes trigger backup
                entries.append((rel_path.as_posix(), st.st_size, st.st_mtime_ns))

    entries.sort(key=lambda item: item[0])
    for rel_posix, size, mtime_ns in entries:
        hasher.update(f"{rel_posix}|{size}|{mtime_ns}\n".encode("utf-8"))
    return hasher.hexdigest()


def _should_skip_staging(rel_path: Path) -> bool:
    name = rel_path.name
    if _is_in_data_cache(rel_path):
        return True
    if name in IGNORED_FILENAMES:
        return True
    if name.endswith(IGNORED_SUFFIXES) or name.endswith(SQLITE_SIDECAR_SUFFIXES):
        return True
    return False


def _backup_sqlite_file(src_file: Path, dst_file: Path) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    if src_file.stat().st_size == 0:
        shutil.copy2(src_file, dst_file)
        return

    src_uri = f"{src_file.resolve().as_uri()}?mode=ro"
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=30)
        dst_conn = sqlite3.connect(str(dst_file))
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()


def stage_tree(src_root: Path, stage_dir: Path, include_overlay: bool = False) -> int:
    """Copy data/, extensions/, and optional overlay/ into stage_dir safely."""
    subdirs = ["data", "extensions"]
    if include_overlay:
        subdirs.append("overlay")

    copied_count = 0
    for subdir_name in subdirs:
        subdir = src_root / subdir_name
        if not subdir.is_dir():
            continue
        for root, dirs, files in os.walk(subdir):
            root_path = Path(root)
            rel_dir = root_path.relative_to(src_root)
            if subdir_name == "data":
                if _is_in_data_cache(rel_dir) or rel_dir == Path("data/cache"):
                    dirs[:] = []
                    continue
                if rel_dir == Path("data") and "cache" in dirs:
                    dirs.remove("cache")
            dirs.sort()

            for fname in sorted(files):
                src_file = root_path / fname
                rel_path = src_file.relative_to(src_root)
                if subdir_name != "overlay" and _should_skip_staging(rel_path):
                    continue
                if fname in IGNORED_FILENAMES:
                    continue

                dst_file = stage_dir / rel_path
                dst_file.parent.mkdir(parents=True, exist_ok=True)

                if src_file.suffix.lower() == ".sqlite" and subdir_name != "overlay":
                    _backup_sqlite_file(src_file, dst_file)
                else:
                    shutil.copy2(src_file, dst_file)
                copied_count += 1

    return copied_count


def _is_freshrss_initialized(freshrss_dir: Path) -> bool:
    if (freshrss_dir / "data" / "config.php").is_file():
        return True
    users_dir = freshrss_dir / "data" / "users"
    if users_dir.is_dir():
        for entry in users_dir.iterdir():
            if entry.is_dir() and entry.name != "_":
                return True
    return False


def _remove_stale_sqlite_sidecars(target_dir: Path) -> None:
    if not target_dir.is_dir():
        return
    for root, _, files in os.walk(target_dir):
        for fname in files:
            if fname.endswith(SQLITE_SIDECAR_SUFFIXES):
                try:
                    (Path(root) / fname).unlink()
                except OSError:
                    pass


def _has_real_files(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for _, _, files in os.walk(directory):
        for fname in files:
            if fname not in IGNORED_FILENAMES:
                return True
    return False


def cmd_restore() -> int:
    token, repo_id, freshrss_dir, _, state_file = get_config()
    if not token or not repo_id:
        print("ℹ️ HF_TOKEN or HF_REPO_ID not set; skipping Hugging Face sync.", flush=True)
        return 0

    api = HfApi(token=token)
    ensure_private_dataset_repo(api, repo_id)

    with tempfile.TemporaryDirectory(prefix="hf_restore_") as tmp_dir:
        tmp_restore = Path(tmp_dir)
        snapshot_download(
            repo_id=repo_id,
            repo_type="dataset",
            token=token,
            local_dir=str(tmp_restore),
        )

        overlay_src = tmp_restore / "overlay"
        if _has_real_files(overlay_src):
            print("📦 Restoring custom FreshRSS overlay files...", flush=True)
            shutil.copytree(overlay_src, freshrss_dir, dirs_exist_ok=True)

        ext_src = tmp_restore / "extensions"
        if _has_real_files(ext_src):
            print("🧩 Restoring FreshRSS extensions...", flush=True)
            shutil.copytree(ext_src, freshrss_dir / "extensions", dirs_exist_ok=True)

        data_src = tmp_restore / "data"
        if _has_real_files(data_src):
            print("💾 Restoring FreshRSS data...", flush=True)
            _remove_stale_sqlite_sidecars(freshrss_dir / "data")
            shutil.copytree(data_src, freshrss_dir / "data", dirs_exist_ok=True)

    fingerprint = compute_fingerprint(freshrss_dir)
    state_file.write_text(fingerprint, encoding="utf-8")
    print("✅ Hugging Face restore complete.", flush=True)
    return 0


def _maybe_squash_history(api: HfApi, repo_id: str) -> None:
    count = 0
    if BACKUP_COUNT_FILE.is_file():
        try:
            count = int(BACKUP_COUNT_FILE.read_text(encoding="utf-8").strip())
        except ValueError:
            count = 0
    count += 1
    try:
        BACKUP_COUNT_FILE.write_text(str(count), encoding="utf-8")
    except OSError:
        pass

    if count % SQUASH_EVERY_N_UPLOADS == 0:
        try:
            api.super_squash_history(
                repo_id=repo_id,
                repo_type="dataset",
                commit_message="Compact FreshRSS backup history",
            )
            print("🧹 Compacted Hugging Face backup history.", flush=True)
        except Exception as exc:
            print(f"⚠️ Could not compact HF history (non-fatal): {exc}", file=sys.stderr, flush=True)


def cmd_backup(force: bool = False) -> int:
    token, repo_id, freshrss_dir, _, state_file = get_config()
    if not token or not repo_id:
        print("ℹ️ HF_TOKEN or HF_REPO_ID not set; skipping Hugging Face sync.", flush=True)
        return 0

    if not _is_freshrss_initialized(freshrss_dir):
        print("ℹ️ FreshRSS is not initialized yet; skipping backup to protect existing remote data.", flush=True)
        return 0

    current_fp = compute_fingerprint(freshrss_dir)
    if not force and state_file.is_file():
        last_fp = state_file.read_text(encoding="utf-8").strip()
        if last_fp == current_fp:
            return 0

    api = HfApi(token=token)
    ensure_private_dataset_repo(api, repo_id)

    with tempfile.TemporaryDirectory(prefix="hf_backup_") as tmp_dir:
        stage_dir = Path(tmp_dir)
        copied = stage_tree(freshrss_dir, stage_dir, include_overlay=False)
        if copied == 0:
            print("ℹ️ Nothing to back up.", flush=True)
            return 0

        api.upload_folder(
            folder_path=str(stage_dir),
            repo_id=repo_id,
            repo_type="dataset",
            commit_message="Sync FreshRSS data",
        )

    state_file.write_text(current_fp, encoding="utf-8")
    print(f"☁️ Synced FreshRSS backup to '{repo_id}'.", flush=True)
    _maybe_squash_history(api, repo_id)
    return 0


def cmd_daemon() -> int:
    token, repo_id, _, interval, _ = get_config()
    if not token or not repo_id:
        print("ℹ️ HF_TOKEN or HF_REPO_ID not set; skipping Hugging Face sync.", flush=True)
        return 0

    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        print(f"🛑 Sync daemon received signal {signum}; stopping...", flush=True)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    print(f"🔄 Starting Hugging Face sync daemon (interval: {interval}s)...", flush=True)
    while not stop_requested:
        for _ in range(interval):
            if stop_requested:
                break
            time.sleep(1)
        if stop_requested:
            break
        try:
            cmd_backup(force=False)
        except Exception as exc:
            print(f"⚠️ Backup sync error (will retry): {exc}", file=sys.stderr, flush=True)

    return 0


def cmd_upload_local(source_dir_str: str) -> int:
    token, repo_id, _, _, _ = get_config()
    if not token or not repo_id:
        print(
            "❌ Error: HF_TOKEN and HF_REPO_ID environment variables are required for upload-local.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    source_dir = Path(source_dir_str).resolve()
    if not source_dir.is_dir():
        print(f"❌ Error: Source directory not found: {source_dir}", file=sys.stderr, flush=True)
        return 1

    api = HfApi(token=token)
    ensure_private_dataset_repo(api, repo_id)

    with tempfile.TemporaryDirectory(prefix="hf_upload_local_") as tmp_dir:
        stage_dir = Path(tmp_dir)
        copied = stage_tree(source_dir, stage_dir, include_overlay=True)
        if copied == 0:
            print(
                f"❌ Error: No data/, extensions/, or overlay/ files found in {source_dir}.",
                file=sys.stderr,
                flush=True,
            )
            return 1

        print(f"⬆️ Uploading {copied} staged file(s) to private dataset '{repo_id}'...", flush=True)
        api.upload_folder(
            folder_path=str(stage_dir),
            repo_id=repo_id,
            repo_type="dataset",
            commit_message="Upload local FreshRSS migration",
        )

    print(f"✅ Local FreshRSS data successfully uploaded to '{repo_id}'.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FreshRSS Hugging Face sync utility")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("restore", help="Restore FreshRSS data/extensions/overlay from Hugging Face")

    backup_parser = subparsers.add_parser("backup", help="Back up FreshRSS data/extensions to Hugging Face")
    backup_parser.add_argument("--force", action="store_true", help="Upload even if fingerprint did not change")

    subparsers.add_parser("daemon", help="Continuously watch and back up changes to Hugging Face")

    upload_parser = subparsers.add_parser("upload-local", help="Stage and upload a local migration folder")
    upload_parser.add_argument("source_dir", help="Local directory containing data/, extensions/, and/or overlay/")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "restore":
        return cmd_restore()
    if args.command == "backup":
        return cmd_backup(force=args.force)
    if args.command == "daemon":
        return cmd_daemon()
    if args.command == "upload-local":
        return cmd_upload_local(args.source_dir)
    return 1


if __name__ == "__main__":
    sys.exit(main())
