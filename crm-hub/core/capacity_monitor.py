"""Read-only SQL Server capacity metadata; no database driver dependency.

``collect(cursor)`` accepts an existing local connection. It never opens a
connection, executes a procedure, changes permissions, or removes files.
Use ``assess_capacity(sample)`` for the 35 GiB warning / 50 GiB Express policy.
Save samples privately; attach a previous sample as ``previous_sample`` to
measure growth. A first sample cannot establish a growth rate.
"""

from datetime import datetime, timezone
import os
import re
import socket

GIB = 1024 ** 3
EXPRESS_LIMIT_BYTES = 50 * GIB
WARNING_BYTES = 35 * GIB
MIN_GROWTH_INTERVAL_SECONDS = 86400
POLICY_SOURCE = (
    "https://learn.microsoft.com/en-us/sql/sql-server/"
    "editions-and-components-of-sql-server-2025?view=sql-server-ver17"
)

IDENTITY_SQL = """SELECT
    CONVERT(nvarchar(128), SERVERPROPERTY('MachineName')) AS machine_name,
    CONVERT(nvarchar(128), SERVERPROPERTY('InstanceName')) AS instance_name,
    DB_NAME() AS database_name,
    CONVERT(nvarchar(128), SERVERPROPERTY('ProductVersion')) AS product_version,
    CONVERT(nvarchar(128), SERVERPROPERTY('Edition')) AS edition,
    CONVERT(int, SERVERPROPERTY('EngineEdition')) AS engine_edition,
    CONVERT(varchar(20), DATABASEPROPERTYEX(DB_NAME(), 'Updateability')) AS access_mode,
    CONVERT(varchar(20), DATABASEPROPERTYEX(DB_NAME(), 'Status')) AS database_state,
    CONVERT(nvarchar(128), SUSER_SNAME()) AS connection_identity,
    IS_SRVROLEMEMBER('sysadmin') AS is_sysadmin,
    CONVERT(nvarchar(128), CONNECTIONPROPERTY('net_transport')) AS net_transport
"""

FILES_SQL = """SELECT file_id, name, type_desc, physical_name,
    CONVERT(bigint, size) * 8192 AS allocated_bytes,
    CONVERT(bigint, FILEPROPERTY(name, 'SpaceUsed')) * 8192 AS space_used_bytes,
    max_size, growth, is_percent_growth, state_desc
    FROM sys.database_files ORDER BY file_id
"""

LOG_SQL = """SELECT total_log_size_in_bytes, used_log_space_in_bytes,
    used_log_space_in_percent FROM sys.dm_db_log_space_usage
"""

VOLUMES_SQL = """SELECT DISTINCT v.volume_mount_point,
    v.total_bytes, v.available_bytes
    FROM sys.database_files AS f
    CROSS APPLY sys.dm_os_volume_stats(DB_ID(), f.file_id) AS v
"""

SNAPSHOT_SQL = """SELECT CONVERT(varchar(36), r.database_guid) AS database_guid,
    CONVERT(varchar(33), d.create_date, 126) AS create_date
    FROM sys.databases AS d
    LEFT JOIN sys.database_recovery_status AS r ON r.database_id = d.database_id
    WHERE d.database_id = DB_ID()
"""


def _rows(cursor, sql):
    cursor.execute(sql)
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _error_code(exc):
    # Driver errors can contain paths, identities, or connection details.
    candidate = str(exc.args[0]) if exc.args else ""
    return candidate if re.fullmatch(r"[A-Z0-9]{5}", candidate) else "UNAVAILABLE"


def _total(rows, key):
    if not rows or any(row.get(key) is None for row in rows):
        return None
    return sum(int(row[key]) for row in rows)


def _required_rows(cursor, sql, metric):
    try:
        return _rows(cursor, sql)
    except Exception as exc:
        raise RuntimeError(f"Capacity {metric} unavailable ({_error_code(exc)})") from None


def _assert_local(identity):
    local_names = {socket.gethostname().casefold(),
                   os.environ.get("COMPUTERNAME", "").casefold()}
    machine = str(identity.get("machine_name") or "").casefold()
    if not machine or machine not in local_names:
        raise ValueError("Capacity audit permits only this computer")
    if str(identity.get("instance_name") or "").casefold() != "sqlexpress":
        raise ValueError("Capacity audit permits only local SQLEXPRESS")
    database = identity.get("database_name") or ""
    if database != "FTTXRUN_REAL_TEST_20261104" and not re.fullmatch(
            r"CRM_AI_Copy_[0-9a-f]{32}", database):
        raise ValueError("Capacity audit permits only approved local copies")
    if identity.get("access_mode") != "READ_ONLY":
        raise ValueError("Capacity audit requires a READ_ONLY local copy")


