#!/usr/bin/env python3
"""
Synchronize an rclone Google Drive remote to a local NAS directory.

Configuration:
  NAS_ROOT                 Required local NAS root directory
  SYNC_STATUS_DIR          state/log directory (NAS_ROOT/.sync-status)
  GDRIVE_RCLONE_REMOTE     rclone remote name 
  SYNC_RETENTION_DAYS      deletion retention period 
  SYNC_TIMEOUT_SECONDS     Optional rclone timeout 
  """
import csv, fcntl, json, os, posixpath, re, stat, subprocess, sys, tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

def env_int(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        raise RuntimeError(name + " must be an integer")
    if parsed < 1:
        raise RuntimeError(name + " must be greater than zero")
    return parsed

REMOTE_NAME = os.environ.get("GDRIVE_RCLONE_REMOTE", "gdrive")
REMOTE = REMOTE_NAME if REMOTE_NAME.endswith(":") else REMOTE_NAME + ":"
NAS = os.environ.get("NAS_ROOT")
if NAS:
    NAS = os.path.abspath(NAS)
STATUS = os.environ.get("SYNC_STATUS_DIR")
if STATUS:
    STATUS = os.path.abspath(STATUS)
elif NAS:
    STATUS = os.path.join(NAS, ".sync-status")
BASELINE = os.path.join(STATUS, "baseline-inventory.json") if STATUS else ""
STATE = os.path.join(STATUS, "sync-state.json") if STATUS else ""
LOCK = os.path.join(STATUS, "sync.lock") if STATUS else ""
SYNC_LOG = os.path.join(STATUS, "sync.log") if STATUS else ""
ERROR_LOG = os.path.join(STATUS, "sync-errors.log") if STATUS else ""
DELETION_LOG = os.path.join(STATUS, "deletion-log.csv") if STATUS else ""
PURGE_LOG = os.path.join(STATUS, "purge-history.csv") if STATUS else ""
RETENTION_DAYS = env_int("SYNC_RETENTION_DAYS", 90)
TIMEOUT = env_int("SYNC_TIMEOUT_SECONDS", 600)

def now():
    return datetime.now(timezone.utc)

def timestamp():
    return now().isoformat()

def log(message, is_error=False):
    line = f"{timestamp()} | {'ERROR | ' if is_error else ''}{message}"
    print(line, file=sys.stderr if is_error else sys.stdout, flush=True)
    log_path = ERROR_LOG if is_error else SYNC_LOG
    if log_path:
        with open(log_path, "a") as f:
            f.write(line + "\n")
            f.flush()

def csv_log(path, headers, values):
    exists = os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(headers)
        w.writerow(values)
        f.flush()
        os.fsync(f.fileno())

def save_state(data):
    fd, temp = tempfile.mkstemp(prefix=".state-", dir=STATUS)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, STATE)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def ensure_dir(path):
    os.makedirs(path, mode=0o2770, exist_ok=True)
    if os.path.islink(path) or not os.path.isdir(path):
        raise RuntimeError("Unsafe directory: " + path)

def is_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False

def validate_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise RuntimeError("Invalid Drive ID: " + repr(value))

def safe_target(relative):
    if not isinstance(relative, str) or not relative or relative.startswith("/"):
        raise RuntimeError("Invalid destination: " + repr(relative))
    parts = relative.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise RuntimeError("Unsafe destination: " + relative)
    root = os.path.abspath(NAS)
    if os.path.islink(root) or not os.path.isdir(root):
        raise RuntimeError("NAS root missing or unsafe")
    full = os.path.abspath(os.path.join(root, *parts))
    if os.path.commonpath([root, full]) != root:
        raise RuntimeError("Destination outside NAS")
    current = root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise RuntimeError("Symlink directory: " + current)
    return full

def normalize(path):
    if not isinstance(path, str) or not path or path.startswith("/"):
        raise RuntimeError("Invalid Drive path")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise RuntimeError("Control character in Drive path")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise RuntimeError("Unsafe Drive path: " + repr(path))
    dirs = [p.rstrip() for p in parts[:-1]]
    if not parts[-1] or any(not p for p in dirs):
        raise RuntimeError("Empty normalized path component")
    return "/".join(dirs + [parts[-1]])

