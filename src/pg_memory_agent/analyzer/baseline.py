
"""Historical PostgreSQL baseline analysis by snapshot IDs."""

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median


MIB = 1024 * 1024

# Minimum quality requirements for a tuning baseline.
MIN_SAMPLES = 30
MIN_DURATION_MINUTES = 5
MIN_COVERAGE = 0.80
MIN_VALID_TEMP_INTERVALS = 0.80


def percentile(values, percentage):
    """Calculate a percentile using nearest-rank."""
    if not values:
        return None

    if not 0 <= percentage <= 100:
        raise ValueError(
            "percentage must be between 0 and 100"
        )

    values = sorted(values)
    rank = math.ceil(len(values) * percentage / 100)

    return values[max(0, rank - 1)]


def parse_timestamp(value):
    """Parse an ISO timestamp and convert it to UTC."""
    timestamp = datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )

    if timestamp.tzinfo is None:
        raise ValueError(
            "Snapshot timestamps must include a timezone"
        )

    return timestamp.astimezone(timezone.utc)


def analyze_baseline(
    db_path="data/metrics.db",
    from_id=None,
    to_id=None,
    min_duration_minutes=MIN_DURATION_MINUTES,
):
    """Analyze a historical inclusive snapshot ID range."""

    # -----------------------------------------------------
    # 1. Validate arguments
    # -----------------------------------------------------

    if from_id is None or to_id is None:
        raise ValueError(
            "Both from_id and to_id are required"
        )

    if from_id < 1 or to_id < from_id:
        raise ValueError("Invalid snapshot ID range")

    if min_duration_minutes <= 0:
        raise ValueError(
            "min_duration_minutes must be positive"
        )

    path = Path(db_path)

    if not path.is_file():
        raise FileNotFoundError(
            f"Metrics database not found: {path}"
        )

    # -----------------------------------------------------
    # 2. Retrieve historical snapshots
    # -----------------------------------------------------

    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row

        snapshots = conn.execute(
            """
            SELECT *
            FROM metric_snapshots
            WHERE id BETWEEN ? AND ?
            ORDER BY timestamp_utc, id
            """,
            (from_id, to_id),
        ).fetchall()

        db_rows = conn.execute(
            """
            SELECT
                d.snapshot_id,
                d.datid,
                d.datname,
                d.temp_bytes,
                d.temp_files,
                d.stats_reset
            FROM database_metrics d
            JOIN metric_snapshots s
                ON s.id = d.snapshot_id
            WHERE s.id BETWEEN ? AND ?
            ORDER BY s.timestamp_utc, s.id
            """,
            (from_id, to_id),
        ).fetchall()

    count = len(snapshots)

    selection = {
        "mode": "snapshot_ids",
        "from_id": from_id,
        "to_id": to_id,
    }

    if count == 0:
        return {
            "selection": selection,
            "samples": 0,
            "analysis_status": "NO_DATA",
            "baseline_status": "INSUFFICIENT_DATA",
            "reason": "No snapshots found in selected range",
        }

    # -----------------------------------------------------
    # 3. Organize per-database statistics
    # -----------------------------------------------------

    databases = {}

    for row in db_rows:
        databases.setdefault(
            row["snapshot_id"], {}
        )[row["datid"]] = row

    # -----------------------------------------------------
    # 4. Calculate RAM and activity statistics
    # -----------------------------------------------------

    ram_used = [
        row["ram_used_percent"]
        for row in snapshots
    ]

    ram_available = [
        row["ram_available_bytes"] / MIB
        for row in snapshots
    ]

    swap_used = [
        row["swap_used_bytes"] / MIB
        for row in snapshots
    ]

    active_sessions = [
        row["active_sessions"]
        for row in snapshots
    ]

    timestamps = [
        parse_timestamp(row["timestamp_utc"])
        for row in snapshots
    ]

    duration_seconds = (
        timestamps[-1] - timestamps[0]
    ).total_seconds()

    # -----------------------------------------------------
    # 5. Sampling interval and coverage
    # -----------------------------------------------------

    gaps = [
        (timestamps[i] - timestamps[i - 1]).total_seconds()
        for i in range(1, count)
    ]

    positive_gaps = [
        gap for gap in gaps if gap > 0
    ]

    sampling_interval = (
        median(positive_gaps)
        if positive_gaps else None
    )

    # Estimate covered time while limiting the impact
    # of long gaps. This remains an approximation.
    covered_seconds = (
        sum(
            min(gap, 3 * sampling_interval)
            for gap in positive_gaps
        )
        if sampling_interval else 0
    )

    coverage = (
        min(1.0, covered_seconds / duration_seconds)
        if duration_seconds > 0
        else 0.0
    )

    # -----------------------------------------------------
    # 6. Calculate temporary I/O between snapshots
    # -----------------------------------------------------

    total_temp_bytes = 0
    total_temp_files = 0
    valid_seconds = 0.0
    valid_intervals = 0
    invalid_intervals = 0
    peak_temp_mb_min = 0.0

    for i in range(1, count):
        previous = snapshots[i - 1]
        current = snapshots[i]

        elapsed = gaps[i - 1]

        if elapsed <= 0:
            invalid_intervals += 1
            continue

        if (
            sampling_interval
            and elapsed > 3 * sampling_interval
        ):
            invalid_intervals += 1
            continue

        old_dbs = databases.get(previous["id"], {})
        new_dbs = databases.get(current["id"], {})

        if not old_dbs or old_dbs.keys() != new_dbs.keys():
            invalid_intervals += 1
            continue

        interval_bytes = 0
        interval_files = 0
        interval_valid = True

        for datid, new in new_dbs.items():
            old = old_dbs[datid]

            if old["stats_reset"] != new["stats_reset"]:
                interval_valid = False
                break

            byte_delta = (
                new["temp_bytes"] - old["temp_bytes"]
            )

            file_delta = (
                new["temp_files"] - old["temp_files"]
            )

            if byte_delta < 0 or file_delta < 0:
                interval_valid = False
                break

            interval_bytes += byte_delta
            interval_files += file_delta

        if not interval_valid:
            invalid_intervals += 1
            continue

        valid_intervals += 1
        valid_seconds += elapsed

        total_temp_bytes += interval_bytes
        total_temp_files += interval_files

        rate_mb_min = (
            interval_bytes / MIB / elapsed * 60
        )

        peak_temp_mb_min = max(
            peak_temp_mb_min,
            rate_mb_min,
        )

    avg_temp_mb_min = (
        total_temp_bytes / MIB / valid_seconds * 60
        if valid_seconds > 0
        else None
    )

    interval_count = max(0, count - 1)

    valid_fraction = (
        valid_intervals / interval_count
        if interval_count
        else 0.0
    )

    # -----------------------------------------------------
    # 7. Validate baseline quality
    # -----------------------------------------------------

    validation = {
        "samples": count >= MIN_SAMPLES,
        "duration": (
            duration_seconds >= min_duration_minutes * 60
        ),
        "coverage": coverage >= MIN_COVERAGE,
        "temporary_io_intervals": (
            valid_fraction >= MIN_VALID_TEMP_INTERVALS
        ),
    }

    valid_baseline = all(validation.values())

    failed_checks = [
        name
        for name, passed in validation.items()
        if not passed
    ]

    reason = (
        "Sufficient historical monitoring data"
        if valid_baseline
        else "Failed checks: " + ", ".join(failed_checks)
    )

    # -----------------------------------------------------
    # 8. Return structured analysis
    # -----------------------------------------------------

    return {
        "selection": selection,

        "samples": count,

        "first_snapshot_id": snapshots[0]["id"],
        "last_snapshot_id": snapshots[-1]["id"],

        "first_timestamp_utc": timestamps[0].isoformat(),
        "last_timestamp_utc": timestamps[-1].isoformat(),

        "observed_duration_minutes": round(
            duration_seconds / 60, 2
        ),

        "coverage_ratio": round(coverage, 3),

        "sampling_interval_seconds": (
            round(sampling_interval, 2)
            if sampling_interval
            else None
        ),

        "memory": {
            "avg_ram_used_percent": round(
                mean(ram_used), 2
            ),
            "max_ram_used_percent": max(ram_used),
            "min_ram_available_mb": round(
                min(ram_available), 2
            ),
            "max_swap_used_mb": round(
                max(swap_used), 2
            ),
        },

        "activity": {
            "avg_active_sessions": round(
                mean(active_sessions), 2
            ),
            "p95_active_sessions": percentile(
                active_sessions, 95
            ),
            "max_active_sessions": max(
                active_sessions
            ),
        },

        "temporary_io": {
            "total_written_mb": round(
                total_temp_bytes / MIB, 2
            ),
            "total_temp_files": total_temp_files,
            "avg_mb_per_min": (
                round(avg_temp_mb_min, 2)
                if avg_temp_mb_min is not None
                else None
            ),
            "peak_mb_per_min": (
                round(peak_temp_mb_min, 2)
                if valid_intervals
                else None
            ),
            "valid_intervals": valid_intervals,
            "invalid_intervals": invalid_intervals,
        },

        "validation": validation,

        "analysis_status": "COMPUTED",

        "baseline_status": (
            "VALID" if valid_baseline
            else "INSUFFICIENT_DATA"
        ),

        "reason": reason,
    }

