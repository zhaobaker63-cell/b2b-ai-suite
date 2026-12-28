"""SQL Server backup and restore primitives shared by both applications."""
import msvcrt
import shutil
from contextlib import contextmanager

import win32con
import win32file

from bridge_storage import literal


@contextmanager
def lock(path):
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("A synchronization is already running") from exc
        yield


def execute(cursor, query):
    cursor.execute(query)
    while cursor.nextset():
        pass


@contextmanager
def stable_file(path):
    handle = win32file.CreateFile(str(path), win32con.GENERIC_READ, win32con.FILE_SHARE_READ,
                                  None, win32con.OPEN_EXISTING, 0, None)
    try:
        yield
    finally:
        handle.Close()


def restore_options(cursor, cfg, path, h, db, *, server_storage=False, edition=None, destinations=None):
    major = cursor.execute("SELECT CONVERT(int,SERVERPROPERTY('ProductMajorVersion'))").fetchval()
    if not 10 <= h.SoftwareVersionMajor <= major:
        raise ValueError("Incompatible SQL Server backup version")
    device = " FROM DISK=" + literal(path) + f" WITH FILE={int(h.Position)}"
    files = cursor.execute("RESTORE FILELISTONLY" + device).fetchall()
    if not files or any(f.Type not in ("D", "L") or not f.IsPresent for f in files):
        raise ValueError("Unsupported or incomplete backup file layout")
    if any(f.TDEThumbprint for f in files):
        raise ValueError("TDE-encrypted database requires its certificate")
    root = cfg["data_dir"]
    if not server_storage:
        root.mkdir(parents=True, exist_ok=True)
    elif cursor.execute("SELECT file_is_a_directory FROM sys.dm_os_file_exists(?)", str(root)).fetchval() != 1:
        raise ValueError("SQL Server cannot see its restore directory")
    size = sum(f.Size for f in files)
    if shutil.disk_usage(root.anchor if server_storage else root).free < size + 64 * 1024**2:
        raise ValueError(f"Insufficient local disk space for {size} bytes plus reserve")
    if edition in (None, 4) and sum(f.Size for f in files if f.Type == "D") > (50 if major >= 17 else 10)*1024**3:
        raise ValueError("Data files exceed SQL Server Express capacity")
    moves = []
    for i, f in enumerate(files):
        suffix = "ldf" if f.Type == "L" else ("mdf" if i == 0 else "ndf")
        dest = root / f"{db}_{i}.{suffix}"
        exists = cursor.execute("SELECT file_exists FROM sys.dm_os_file_exists(?)", str(dest)).fetchval() if server_storage else dest.exists()
        if exists:
            raise FileExistsError(dest)
        if destinations is not None:
            destinations.append(str(dest))
        moves.append(f"MOVE {literal(f.LogicalName)} TO {literal(dest)}")
    options = device + ", " + ", ".join(moves)
    if h.HasBackupChecksums:
        options += ", CHECKSUM"
    return options, size
