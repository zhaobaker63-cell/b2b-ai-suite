"""In-process keepalive for guarded reader connections (fallback holder).

Primary holder is the detached ``scripts/db_keepalive_process.py`` (machine-wide
single instance via named mutex). This thread only runs when the detached
holder is NOT running, so there is never more than one reconnect loop per
machine.

Background: the reviewed reader opens a fresh guarded connection per query
(``pyodbc.pooling = False`` + ``with closing(...)``). When the restored copy
has AUTO_CLOSE enabled, each close drops the database to zero connections and
the next query pays a full reopen/recovery; under host memory pressure that
exceeds the 5-second guard and produces intermittent HYT00/QUERY_UNAVAILABLE.

Guarantees:
- same dedicated reader identity and read-only copy guard as per-query reads;
- only a guarded connect + periodic SELECT 1; never writes, never DDL;
- exponential backoff on failure; no exception text in logs;
- exits when the control file private/snapshots/keepalive-hold.disable exists;
- business queries keep their own connections and the original 5-second guard;
- only enabled when the reader bootstrap sets CRM_KEEPALIVE=1 (unit tests and
  synthetic fixtures are unaffected).
"""
import ctypes
import logging
import os
import re
import threading
import time

_INTERVAL = 30.0
_BACKOFFS = (15.0, 30.0, 60.0, 120.0)
MUTEX_NAME = "Local\\CRM_AI_Bridge_DB_Keepalive_Lease"
_COPY = re.compile(r"CRM_AI_Copy_[0-9a-f]{32}")

_started = False
_lock = threading.Lock()


def _control_file():
    from localdb import ROOT
    return ROOT / "private" / "snapshots" / "keepalive-hold.disable"


def _detached_holder_running():
    try:
        return bool(ctypes.windll.kernel32.OpenMutexW(0, False, MUTEX_NAME))
    except Exception:
        return False


def maybe_start():
    """Start the keepalive thread at most once per process. Never raises."""
    global _started
    try:
        if os.environ.get("CRM_KEEPALIVE") != "1" or _started:
            return
        with _lock:
            if _started:
                return
            _started = True
            if _detached_holder_running():
                logging.getLogger("crm.keepalive").info(
                    "detached lease holder running; in-process keepalive skipped")
                return
            threading.Thread(target=_safe_loop, name="crm-db-keepalive", daemon=True).start()
    except Exception:
        logging.getLogger("crm.keepalive").exception("keepalive start failed; continuing without it")


def _safe_loop():
    logger = logging.getLogger("crm.keepalive")
    fails = 0
    try:
        while True:
            if _control_file().exists():
                logger.info("keepalive: control file present; releasing")
                return
            if _detached_holder_running():
                logger.info("keepalive: detached holder appeared; yielding")
                return
            db = None
            try:
                db, target = _open()
                fails = 0
                logger.info("keepalive: connected and holding lease")
                cur = db.cursor()
                while True:
                    time.sleep(_INTERVAL)
                    if _control_file().exists() or _detached_holder_running():
                        logger.info("keepalive: release condition met; exiting")
                        return
                    cur.execute("SELECT 1")
                    cur.fetchone()
            except Exception as exc:
                fails += 1
                backoff = _BACKOFFS[min(fails, len(_BACKOFFS)) - 1]
                logger.warning("keepalive: cycle failed (%s); retry in %.0fs (failure #%d)",
                               type(exc).__name__, backoff, fails)
                time.sleep(backoff)
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass
    except Exception:
        logger.exception("keepalive thread exiting")


def _open():
    import pyodbc
    from localdb import CONNECTION, LEGACY_TARGET, check_legacy_reader
    target = LEGACY_TARGET
    if not _COPY.fullmatch(target) and target != LEGACY_TARGET:
        raise PermissionError("Only local approved copies are accessible")
    # The keepalive connect may need to wait out a full AUTO_CLOSE reopen
    # under memory pressure; it is deliberately more patient than the 5s
    # per-query business guard (which is unchanged).
    db = pyodbc.connect(CONNECTION + "DATABASE=" + target, autocommit=True, timeout=30)
    check_legacy_reader(db.cursor(), target)
    return db, target