def id_name(filename, drive_id):
    p = Path(filename)
    return p.stem + " [" + drive_id[:10] + "]" + p.suffix

def has_id(filename, drive_id):
    return " [" + drive_id[:10] + "]" in Path(filename).stem

def deleted_path(target, drive_id):
    directory, filename = posixpath.split(target)
    p = Path(filename)
    name = p.stem + " [DELETED]" + p.suffix
    candidate = posixpath.join(directory, name)
    if os.path.lexists(safe_target(candidate)):
        name = p.stem + " [" + drive_id[:10] + "] [DELETED]" + p.suffix
        candidate = posixpath.join(directory, name)
    if os.path.lexists(safe_target(candidate)):
        raise RuntimeError("Deleted-name collision: " + candidate)
    return candidate

def download_temp(drive_id, item, destination):
    parent = os.path.dirname(destination)
    ensure_dir(parent)
    fd, temp = tempfile.mkstemp(prefix=".gdrive-", suffix=Path(destination).suffix, dir=parent)
    os.close(fd)
    os.unlink(temp)
    try:
        r = subprocess.run(
            ["rclone", "backend", "copyid", REMOTE, drive_id, temp],
            capture_output=True, text=True, timeout=TIMEOUT
        )
        if r.returncode:
            raise RuntimeError("Download failed: " + r.stderr)
        if not is_file(temp):
            raise RuntimeError("Download did not produce a regular file")
        expected = item.get("Size", -1)
        actual = os.path.getsize(temp)
        if expected is not None and expected >= 0 and actual != expected:
            raise RuntimeError(f"Size mismatch for {drive_id}: {expected} != {actual}")
        os.chmod(temp, 0o660)
        return temp, actual
    except Exception:
        if os.path.lexists(temp):
            os.unlink(temp)
        raise

def download_new(drive_id, item, destination):
    temp, size = download_temp(drive_id, item, destination)
    try:
        os.link(temp, destination)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)
    return size

def download_update(drive_id, item, destination):
    if not is_file(destination):
        raise RuntimeError("Tracked update target missing: " + destination)
    temp, size = download_temp(drive_id, item, destination)
    try:
        os.replace(temp, destination)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)
    return size

def move_file(source, destination):
    if not is_file(source):
        raise RuntimeError("Move source missing: " + source)
    if os.path.lexists(destination):
        raise RuntimeError("Destination occupied: " + destination)
    os.link(source, destination)
    os.unlink(source)

def scan_drive():
    r = subprocess.run(
        ["rclone", "lsjson", REMOTE, "--recursive", "--metadata"],
        capture_output=True, text=True, timeout=TIMEOUT
    )
    if r.returncode:
        raise RuntimeError("Drive scan failed: " + r.stderr)
    try:
        listing = json.loads(r.stdout)
    except Exception:
        raise RuntimeError("Invalid rclone JSON")
    if not isinstance(listing, list) or not listing:
        raise RuntimeError("Empty inventory rejected; deletion processing stopped")
    files, folders = {}, {}
    for item in listing:
        drive_id, path = item.get("ID"), item.get("Path")
        validate_id(drive_id)
        if not path:
            raise RuntimeError("Invalid inventory entry: " + repr(item))
        normalize(path + ("/placeholder" if item.get("IsDir") else "")) if item.get("IsDir") else normalize(path)
        target = folders if item.get("IsDir") else files
        if not item.get("ModTime") or drive_id in target:
            raise RuntimeError("Invalid or duplicate Drive inventory ID: " + str(drive_id))
        target[drive_id] = item
    if not files and not folders:
        raise RuntimeError("Empty inventory rejected; deletion processing stopped")

    dirs, file_paths, folder_paths = {}, set(), set()
    for item in files.values():
        parts = item["Path"].split("/")
        raw = normalized = ""
        for folder in parts[:-1]:
            raw = posixpath.join(raw, folder)
            normalized = posixpath.join(normalized, folder.rstrip())
            old = dirs.get(normalized)
            if old is not None and old != raw:
                raise RuntimeError("Folder normalization collision: " + old + " / " + raw)
            dirs[normalized] = raw
            folder_paths.add(normalized)
        file_paths.add(normalize(item["Path"]))
    for item in folders.values():
        p = normalize(item["Path"] + "/placeholder").rsplit("/", 1)[0]
        folder_paths.add(p)
    conflict = file_paths & folder_paths
    if conflict:
        raise RuntimeError("File/folder collision: " + sorted(conflict)[0])
    # This NAS-only directory is reserved for manual recovery copies.
    reserved = "restored items"
    drive_paths = file_paths | folder_paths
    if any(path == reserved or path.startswith(reserved + "/") for path in drive_paths):
        raise RuntimeError("Google Drive path conflicts with the NAS-only reserved directory: " + reserved)
    # Explicit folder IDs must agree with the normalized paths inferred from files.
    seen = {}
    for did, item in folders.items():
        p = "/".join(x.rstrip() for x in item["Path"].split("/"))
        if p in seen and seen[p] != did:
            raise RuntimeError("Duplicate normalized folder path: " + p)
        seen[p] = did
    return files, folders