def collect(cursor):
    """Collect fixed SELECT metadata, preserving unavailable values as None.

    ``space_used_bytes`` comes from FILEPROPERTY. For transaction logs the
    authoritative combined used size is collected separately from the DMV.
    Optional DMV permission failures are represented by sanitized SQLSTATEs.
    The existing connection must already point at the approved read-only copy.
    """
    identity_rows = _required_rows(cursor, IDENTITY_SQL, "identity")
    if len(identity_rows) != 1:
        raise ValueError("Could not verify the local database identity")
    identity = identity_rows[0]
    _assert_local(identity)
    files = _required_rows(cursor, FILES_SQL, "file metadata")
    warnings = []
    for file in files:
        raw_max = int(file["max_size"])
        file["max_size_bytes"] = raw_max * 8192 if raw_max > 0 else None
        file["max_size_mode"] = (
            "unlimited_by_file_setting" if raw_max == -1 else
            "no_growth" if raw_max == 0 else "fixed_maximum"
        )
        growth = int(file["growth"])
        file["autogrowth"] = {
            "enabled": growth > 0 and raw_max != 0,
            "unit": "percent" if file["is_percent_growth"] else "bytes",
            "increment": growth if file["is_percent_growth"] else growth * 8192,
        }
        used = file["space_used_bytes"]
        file["free_in_file_bytes"] = (
            int(file["allocated_bytes"]) - int(used) if used is not None else None
        )

    data_files = [file for file in files if file["type_desc"] == "ROWS"]
    log_files = [file for file in files if file["type_desc"] == "LOG"]
    if any(file["space_used_bytes"] is None for file in data_files):
        warnings.append({"metric": "data_used_bytes", "status": "unknown",
                         "reason": "FILEPROPERTY returned NULL"})
    optional = {}
    for key, sql in (("log_usage", LOG_SQL), ("volumes", VOLUMES_SQL),
                     ("database_identity", SNAPSHOT_SQL)):
        try:
            optional[key] = _rows(cursor, sql)
            if not optional[key]:
                warnings.append({"metric": key, "status": "unknown",
                                 "reason": "No metadata returned"})
        except Exception as exc:
            optional[key] = []
            warnings.append({"metric": key, "status": "unknown",
                             "sqlstate": _error_code(exc)})

    log = optional["log_usage"][0] if optional["log_usage"] else {}
    return {
        "schema_version": 1,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "server": identity,
        "database_identity": (optional["database_identity"][0]
                              if optional["database_identity"] else None),
        "files": files,
        "data": {
            "allocated_bytes": _total(data_files, "allocated_bytes"),
            "used_bytes": _total(data_files, "space_used_bytes"),
            "free_in_files_bytes": _total(data_files, "free_in_file_bytes"),
            "usage_source": "sys.database_files / FILEPROPERTY(SpaceUsed)",
        },
        "log": {
            "allocated_bytes": _total(log_files, "allocated_bytes"),
            "total_bytes": log.get("total_log_size_in_bytes"),
            "used_bytes": log.get("used_log_space_in_bytes"),
            "used_percent": log.get("used_log_space_in_percent"),
            "usage_status": "known" if log.get("used_log_space_in_bytes") is not None
                            else "unknown",
            "usage_source": "sys.dm_db_log_space_usage",
        },
        "volumes": optional["volumes"],
        "warnings": warnings,
    }


def _growth(data):
    previous = data.get("previous_sample")
    result = {"status": "unknown_no_history", "observed_delta_bytes": None,
              "interval_seconds": None, "bytes_per_day": None}
    if not previous:
        return result
    identity = data.get("database_identity")
    if (not identity or not identity.get("database_guid")
            or identity != previous.get("database_identity")
            or data.get("server", {}).get("machine_name") != previous.get(
                "server", {}).get("machine_name")):
        result["status"] = "unknown_different_database"
        return result
    now_used = data.get("data", {}).get("used_bytes")
    prior_used = previous.get("data", {}).get("used_bytes")
    try:
        seconds = (datetime.fromisoformat(data["captured_at"])
                   - datetime.fromisoformat(previous["captured_at"])).total_seconds()
    except (ValueError, TypeError, KeyError):
        result["status"] = "unknown_invalid_sample_time"
        return result
    if seconds <= 0 or now_used is None or prior_used is None:
        result["status"] = "unknown_incomplete_samples"
        return result
    result.update(observed_delta_bytes=now_used - prior_used,
                  interval_seconds=seconds)
    if seconds < MIN_GROWTH_INTERVAL_SECONDS:
        result["status"] = "unknown_interval_under_one_day"
        return result
    result.update(status="measured", bytes_per_day=(now_used - prior_used) * 86400 / seconds)
    return result


def assess_capacity(data):
    """Assess existing metadata; never changes files, SQL or permissions.

    Microsoft labels the Express 2025 limit as 50 GB. This project measures
    SQL's 8 KiB pages in binary GiB and uses 50 GiB / a 35 GiB internal warning.
    Log files are deliberately excluded. Growth uses data *used*, not log size.
    """
    server = data.get("server", {})
    major = str(server.get("product_version") or "").split(".")[0]
    confirmed = (major == "17" and server.get("engine_edition") == 4
                 and "express" in str(server.get("edition", "")).casefold())
    allocated = data.get("data", {}).get("allocated_bytes")
    used = data.get("data", {}).get("used_bytes")
    status = "unknown"
    if confirmed and allocated is not None:
        status = ("at_limit" if allocated >= EXPRESS_LIMIT_BYTES else
                  "near_limit" if allocated >= 45 * GIB else
                  "warning" if allocated >= WARNING_BYTES else "ok")
    return {
        "status": status,
        "policy_applicable": confirmed,
        "limit_bytes": EXPRESS_LIMIT_BYTES if confirmed else None,
        "warning_bytes": WARNING_BYTES if confirmed else None,
        "vendor_limit_label": "50 GB" if confirmed else None,
        "measurement_unit": "GiB (1024**3 bytes)",
        "limit_scope": "ROWS data files; transaction logs excluded",
        "data_allocated_gib": allocated / GIB if allocated is not None else None,
        "data_used_gib": used / GIB if used is not None else None,
        "remaining_data_allocation_bytes": (max(0, EXPRESS_LIMIT_BYTES - allocated)
                                            if confirmed and allocated is not None else None),
        "growth": _growth(data),
        "metric_warnings": data.get("warnings", []),
        "policy_source": POLICY_SOURCE,
        "actions_performed": [],
        "recommendation": ("Review data growth and disk space; do not automatically delete or upgrade."
                           if status in ("warning", "near_limit", "at_limit") else None),
    }
