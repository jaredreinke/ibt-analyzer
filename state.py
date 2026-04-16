"""
Shared application state.

All modules import this file directly and read/write these module-level
variables.  No locking is needed because pyqtgraph renders on the Qt main
thread and iRacing reads happen in a background daemon thread that only
writes to simple scalar / ndarray slots.
"""

import numpy as np
from typing import Optional


# ── Connection / session status ────────────────────────────────────────────────
ibt_loaded:        bool = False   # True after a valid IBT file has been parsed
iracing_connected: bool = False   # True while pyirsdk shared memory is live
ibt_version:       int  = 0       # incremented each time an IBT is (re)loaded
session_type:      str  = ""      # e.g. "Practice", "Race", "Offline Testing"


# ── Reference lap arrays (populated by ibt_parser.parse_ibt) ──────────────────
# All arrays are aligned by sample index and sorted by ref_lap_dist_pct so that
# np.searchsorted can be used for O(log n) lookup at any track position.

ref_lap_dist_pct: Optional[np.ndarray] = None  # track position 0.0 – 1.0
ref_throttle:     Optional[np.ndarray] = None  # throttle 0.0 – 1.0
ref_brake:        Optional[np.ndarray] = None  # brake 0.0 – 1.0
ref_speed:        Optional[np.ndarray] = None  # speed in m/s
ref_gear:         Optional[np.ndarray] = None  # gear number (int)
ref_steering:     Optional[np.ndarray] = None  # steering wheel angle (radians)


# ── Track map XY (dead-reckoned from Speed + YawNorth in the reference lap) ───
# Units are metres from the session start/finish crossing.
# X = east,  Y = north.

ref_track_x: Optional[np.ndarray] = None
ref_track_y: Optional[np.ndarray] = None


# ── Snapshot state (written by OverlayWindow, read by TrackMapWindow) ─────────

snap_dist_range:  Optional[tuple]      = None  # (d_min, d_max) track-pct range of last snapshot
snap_speed_delta: Optional[np.ndarray] = None  # shape (N, 2): [dist_pct, delta_km/h]


# ── Metadata ───────────────────────────────────────────────────────────────────
track_name:   str   = ""
car_name:     str   = ""
ref_lap_time: float = 0.0   # fastest complete lap time in seconds


# ── Lookup helper ──────────────────────────────────────────────────────────────

def get_ref_at_dist(dist_pct: float) -> dict:
    """
    Return interpolated reference telemetry at the given track position.

    Uses binary search on the sorted ref_lap_dist_pct array.
    Returns zeros/defaults if no IBT is loaded yet.
    """
    if ref_lap_dist_pct is None or len(ref_lap_dist_pct) == 0:
        return {"throttle": 0.0, "brake": 0.0, "speed": 0.0, "gear": 0, "steering": 0.0}

    idx = int(np.searchsorted(ref_lap_dist_pct, dist_pct, side="left"))
    idx = min(idx, len(ref_lap_dist_pct) - 1)

    return {
        "throttle": float(ref_throttle[idx]),
        "brake":    float(ref_brake[idx]),
        "speed":    float(ref_speed[idx]),
        "gear":     int(ref_gear[idx]),
        "steering": float(ref_steering[idx]),
    }