def build_targets(current, records):
    groups = {}
    for did, item in current.items():
        path = normalize(item["Path"])
        parent, name = posixpath.split(path)
        groups.setdefault((parent, name), []).append(did)

    targets, reserved = {}, set()
    for did in sorted(current):
        if did not in records:
            continue
        item, old = current[did], records[did]
        if item["Path"] == old["source_path"]:
            target = old["target_path"]
        else:
            target = normalize(item["Path"])
            parent, name = posixpath.split(target)
            old_path = old.get("deleted_path") if old["status"] == "deleted" else old["target_path"]
            if has_id(posixpath.basename(old_path or ""), did):
                name = id_name(name, did)
            target = posixpath.join(parent, name)
        if target in reserved:
            parent, name = posixpath.split(target)
            target = posixpath.join(parent, id_name(name, did))
        if target in reserved:
            raise RuntimeError("Destination mapping collision: " + target)
        reserved.add(target)
        targets[did] = target

    for did in sorted(current):
        if did in records:
            continue
        path = normalize(current[did]["Path"])
        parent, name = posixpath.split(path)
        target = path
        if len(groups[(parent, name)]) > 1:
            target = posixpath.join(parent, id_name(name, did))
        if target in reserved or os.path.lexists(safe_target(target)):
            target = posixpath.join(parent, id_name(name, did))
        if target in reserved or os.path.lexists(safe_target(target)):
            raise RuntimeError("New-file destination collision: " + target)
        reserved.add(target)
        targets[did] = target
    return targets

def load_state():
    if os.path.exists(STATE):
        with open(STATE) as f:
            data = json.load(f)
        version = data.get("schema_version")
        if version not in (1, 2) or not isinstance(data.get("files"), dict):
            raise RuntimeError("Invalid sync state")
        for did, rec in data["files"].items():
            validate_id(did)
            if rec.get("drive_id") != did or rec.get("status") not in ("active", "deleted"):
                raise RuntimeError("Invalid state record: " + did)
            safe_target(rec["target_path"])
            if rec.get("deleted_path"):
                safe_target(rec["deleted_path"])
        if version == 1:
            data["folders"] = {}
            data["folder_tracking_initialized"] = False
            data["schema_version"] = 2
            data["migrated_from_schema"] = 1
            save_state(data)
            log("Migrated state schema 1 -> 2; existing file records and deletion timers preserved")
        if not isinstance(data.get("folders"), dict):
            raise RuntimeError("Invalid folder state")
        for did, rec in data["folders"].items():
            validate_id(did)
            if rec.get("drive_id") != did or rec.get("status") not in ("active", "deleted"):
                raise RuntimeError("Invalid folder state record: " + did)
            safe_target(rec["target_path"])
            if rec.get("deleted_path"):
                safe_target(rec["deleted_path"])
        return data

    if not os.path.isfile(BASELINE):
        raise RuntimeError("Baseline missing")
    with open(BASELINE) as f:
        baseline = json.load(f)
    if not isinstance(baseline.get("files"), list):
        raise RuntimeError("Invalid baseline")
    records = {}
    for item in baseline["files"]:
        did = item["drive_id"]
        validate_id(did)
        if did in records:
            raise RuntimeError("Duplicate baseline ID: " + did)
        if not is_file(safe_target(item["target_path"])):
            raise RuntimeError("Baseline NAS file missing: " + item["target_path"])
        records[did] = {
            "drive_id": did, "source_path": item["source_path"],
            "target_path": item["target_path"], "drive_size": item["drive_size"],
            "local_size": item["local_size"], "source_modtime": item["source_modtime"],
            "mime_type": item["mime_type"], "status": "active",
            "deleted_at": None, "deleted_path": None
        }
    data = {"schema_version": 2, "created_at": timestamp(), "files": records,
            "folders": {}, "folder_tracking_initialized": False}
    save_state(data)
    log("Initialized state from baseline")
    return data


