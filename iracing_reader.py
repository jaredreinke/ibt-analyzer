"""
Live iRacing telemetry reader.

Polls the iRacing shared-memory API (via pyirsdk) at 60 Hz in a background
daemon thread.  On each tick it builds a frame dict and calls the optional
on_frame callback, which the OverlayWindow uses to queue data for the UI.

Frame dict structure
--------------------
{
    "status": {
        "ibt_loaded":        bool,
        "iracing_connected": bool,
        "session_type":      str,   # e.g. "Practice"
    },
    "live": {
        "throttle":     float,  # 0.0 – 1.0
        "brake":        float,  # 0.0 – 1.0
        "gear":         int,
        "speed":        float,  # m/s
        "steering":     float,  # radians, steering wheel angle
        "yaw":          float,  # radians clockwise from north (YawNorth)
        "lap_dist_pct": float,  # 0.0 – 1.0 track position
        "session_time": float,  # seconds into the session
    },
    "ref":  dict,   # from state.get_ref_at_dist() — same keys as "live"
    "blap": {
        "delta": float,  # LapDeltaToBestLap in seconds
        "ok":    bool,   # whether the delta is valid
    },
}
"""

import threading
import time

import irsdk

import state


POLL_HZ       = 60
POLL_INTERVAL = 1.0 / POLL_HZ


def _normalize_control(value: float) -> float:
    """
    Normalise a throttle/brake value to the 0.0 – 1.0 range.

    iRacing reports these on different scales depending on the API version:
      0-1      → return as-is
      0-100    → divide by 100
      0-255    → divide by 255
      0-65535  → divide by 65535
    """
    v = float(value or 0.0)
    if v <= 1.0:
        return max(0.0, v)
    if v <= 100.0:
        return v / 100.0
    if v <= 255.0:
        return v / 255.0
    if v <= 65535.0:
        return v / 65535.0
    return 1.0


class IRacingReader:
    """
    Background thread that polls iRacing shared memory at POLL_HZ.
    Call start() to begin; stop() to shut down gracefully.
    """

    def __init__(self, on_frame=None):
        """
        Parameters
        ----------
        on_frame : callable(frame: dict) or None
            Called from the background thread on every tick.
            Must be thread-safe (e.g. put to a queue).
        """
        self._on_frame = on_frame
        self._running  = False
        self._thread: threading.Thread | None = None
        self._ir = irsdk.IRSDK()

    def start(self):
        """Start the polling thread."""
        self._running = True
        self._thread  = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        """Signal the polling thread to exit (it will finish its current tick)."""
        self._running = False

    # ── Private ──────────────────────────────────────────────────────────

    def _loop(self):
        ir = self._ir
        while self._running:
            tick_start = time.monotonic()

            # Try to connect if not already
            connected = ir.is_initialized and ir.is_connected
            if not connected:
                try:
                    ir.startup()
                    connected = ir.is_initialized and ir.is_connected
                except Exception:
                    connected = False

            if connected:
                ir.freeze_var_buffer_latest()
                self._process_tick(ir)
                state.iracing_connected = True
            else:
                # Not connected — update status and send a heartbeat frame
                state.iracing_connected = False
                if self._on_frame:
                    self._on_frame(self._build_status_frame())

            # Sleep for the remainder of the tick period
            elapsed   = time.monotonic() - tick_start
            sleep_for = POLL_INTERVAL - elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)

    def _process_tick(self, ir):
        """Read one telemetry sample and call on_frame."""
        # Throttle: prefer ThrottleRaw (pedal position) over Throttle (engine demand)
        _thr_raw = ir["ThrottleRaw"]
        throttle = _normalize_control(
            _thr_raw if _thr_raw is not None else (ir["Throttle"] or 0.0))
        brake     = _normalize_control(ir["Brake"]               or 0.0)
        speed     = float(ir["Speed"]                            or 0.0)  # m/s
        gear      = int(ir["Gear"]                               or 0)
        steering  = float(ir["SteeringWheelAngle"]               or 0.0)
        yaw_north = float(ir["YawNorth"]                         or 0.0)  # radians CW from N
        dist_pct  = float(ir["LapDistPct"]                       or 0.0)
        session_t = float(ir["SessionTime"]                      or 0.0)

        blap_delta   = float(ir["LapDeltaToBestLap"]    or 0.0)
        blap_ok      = bool(ir["LapDeltaToBestLap_OK"] or False)
        session_type = str(ir["SessionType"]            or "")

        state.session_type = session_type

        # Look up the reference lap values at this track position
        ref = state.get_ref_at_dist(dist_pct)

        frame = {
            "status": {
                "ibt_loaded":        state.ibt_loaded,
                "iracing_connected": True,
                "session_type":      session_type,
            },
            "live": {
                "throttle":     round(throttle,  4),
                "brake":        round(brake,     4),
                "gear":         gear,
                "speed":        round(speed,     2),
                "steering":     round(steering,  3),
                "yaw":          round(yaw_north, 4),
                "lap_dist_pct": round(dist_pct,  6),
                "session_time": round(session_t, 3),
            },
            "ref":  ref,
            "blap": {"delta": round(blap_delta, 3), "ok": blap_ok},
        }

        if self._on_frame:
            self._on_frame(frame)

    def _build_status_frame(self) -> dict:
        """Minimal frame sent when iRacing is not connected."""
        return {
            "status": {"ibt_loaded": state.ibt_loaded, "iracing_connected": False},
            "live":   None,
            "ref":    None,
            "blap":   None,
        }
