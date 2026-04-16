"""
IBT file parser.

Reads an iRacing .ibt telemetry file using pyirsdk's IBT class, extracts the
fastest complete lap, builds aligned reference arrays, dead-reckons a track
map from Speed + YawNorth, and writes everything into the shared state module.

Usage
-----
    from ibt_parser import parse_ibt
    result = parse_ibt("path/to/session.ibt")
    # result is a dict: { track_name, car_name, lap_time, num_samples, error }
"""

import re

import irsdk
import numpy as np

import state


def parse_ibt(filepath: str) -> dict:
    """
    Parse an IBT file and populate state with reference lap data.

    Parameters
    ----------
    filepath : str
        Absolute or relative path to the .ibt file.

    Returns
    -------
    dict with keys:
        track_name  str   — track display name (may be empty)
        car_name    str   — car screen name (may be empty)
        lap_time    float — fastest complete lap time in seconds
        num_samples int   — number of samples in the chosen lap
        error       str | None — error message, or None on success
    """
    ibt = irsdk.IBT()
    try:
        ibt.open(filepath)
    except Exception as e:
        return {"error": f"Failed to open IBT file: {e}"}

    try:
        total_samples = ibt._disk_header.session_record_count
        if total_samples == 0:
            return {"error": "IBT file contains no samples"}

        # ── Read all channels in bulk ──────────────────────────────────────
        # ThrottleRaw is the raw pedal position; fall back to Throttle if missing.
        _thr_raw     = ibt.get_all("ThrottleRaw")
        throttle_all = np.array(
            _thr_raw if _thr_raw else (ibt.get_all("Throttle") or []),
            dtype=np.float64)
        brake_all = np.array(ibt.get_all("Brake")              or [], dtype=np.float64)
        speed_all = np.array(ibt.get_all("Speed")              or [], dtype=np.float64)  # m/s
        gear_all  = np.array(ibt.get_all("Gear")               or [], dtype=np.int32)
        steer_all = np.array(ibt.get_all("SteeringWheelAngle") or [], dtype=np.float64)
        dist_all  = np.array(ibt.get_all("LapDistPct")         or [], dtype=np.float64)
        lap_all   = np.array(ibt.get_all("Lap")                or [], dtype=np.int32)
        time_all  = np.array(ibt.get_all("SessionTime")        or [], dtype=np.float64)
        yaw_all   = np.array(ibt.get_all("YawNorth")           or [], dtype=np.float64)

        if len(lap_all) == 0:
            return {"error": "Required telemetry channels not found in IBT file"}

        # ── Session metadata (track name, car name) ────────────────────────
        # pyirsdk's IBT class doesn't expose a clean YAML dict, so we read
        # the raw session-info string and regex-extract what we need.
        track_name = ""
        car_name   = ""
        try:
            raw_yaml = ibt._shared_mem[
                ibt._header.session_info_offset:
                ibt._header.session_info_offset + ibt._header.session_info_len
            ].rstrip(b"\x00").decode("utf-8", errors="replace")

            m = re.search(r"TrackDisplayName:\s*(.+)", raw_yaml)
            if m:
                track_name = m.group(1).strip()
            m = re.search(r"CarScreenName:\s*(.+)", raw_yaml)
            if m:
                car_name = m.group(1).strip()
        except Exception:
            pass  # metadata is nice-to-have; continue without it

        # ── Find the fastest complete lap ──────────────────────────────────
        unique_laps   = np.unique(lap_all)
        best_lap_num  = None
        best_lap_time = float("inf")

        for lap_num in unique_laps:
            mask = lap_all == lap_num
            if mask.sum() < 10:
                continue  # too few samples — skip
            if dist_all[mask].max() < 0.95:
                continue  # lap didn't complete a full circuit
            t        = time_all[mask]
            duration = float(t[-1] - t[0])
            if 0 < duration < best_lap_time:
                best_lap_time = duration
                best_lap_num  = lap_num

        if best_lap_num is None:
            # No complete lap found — fall back to the lap with the most samples
            best_lap_num  = unique_laps[
                np.argmax([np.sum(lap_all == l) for l in unique_laps])]
            best_lap_time = 0.0

        # ── Slice all arrays to the chosen lap ────────────────────────────
        mask = lap_all == best_lap_num

        dist_lap     = dist_all[mask]
        throttle_lap = throttle_all[mask]
        brake_lap    = brake_all[mask]
        speed_lap    = speed_all[mask]
        gear_lap     = gear_all[mask]
        steer_lap    = steer_all[mask]
        time_lap     = time_all[mask]

        # ── Dead-reckon a track map from Speed + YawNorth ─────────────────
        # YawNorth = car heading in radians, clockwise from geographic North.
        #   east  component = Speed * sin(yaw) * dt
        #   north component = Speed * cos(yaw) * dt
        # Positions are relative to where the lap starts (always origin).
        track_x = track_y = None
        if len(yaw_all) == len(lap_all):
            yaw_lap = yaw_all[mask]
            dt      = np.concatenate(([0.0], np.diff(time_lap)))  # seconds per sample
            track_x = np.cumsum(speed_lap * np.sin(yaw_lap) * dt).astype(np.float32)
            track_y = np.cumsum(speed_lap * np.cos(yaw_lap) * dt).astype(np.float32)

        # ── Sort by dist_pct so binary search works correctly ─────────────
        order        = np.argsort(dist_lap)
        dist_lap     = dist_lap[order]
        throttle_lap = throttle_lap[order]
        brake_lap    = brake_lap[order]
        speed_lap    = speed_lap[order]
        gear_lap     = gear_lap[order]
        steer_lap    = steer_lap[order]
        if track_x is not None:
            track_x = track_x[order]
            track_y = track_y[order]

        # ── Write into shared state ────────────────────────────────────────
        state.ref_lap_dist_pct = dist_lap
        state.ref_throttle     = throttle_lap
        state.ref_brake        = brake_lap
        state.ref_speed        = speed_lap
        state.ref_gear         = gear_lap
        state.ref_steering     = steer_lap
        state.ref_track_x      = track_x
        state.ref_track_y      = track_y
        state.ibt_version     += 1        # signals TrackMapWindow to redraw

        state.track_name   = track_name
        state.car_name     = car_name
        state.ref_lap_time = best_lap_time
        state.ibt_loaded   = True

        return {
            "track_name":  track_name,
            "car_name":    car_name,
            "lap_time":    best_lap_time,
            "num_samples": int(mask.sum()),
            "error":       None,
        }

    finally:
        ibt.close()