def folder_deleted_name(path, drive_id):
    parent, name = posixpath.split(path)
    candidate = posixpath.join(parent, name + " [DELETED]")
    if os.path.lexists(safe_target(candidate)):
        candidate = posixpath.join(parent, name + " [" + drive_id[:10] + "] [DELETED]")
    if os.path.lexists(safe_target(candidate)):
        raise RuntimeError("Deleted-folder name collision: " + candidate)
    return candidate


def validate_tree_merge(source, destination):
    """Preflight the complete merge so collisions are found before any files move."""
    if not os.path.lexists(source):
        return
    if os.path.islink(source) or not os.path.isdir(source):
        raise RuntimeError("Unsafe folder restore source: " + source)
    if os.path.lexists(destination):
        if os.path.islink(destination) or not os.path.isdir(destination):
            raise RuntimeError("Folder restore destination is not a directory: " + destination)
    for name in sorted(os.listdir(source)):
        src = os.path.join(source, name)
        dst = os.path.join(destination, name)
        if os.path.islink(src):
            raise RuntimeError("Symlink blocks folder restoration: " + src)
        if os.path.isdir(src):
            if os.path.lexists(dst):
                if os.path.islink(dst) or not os.path.isdir(dst):
                    raise RuntimeError("Folder restore collision: " + dst)
                validate_tree_merge(src, dst)
        else:
            if not is_file(src):
                raise RuntimeError("Unsafe object blocks folder restoration: " + src)
            if os.path.lexists(dst):
                raise RuntimeError("Folder restore file collision: " + dst)


def merge_tree_no_overwrite(source, destination):
    """Merge a retained folder tree into an active tree without replacing anything."""
    if not os.path.lexists(source):
        ensure_dir(destination)
        return
    validate_tree_merge(source, destination)
    if os.path.lexists(destination):
        if os.path.islink(destination) or not os.path.isdir(destination):
            raise RuntimeError("Folder restore destination is not a directory: " + destination)
    else:
        ensure_dir(destination)

    for name in sorted(os.listdir(source)):
        src = os.path.join(source, name)
        dst = os.path.join(destination, name)
        if os.path.islink(src):
            raise RuntimeError("Symlink blocks folder restoration: " + src)
        if os.path.isdir(src):
            if os.path.lexists(dst):
                if os.path.islink(dst) or not os.path.isdir(dst):
                    raise RuntimeError("Folder restore collision: " + dst)
                merge_tree_no_overwrite(src, dst)
                os.rmdir(src)
            else:
                os.rename(src, dst)
        else:
            if not is_file(src):
                raise RuntimeError("Unsafe object blocks folder restoration: " + src)
            if os.path.lexists(dst):
                raise RuntimeError("Folder restore file collision: " + dst)
            os.rename(src, dst)
    os.rmdir(source)


