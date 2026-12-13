#!/usr/bin/env python3
import csv, fcntl, json, os, posixpath, re, stat, subprocess, sys, tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

# Add the name of the rclone remote configured in rclone.conf.
# Example: REMOTE = "gdrive:"
REMOTE = "your-rclone-remote:"

# Add the absolute path to the NAS directory used for synced files.
# Example: NAS = "/mnt/nas/GoogleDrive"
NAS = ""

# Add the absolute path to a private directory used for state and logs.
# Example: STATUS = "/mnt/nas/.sync-status"
STATUS = ""
BASELINE = STATUS + "/baseline-inventory.json"
STATE = STATUS + "/sync-state.json"
LOCK = STATUS + "/sync.lock"
SYNC_LOG = STATUS + "/sync.log"
ERROR_LOG = STATUS + "/sync-errors.log"
DELETION_LOG = STATUS + "/deletion-log.csv"
PURGE_LOG = STATUS + "/purge-history.csv"
RETENTION_DAYS = 90
TIMEOUT = 600

def now():
    return datetime.now(timezone.utc)

def timestamp():
    return now().isoformat()

def log(message, is_error=False):
    line = f"{timestamp()} | {'ERROR | ' if is_error else ''}{message}"
    print(line, file=sys.stderr if is_error else sys.stdout, flush=True)
    with open(ERROR_LOG if is_error else SYNC_LOG, "a") as f:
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
        ["rclone", "lsjson", REMOTE, "--recursive", "--files-only", "--metadata"],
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
    files = {}
    for item in listing:
        drive_id, path = item.get("ID"), item.get("Path")
        validate_id(drive_id)
        if not path or not item.get("ModTime") or item.get("IsDir"):
            raise RuntimeError("Invalid inventory entry: " + repr(item))
        if drive_id in files:
            raise RuntimeError("Duplicate Drive ID: " + drive_id)
        normalize(path)
        files[drive_id] = item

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
    conflict = file_paths & folder_paths
    if conflict:
        raise RuntimeError("File/folder collision: " + sorted(conflict)[0])
    return files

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
        if data.get("schema_version") != 1 or not isinstance(data.get("files"), dict):
            raise RuntimeError("Invalid sync state")
        for did, rec in data["files"].items():
            validate_id(did)
            if rec.get("drive_id") != did or rec.get("status") not in ("active", "deleted"):
                raise RuntimeError("Invalid state record: " + did)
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
    data = {"schema_version": 1, "created_at": timestamp(), "files": records}
    save_state(data)
    log("Initialized state from baseline")
    return data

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

def purge_expired(records):
    cutoff = now() - timedelta(days=RETENTION_DAYS)
    expired = [
        (did, rec) for did, rec in list(records.items())
        if rec["status"] == "deleted" and rec["deleted_at"]
        and datetime.fromisoformat(rec["deleted_at"]) <= cutoff
    ]
    for did, rec in expired:
        fresh = scan_drive()
        if did in fresh:
            item = fresh[did]
            target = build_targets(fresh, records)[did]
            size = restore_deleted(did, rec, item, target)
            rec.update({
                "source_path": item["Path"], "target_path": target,
                "drive_size": item.get("Size", -1), "local_size": size,
                "source_modtime": item["ModTime"], "mime_type": item.get("MimeType"),
                "status": "active", "deleted_at": None, "deleted_path": None
            })
            log("PURGE CANCELLED: Drive ID returned: " + did)
            continue

        deleted = rec.get("deleted_path")
        full = safe_target(deleted) if deleted else None
        if full and os.path.lexists(full) and not is_file(full):
            raise RuntimeError("Unsafe purge target: " + deleted)

        headers = ["event", "timestamp", "drive_id", "original_drive_path", "deleted_nas_path"]
        values = ["PURGE_INTENT", timestamp(), did, rec["source_path"], deleted]
        csv_log(PURGE_LOG, headers, values)

        if full and os.path.lexists(full):
            os.unlink(full)

        csv_log(PURGE_LOG, headers,
            ["PURGED", timestamp(), did, rec["source_path"], deleted])
        log("PURGED after retention: " + did)
        del records[did]

def main():
    ensure_dir(STATUS)
    with open(LOCK, "w") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another sync is running; exiting")
            return 1

        state = load_state()
        records = state["files"]
        log("========== SYNC STARTED ==========")
        current = scan_drive()
        log("Drive inventory successful: " + str(len(current)))

        failures = process_current(current, records)
        if failures:
            save_state(state)
            log(f"{failures} file operation(s) failed; deletion and purge skipped", True)
            return 1

        mark_deletions(current, records)
        save_state(state)
        try:
            purge_expired(records)
        except Exception as e:
            log("Purge stage stopped: " + str(e), True)

        save_state(state)
        log("========== SYNC COMPLETED ==========")
        log("Current Drive files: " + str(len(current)))
        log("Tracked IDs: " + str(len(records)))
        return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log("SYNC ABORTED: " + str(e), True)
        sys.exit(1)