def process_folders(current, folder_records, file_records, initialized):
    # On first schema migration, establish a folder baseline only. Never infer old deletions.
    if not initialized:
        for did, item in current.items():
            path = normalize(item["Path"] + "/placeholder").rsplit("/", 1)[0]
            folder_records[did] = {"drive_id": did, "source_path": item["Path"],
                                   "target_path": path, "status": "active",
                                   "deleted_at": None, "deleted_path": None,
                                   "parent_id": item.get("ParentID")}
            # Create empty folders too; files alone cannot recreate those.
            ensure_dir(safe_target(path))
        log("Initialized folder tracking from current Drive inventory; no folders marked deleted")
        return True

    # Restore deleted folders by stable Drive ID. Merge with an already-created
    # destination (for example, because an individual file returned first).
    for did, item in current.items():
        rec = folder_records.get(did)
        if rec and rec.get("status") == "deleted" and rec.get("deletion_root_id", did) == did:
            old = rec.get("deleted_path")
            target = normalize(item["Path"] + "/placeholder").rsplit("/", 1)[0]
            src, dst = safe_target(old), safe_target(target)
            ensure_dir(os.path.dirname(dst))
            merge_tree_no_overwrite(src, dst)

            old_prefix = old.rstrip("/") + "/"
            new_prefix = target.rstrip("/") + "/"
            old_target_root = rec["target_path"].rstrip("/")
            old_target_prefix = old_target_root + "/"

            for frec in file_records.values():
                if frec.get("deletion_root_id") != did:
                    continue
                deleted_value = frec.get("deleted_path") or ""
                target_value = frec.get("target_path") or ""
                if not target_value.startswith(old_target_prefix):
                    raise RuntimeError("File target is outside restored folder group: " + repr(target_value))
                target_suffix = target_value[len(old_target_prefix):]
                deleted_suffix = (deleted_value[len(old_prefix):]
                                  if deleted_value.startswith(old_prefix) else None)
                prior = frec.pop("folder_group_prior_status", "active")
                frec["target_path"] = new_prefix + target_suffix
                frec.pop("deletion_root_id", None)
                if prior == "active":
                    frec.update({"status": "active", "deleted_path": None, "deleted_at": None})
                else:
                    if deleted_suffix is None:
                        raise RuntimeError("Deleted file path is outside restored folder group: " + repr(deleted_value))
                    frec.update({"status": "deleted", "deleted_path": new_prefix + deleted_suffix})

            for child_id, child in folder_records.items():
                if child_id == did or child.get("deletion_root_id") != did:
                    continue
                deleted_value = child.get("deleted_path") or ""
                target_value = child.get("target_path") or ""
                if not target_value.startswith(old_target_prefix):
                    raise RuntimeError("Child folder target is outside restored folder group: " + repr(target_value))
                target_suffix = target_value[len(old_target_prefix):]
                deleted_suffix = (deleted_value[len(old_prefix):]
                                  if deleted_value.startswith(old_prefix) else None)
                prior = child.pop("folder_group_prior_status", "active")
                child["target_path"] = new_prefix + target_suffix
                child.pop("deletion_root_id", None)
                if prior == "active":
                    child.update({"status": "active", "deleted_path": None, "deleted_at": None})
                else:
                    if deleted_suffix is None:
                        raise RuntimeError("Deleted child-folder path is outside restored group: " + repr(deleted_value))
                    child.update({"status": "deleted", "deleted_path": new_prefix + deleted_suffix})

            rec.update({"source_path": item["Path"], "target_path": target,
                        "status": "active", "deleted_at": None, "deleted_path": None})
            rec.pop("deletion_root_id", None)
            rec.pop("folder_group_prior_status", None)
            log("RESTORED FOLDER: " + item["Path"])

    # Detect missing folders, processing only highest missing ancestors.
    missing = [(did, rec) for did, rec in folder_records.items()
               if did not in current and rec.get("status") == "active"]
    missing_paths = {rec["target_path"] for _, rec in missing}
    roots = [(did, rec) for did, rec in missing
             if not any(rec["target_path"].startswith(p + "/") for p in missing_paths if p != rec["target_path"])]
    for did, rec in roots:
        path = rec["target_path"]
        source = safe_target(path)
        deleted = folder_deleted_name(path, did)
        dest = safe_target(deleted)
        if os.path.lexists(source):
            if os.path.islink(source) or not os.path.isdir(source):
                raise RuntimeError("Unsafe folder deletion source: " + path)
            os.rename(source, dest)
        detected = timestamp()
        prefix = path + "/"
        deleted_prefix = deleted + "/"
        for child_id, child in folder_records.items():
            target_path = child.get("target_path") or ""
            deleted_path_value = child.get("deleted_path") or ""
            if child_id == did or target_path.startswith(prefix) or deleted_path_value.startswith(prefix):
                prior = child.get("status", "active")
                basis = deleted_path_value if prior == "deleted" and deleted_path_value.startswith(prefix) else target_path
                suffix = basis[len(prefix):] if basis.startswith(prefix) else ""
                child["folder_group_prior_status"] = prior
                child.update({"status": "deleted", "deleted_at": detected if prior == "active" else child.get("deleted_at"),
                              "deleted_path": deleted_prefix + suffix,
                              "deletion_root_id": did})
        for frec in file_records.values():
            target_path = frec.get("target_path") or ""
            deleted_path_value = frec.get("deleted_path") or ""
            if target_path.startswith(prefix) or deleted_path_value.startswith(prefix):
                prior = frec.get("status", "active")
                basis = deleted_path_value if prior == "deleted" and deleted_path_value.startswith(prefix) else target_path
                suffix = basis[len(prefix):] if basis.startswith(prefix) else ""
                frec["folder_group_prior_status"] = prior
                frec.update({"status": "deleted", "deleted_at": detected if prior == "active" else frec.get("deleted_at"),
                             "deleted_path": deleted_prefix + suffix,
                             "deletion_root_id": did})
        log("DELETED FOLDER (" + str(RETENTION_DAYS) + "-day retention): " + rec["source_path"])

    # Register new folders and ensure active directories exist.
    for did, item in current.items():
        target = normalize(item["Path"] + "/placeholder").rsplit("/", 1)[0]
        rec = folder_records.get(did)
        if rec is None:
            folder_records[did] = {"drive_id": did, "source_path": item["Path"],
                                   "target_path": target, "status": "active",
                                   "deleted_at": None, "deleted_path": None,
                                   "parent_id": item.get("ParentID")}
        elif rec.get("status") == "active":
            rec.update({"source_path": item["Path"], "target_path": target})
        ensure_dir(safe_target(target))
    return False

def restore_deleted(did, rec, item, target):
    old = rec.get("deleted_path")
    if not old:
        raise RuntimeError("Deleted record has no deleted path")
    source, destination = safe_target(old), safe_target(target)
    ensure_dir(os.path.dirname(destination))
    if os.path.lexists(destination):
        raise RuntimeError("Restore destination occupied: " + target)
    if os.path.lexists(source):
        move_file(source, destination)
        size = os.path.getsize(destination)
    else:
        size = download_new(did, item, destination)
    rec.update({"status": "active", "deleted_at": None, "deleted_path": None})
    # An individually returned file is detached from any deleted-folder group.
    # Its parent folder may return later and merge the remaining retained tree.
    rec.pop("deletion_root_id", None)
    rec.pop("folder_group_prior_status", None)
    log("RESTORED: " + item["Path"])
    return size

def process_current(current, records):
    targets = build_targets(current, records)
    failures = 0
    for did, item in current.items():
        rec = records.get(did)
        target = targets[did]
        destination = safe_target(target)
        try:
            ensure_dir(os.path.dirname(destination))
            if rec is None:
                if os.path.lexists(destination):
                    raise RuntimeError("Destination occupied: " + target)
                size = download_new(did, item, destination)
                records[did] = {
                    "drive_id": did, "source_path": item["Path"],
                    "target_path": target, "drive_size": item.get("Size", -1),
                    "local_size": size, "source_modtime": item["ModTime"],
                    "mime_type": item.get("MimeType"), "status": "active",
                    "deleted_at": None, "deleted_path": None
                }
                log("NEW FILE: " + item["Path"])
                continue

            old = safe_target(rec["target_path"])
            modified = (
                rec["source_modtime"] != item["ModTime"]
                or rec["drive_size"] != item.get("Size", -1)
                or rec["mime_type"] != item.get("MimeType")
            )

            if rec["status"] == "deleted":
                size = restore_deleted(did, rec, item, target)
                if modified:
                    size = download_update(did, item, destination)
            elif not os.path.lexists(old):
                if os.path.lexists(destination):
                    raise RuntimeError("Recovery destination occupied: " + target)
                size = download_new(did, item, destination)
                log("RECOVERED MISSING NAS FILE: " + item["Path"])
            elif modified:
                if old == destination:
                    size = download_update(did, item, destination)
                else:
                    if os.path.lexists(destination):
                        raise RuntimeError("Move destination occupied: " + target)
                    size = download_new(did, item, destination)
                    if os.path.lexists(old):
                        if not is_file(old):
                            raise RuntimeError("Old tracked file unsafe: " + old)
                        os.unlink(old)
                log("UPDATED: " + item["Path"])
            elif old != destination:
                move_file(old, destination)
                size = os.path.getsize(destination)
                log("MOVED/RENAMED: " + item["Path"])
            else:
                if not is_file(destination):
                    raise RuntimeError("Tracked NAS file unsafe: " + target)
                size = os.path.getsize(destination)

            rec.update({
                "source_path": item["Path"], "target_path": target,
                "drive_size": item.get("Size", -1), "local_size": size,
                "source_modtime": item["ModTime"], "mime_type": item.get("MimeType"),
                "status": "active", "deleted_at": None, "deleted_path": None
            })
        except Exception as e:
            log("File " + did + ": " + str(e), True)
            failures += 1
    return failures

def mark_deletions(current, records):
    for did, rec in records.items():
        if did in current or rec["status"] == "deleted":
            continue
        target = rec["target_path"]
        source = safe_target(target)
        deleted = deleted_path(target, did)
        destination = safe_target(deleted)
        if os.path.lexists(source):
            if not is_file(source):
                raise RuntimeError("Unsafe deletion source: " + target)
            move_file(source, destination)
        else:
            log("WARNING: NAS copy already missing: " + target)
        detected = timestamp()
        rec.update({"status": "deleted", "deleted_at": detected, "deleted_path": deleted})
        csv_log(DELETION_LOG,
            ["detected_at", "drive_id", "original_drive_path", "nas_deleted_path", "retention_days"],
            [detected, did, rec["source_path"], deleted, RETENTION_DAYS])
        log("DELETED: " + rec["source_path"])

def purge_expired(records, folder_records, current_files, current_folders):
    cutoff = now() - timedelta(days=RETENTION_DAYS)
    # Expired folders are purged as a group; individually restored files are outside the tree.
    expired_folders = [(did, rec) for did, rec in list(folder_records.items())
                       if rec.get("status") == "deleted" and rec.get("deleted_at")
                       and datetime.fromisoformat(rec["deleted_at"]) <= cutoff
                       and rec.get("deletion_root_id", did) == did]
    for did, rec in expired_folders:
        if did in current_folders:
            continue
        root = rec.get("deleted_path")
        full = safe_target(root) if root else None
        if full and os.path.lexists(full):
            if os.path.islink(full) or not os.path.isdir(full):
                raise RuntimeError("Unsafe folder purge target: " + root)
            # Purge only files explicitly tracked in this deletion group.
            # Any untracked object aborts the folder purge without deleting it.
            tracked = {
                os.path.abspath(safe_target(frec["deleted_path"]))
                for frec in records.values()
                if frec.get("status") == "deleted"
                and frec.get("deletion_root_id") == did
                and frec.get("deleted_path")
            }
            discovered = set()
            directories = []
            for base, dirs, files in os.walk(full, topdown=True, followlinks=False):
                if os.path.islink(base):
                    raise RuntimeError("Symlink in folder purge tree: " + base)
                directories.append(base)
                for name in list(dirs):
                    child = os.path.join(base, name)
                    if os.path.islink(child):
                        raise RuntimeError("Symlink in folder purge tree: " + child)
                for name in files:
                    child = os.path.abspath(os.path.join(base, name))
                    if os.path.islink(child) or not is_file(child):
                        raise RuntimeError("Unsafe object in folder purge tree: " + child)
                    discovered.add(child)
            untracked = discovered - tracked
            missing = tracked - discovered
            if untracked:
                raise RuntimeError("Untracked file blocks folder purge: " + sorted(untracked)[0])
            if missing:
                log("WARNING: tracked deleted file already absent during folder purge: " + sorted(missing)[0])
            for child in sorted(discovered):
                os.unlink(child)
            for directory in sorted(directories, key=lambda x: x.count(os.sep), reverse=True):
                if directory != full:
                    os.rmdir(directory)
            os.rmdir(full)
        for fid, frec in list(records.items()):
            if frec.get("status") == "deleted" and frec.get("deletion_root_id") == did:
                del records[fid]
        for child_id, child in list(folder_records.items()):
            if child_id == did or child.get("deletion_root_id") == did:
                del folder_records[child_id]
        csv_log(PURGE_LOG, ["event", "timestamp", "drive_id", "original_drive_path", "deleted_nas_path"],
                ["FOLDER_PURGED", timestamp(), did, rec["source_path"], root])
        log("PURGED FOLDER after retention: " + rec["source_path"])

    # Retain the original individual-file purge behaviour for standalone deleted files.
    for did, rec in list(records.items()):
        if rec.get("status") != "deleted" or not rec.get("deleted_at"):
            continue
        if datetime.fromisoformat(rec["deleted_at"]) > cutoff:
            continue
        # Files inside a deleted folder are handled by the folder group above.
        if rec.get("deletion_root_id") in folder_records:
            continue
        if did in current_files:
            item = current_files[did]
            target = build_targets(current_files, records)[did]
            size = restore_deleted(did, rec, item, target)
            rec.update({"source_path": item["Path"], "target_path": target,
                        "drive_size": item.get("Size", -1), "local_size": size,
                        "source_modtime": item["ModTime"], "mime_type": item.get("MimeType"),
                        "status": "active", "deleted_at": None, "deleted_path": None})
            log("PURGE CANCELLED: Drive ID returned: " + did)
            continue
        deleted = rec.get("deleted_path")
        full = safe_target(deleted) if deleted else None
        if full and os.path.lexists(full):
            if not is_file(fu(defaults to NAS_ROOT/.sync-status)ll):
                raise RuntimeError("Unsafe purge target: " + deleted)
            os.unlink(full)
        csv_log(PURGE_LOG, ["event", "timestamp", "drive_id", "original_drive_path", "deleted_nas_path"],
                ["PURGED", timestamp(), did, rec["source_path"], deleted])
        log("PURGED after retention: " + did)
        del records[did]

def main():
    if not NAS:
        raise RuntimeError("NAS_ROOT is required")
    if not STATUS:
        raise RuntimeError("SYNC_STATUS_DIR could not be determined")
    ensure_dir(STATUS)
    with open(LOCK, "w") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another sync is running; exiting")
            return 1
        state = load_state()
        records, folder_records = state["files"], state["folders"]
        log("========== SYNC STARTED ==========")
        current, current_folders = scan_drive()
        log("Drive inventory successful: " + str(len(current)) + " files, " + str(len(current_folders)) + " folders")
        first_folder_scan = not state.get("folder_tracking_initialized", False)
        process_folders(current_folders, folder_records, records, first_folder_scan)
        state["folder_tracking_initialized"] = True
        failures = process_current(current, records)
        if failures:
            save_state(state)
            log(f"{failures} file operation(s) failed; file deletion and purge skipped", True)
            return 1
        # File-level deletion applies only to files not already covered by a deleted folder.
        covered = {r.get("deleted_path", "").rstrip("/") + "/" for r in folder_records.values()
                   if r.get("status") == "deleted" and r.get("deleted_path")}
        for did, rec in list(records.items()):
            if did in current or rec.get("status") == "deleted":
                continue
            if any(rec.get("target_path", "").startswith(p) for p in covered):
                continue
            target = rec["target_path"]
            source = safe_target(target)
            deleted = deleted_path(target, did)
            destination = safe_target(deleted)
            if os.path.lexists(source):
                if not is_file(source):
                    raise RuntimeError("Unsafe deletion source: " + target)
                move_file(source, destination)
            detected = timestamp()
            rec.update({"status": "deleted", "deleted_at": detected, "deleted_path": deleted})
            csv_log(DELETION_LOG, ["detected_at", "drive_id", "original_drive_path", "nas_deleted_path", "retention_days"],
                    [detected, did, rec["source_path"], deleted, RETENTION_DAYS])
            log("DELETED: " + rec["source_path"])
        save_state(state)
        try:
            purge_expired(records, folder_records, current, current_folders)
        except Exception as e:
            log("Purge stage stopped: " + str(e), True)
        save_state(state)
        log("========== SYNC COMPLETED ==========")
        log("Current Drive files: " + str(len(current)))
        log("Current Drive folders: " + str(len(current_folders)))
        log("Tracked file IDs: " + str(len(records)))
        log("Tracked folder IDs: " + str(len(folder_records)))
        return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log("SYNC ABORTED: " + str(e), True)
        sys.exit(1)
