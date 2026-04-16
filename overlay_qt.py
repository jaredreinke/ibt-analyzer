"""
IBT Overlay — PyQt5/pyqtgraph always-on-top iRacing telemetry overlay.

Windows
-------
  SettingsWindow  — control panel: load IBT reference lap, tweak settings
  OverlayWindow   — scrolling/snapshot throttle, brake, and gear trace
  TrackMapWindow  — mini track map with speed-delta heat-map dots

Modes
-----
  Scroll   — traces scroll right to left in real time (like a scope)
  Snapshot — captures the braking zone after a throttle lift, freezes on
             the first sustained full-throttle straight that follows

How to run from source
-----------------------
  pip install pyirsdk PyQt5 pyqtgraph numpy
  python overlay_qt.py

How to build the exe
--------------------
  pyinstaller IBTOverlay.spec --clean
"""

import json
import os
import queue
import sys
from collections import deque

import numpy as np
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

import state
from ibt_parser import parse_ibt
from iracing_reader import IRacingReader


# ── Base directory ─────────────────────────────────────────────────────────────
# When running as a PyInstaller bundle (frozen exe) __file__ points inside a
# temporary extraction directory that is deleted on exit — we can't store user
# config there.  Use the folder that contains the exe instead.
# When running from source, use the folder that contains this script.

if getattr(sys, "frozen", False):
    # Running as compiled exe
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    # Running from source
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_CONFIG_PATH = os.path.join(_BASE_DIR, "overlay_config.json")


# ── Config helpers ─────────────────────────────────────────────────────────────

def _load_cfg() -> dict:
    """Load the JSON config file, returning {} if missing or corrupt."""
    try:
        with open(_CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_cfg(cfg: dict):
    """Persist the config dict to disk (silent on failure)."""
    try:
        with open(_CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass


def _save_win(key: str, x: int, y: int, w: int):
    """Save a window's position and width to the config file."""
    cfg = _load_cfg()
    cfg.setdefault("windows", {})[key] = {"x": x, "y": y, "w": w}
    _write_cfg(cfg)


def _save_settings():
    """Persist the current _settings dict to the config file."""
    cfg = _load_cfg()
    cfg["settings"] = dict(_settings)
    _write_cfg(cfg)


# ── App settings ───────────────────────────────────────────────────────────────

_settings: dict = {
    "mode":          "snapshot",   # "scroll" | "snapshot"
    "straight_thr":  1.00,         # throttle % that counts as full-throttle
    "straight_secs": 1.0,          # seconds of full-throttle to end a snapshot
    "bg_opacity":    60,           # 0-100 background opacity
    "locked":        False,        # when True, overlays cannot be moved/resized
    "practice_only": False,        # hide overlays during race/quali sessions
}

# Callbacks fired when the background opacity slider changes
_bg_callbacks: list = []

# Callbacks fired after a new IBT reference lap is successfully parsed
_ibt_loaded_callbacks: list = []


def _init_settings():
    """Load persisted settings from the config file, overwriting defaults."""
    saved = _load_cfg().get("settings", {})
    for k, v in saved.items():
        if k in _settings:
            _settings[k] = v


# Sessions where overlays are allowed (used when practice_only is True)
_ALLOWED_SESSIONS = {
    "offline testing", "practice", "short practice",
    "time trial", "hot lap", "lone qualify", "open qualify",
}


def _session_allowed() -> bool:
    """Return True if the current session type should show overlays."""
    if not _settings["practice_only"]:
        return True
    if not state.iracing_connected:
        return True  # not in iRacing at all — show so user can configure
    return state.session_type.lower() in _ALLOWED_SESSIONS


# ── pyqtgraph global config ────────────────────────────────────────────────────
pg.setConfigOptions(useOpenGL=False, antialias=True)


# ── Constants ──────────────────────────────────────────────────────────────────
SCROLL_BUF   = 2400    # scroll buffer length  = 40 s at 60 Hz
EMA_ALPHA    = 0.8     # EMA smoothing factor for throttle / brake traces
TIMER_MS     = 16      # Qt timer interval (~60 fps)
SNAP_BUF_LEN = 3600    # rolling snapshot window = 60 s at 60 Hz
PRE_LIFT_S   = 60      # samples before the throttle lift included in snapshot

# Throttle / brake trace colours  (R, G, B, A)
COLOR_THR     = ( 24, 177,  26, 255)   # live throttle  — solid green
COLOR_BRK     = (208,  20,  18, 255)   # live brake     — solid red
COLOR_THR_REF = ( 24, 177,  26,  60)   # ref throttle   — faint green fill
COLOR_BRK_REF = (208,  20,  18,  60)   # ref brake      — faint red fill


# ── App-level helpers ──────────────────────────────────────────────────────────

def _quit():
    """Quit the application cleanly."""
    QtWidgets.QApplication.instance().quit()


def _float_btn(text: str, parent, slot) -> QtWidgets.QPushButton:
    """Create a small overlay control button (gear, ×, etc.)."""
    btn = QtWidgets.QPushButton(text, parent)
    btn.setFixedSize(32, 18)
    btn.setStyleSheet("""
        QPushButton {
            background: rgba(255,255,255,30); color: rgba(255,255,255,160);
            border: none; font: bold 9px 'Courier New';
        }
        QPushButton:hover { background: rgba(255,255,255,80); color: white; }
    """)
    btn.clicked.connect(slot)
    return btn


# ── Drag handle (moves the overlay window) ────────────────────────────────────

class _DragButton(QtWidgets.QPushButton):
    """Draggable button that repositions its parent overlay window."""

    _STYLE = """
        QPushButton {
            background: rgba(255,255,255,30); color: rgba(255,255,255,160);
            border: none; font: bold 11px 'Courier New';
        }
        QPushButton:hover { background: rgba(255,255,255,80); color: white; }
    """

    def __init__(self, parent, window):
        super().__init__("\u28ff", parent)  # ⣿ drag icon
        self._window   = window
        self._drag_pos = None
        self.setFixedSize(32, 18)
        self.setStyleSheet(self._STYLE)
        self.setCursor(QtCore.Qt.SizeAllCursor)

    def mousePressEvent(self, e):
        if e.button() == QtCore.Qt.LeftButton and not _settings["locked"]:
            self._drag_pos = e.globalPos() - self._window.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag_pos and e.buttons() == QtCore.Qt.LeftButton and not _settings["locked"]:
            self._window.move(e.globalPos() - self._drag_pos)

    def mouseReleaseEvent(self, e):
        self._drag_pos = None


# ── Resize handle (right edge of the trace overlay) ───────────────────────────

class _ResizeHandle(QtWidgets.QWidget):
    """Thin draggable strip on the right edge of a window for horizontal resizing."""

    W     = 8    # handle width in pixels
    MIN_W = 300  # minimum allowed window width

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self._window  = parent_window
        self._drag_x  = None
        self._start_w = None
        self.setFixedWidth(self.W)
        self.setCursor(QtCore.Qt.SizeHorCursor)
        self.setStyleSheet("background: rgba(255,255,255,0);")
        self.raise_()

    def mousePressEvent(self, e):
        if e.button() == QtCore.Qt.LeftButton and not _settings["locked"]:
            self._drag_x  = e.globalPos().x()
            self._start_w = self._window.width()

    def mouseMoveEvent(self, e):
        if self._drag_x is not None and e.buttons() == QtCore.Qt.LeftButton and not _settings["locked"]:
            new_w = max(self.MIN_W, self._start_w + e.globalPos().x() - self._drag_x)
            self._window.resize(new_w, self._window.height())

    def mouseReleaseEvent(self, e):
        self._drag_x = self._start_w = None

    def enterEvent(self, e):
        if not _settings["locked"]:
            self.setStyleSheet("background: rgba(255,255,255,40);")

    def leaveEvent(self, e):
        self.setStyleSheet("background: rgba(255,255,255,0);")


# ── Settings window ────────────────────────────────────────────────────────────

class SettingsWindow(QtWidgets.QWidget):
    """
    Control panel — always visible in the taskbar.
    Lets the user load an IBT reference lap and tweak overlay settings.
    Closing this window quits the entire app.
    """

    _STYLE = """
        QWidget   { background: #1e1e1e; color: #dddddd;
                    font-family: 'Segoe UI', sans-serif; font-size: 12px; }
        QGroupBox { border: 1px solid #444; border-radius: 4px; margin-top: 8px;
                    font-weight: bold; padding: 8px; }
        QGroupBox::title { subcontrol-origin: margin; left: 8px; }
        QSlider::groove:horizontal { height: 4px; background: #444; border-radius: 2px; }
        QSlider::handle:horizontal { width: 12px; height: 12px; margin: -4px 0;
                                     background: #aaa; border-radius: 6px; }
        QSlider::sub-page:horizontal { background: #18b11a; border-radius: 2px; }
        QPushButton { background: #2d2d2d; color: #ddd; border: 1px solid #555;
                      border-radius: 3px; padding: 4px 10px; }
        QPushButton:hover  { background: #3a3a3a; }
        QPushButton:pressed { background: #1a1a1a; }
        QCheckBox { spacing: 6px; }
    """

    def __init__(self):
        super().__init__()
        self.setWindowTitle("IBT Overlay")
        self.setFixedSize(340, 420)
        self.setStyleSheet(self._STYLE)
        # Keep above other windows but show in the taskbar (regular title bar)
        self.setWindowFlags(QtCore.Qt.WindowStaysOnTopHint)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        # ── Reference lap (IBT file) ────────────────────────────────────
        ibt_grp = QtWidgets.QGroupBox("Reference Lap (IBT)")
        ibt_lay = QtWidgets.QVBoxLayout(ibt_grp)
        self._ibt_label = QtWidgets.QLabel("No file loaded")
        self._ibt_label.setStyleSheet("color: #777; font-size: 11px;")
        self._ibt_label.setWordWrap(True)
        ibt_btn = QtWidgets.QPushButton("Browse…")
        ibt_btn.clicked.connect(self._load_ibt)
        ibt_lay.addWidget(self._ibt_label)
        ibt_lay.addWidget(ibt_btn)
        layout.addWidget(ibt_grp)
        if state.ibt_loaded:
            self._update_ibt_label()

        # ── Display mode ────────────────────────────────────────────────
        mode_grp = QtWidgets.QGroupBox("Display Mode")
        m_lay    = QtWidgets.QHBoxLayout(mode_grp)
        self._scroll_rb   = QtWidgets.QRadioButton("Scroll")
        self._snapshot_rb = QtWidgets.QRadioButton("Snapshot")
        (self._scroll_rb if _settings["mode"] == "scroll" else self._snapshot_rb).setChecked(True)
        self._scroll_rb.toggled.connect(self._on_mode)
        m_lay.addWidget(self._scroll_rb)
        m_lay.addWidget(self._snapshot_rb)
        layout.addWidget(mode_grp)

        # ── Snapshot straight detection ─────────────────────────────────
        snap_grp = QtWidgets.QGroupBox("Snapshot — Straight Detection")
        s_lay    = QtWidgets.QFormLayout(snap_grp)
        s_lay.setVerticalSpacing(6)

        # Minimum throttle % to count as "full throttle" (end of snapshot)
        self._thr_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._thr_slider.setRange(50, 100)
        self._thr_slider.setValue(int(_settings["straight_thr"] * 100))
        self._thr_val = QtWidgets.QLabel(f"{int(_settings['straight_thr']*100)}%")
        self._thr_val.setFixedWidth(36)
        thr_row = QtWidgets.QHBoxLayout()
        thr_row.addWidget(self._thr_slider); thr_row.addWidget(self._thr_val)
        self._thr_slider.valueChanged.connect(self._on_thr)
        s_lay.addRow("Throttle threshold:", thr_row)

        # How many seconds at full throttle before the snapshot freezes
        self._dur_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._dur_slider.setRange(2, 16)
        self._dur_slider.setValue(int(_settings["straight_secs"] * 2))
        self._dur_val = QtWidgets.QLabel(f"{_settings['straight_secs']:.1f}s")
        self._dur_val.setFixedWidth(36)
        dur_row = QtWidgets.QHBoxLayout()
        dur_row.addWidget(self._dur_slider); dur_row.addWidget(self._dur_val)
        self._dur_slider.valueChanged.connect(self._on_dur)
        s_lay.addRow("Straight duration:", dur_row)

        layout.addWidget(snap_grp)

        # ── Display options ─────────────────────────────────────────────
        disp_grp = QtWidgets.QGroupBox("Display")
        d_lay    = QtWidgets.QFormLayout(disp_grp)
        d_lay.setVerticalSpacing(8)

        self._bg_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self._bg_slider.setRange(0, 100)
        self._bg_slider.setValue(_settings["bg_opacity"])
        self._bg_val = QtWidgets.QLabel(f"{_settings['bg_opacity']}%")
        self._bg_val.setFixedWidth(36)
        bg_row = QtWidgets.QHBoxLayout()
        bg_row.addWidget(self._bg_slider); bg_row.addWidget(self._bg_val)
        self._bg_slider.valueChanged.connect(self._on_bg)
        d_lay.addRow("Opacity:", bg_row)

        self._lock_cb = QtWidgets.QCheckBox("Lock overlay positions and sizes")
        self._lock_cb.setChecked(_settings["locked"])
        self._lock_cb.toggled.connect(self._on_lock)
        d_lay.addRow(self._lock_cb)

        self._practice_cb = QtWidgets.QCheckBox("Show during practice / testing only")
        self._practice_cb.setChecked(_settings["practice_only"])
        self._practice_cb.toggled.connect(self._on_practice)
        d_lay.addRow(self._practice_cb)

        layout.addWidget(disp_grp)
        layout.addStretch()

    # ── IBT loading ──────────────────────────────────────────────────────

    def _load_ibt(self):
        """Open a file browser, parse the selected IBT, notify listeners."""
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load Reference Lap", "", "IBT Files (*.ibt)")
        if not path:
            return
        try:
            parse_ibt(path)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "IBT Error", str(exc))
            return
        self._update_ibt_label()
        for cb in _ibt_loaded_callbacks:
            cb()

    def _update_ibt_label(self):
        """Show track, car, and lap time from the loaded IBT."""
        parts = []
        if state.track_name:
            parts.append(state.track_name)
        if state.car_name:
            parts.append(state.car_name)
        if state.ref_lap_time:
            m = int(state.ref_lap_time // 60)
            s = state.ref_lap_time % 60
            parts.append(f"{m}:{s:06.3f}")
        self._ibt_label.setText(" · ".join(parts) if parts else "Loaded")
        self._ibt_label.setStyleSheet("color: #18b11a; font-size: 11px;")

    # ── Settings slot handlers ───────────────────────────────────────────

    def _on_mode(self, scroll_on: bool):
        _settings["mode"] = "scroll" if scroll_on else "snapshot"
        _save_settings()

    def _on_thr(self, v: int):
        _settings["straight_thr"] = v / 100
        self._thr_val.setText(f"{v}%")
        _save_settings()

    def _on_dur(self, v: int):
        secs = v / 2
        _settings["straight_secs"] = secs
        self._dur_val.setText(f"{secs:.1f}s")
        _save_settings()

    def _on_bg(self, v: int):
        _settings["bg_opacity"] = v
        self._bg_val.setText(f"{v}%")
        for cb in _bg_callbacks:
            cb(v)
        _save_settings()

    def _on_lock(self, locked: bool):
        _settings["locked"] = locked
        _save_settings()

    def _on_practice(self, on: bool):
        _settings["practice_only"] = on
        _save_settings()

    def closeEvent(self, e):
        """Closing the settings panel quits the whole overlay."""
        _quit()
        super().closeEvent(e)


# ── Telemetry trace overlay ────────────────────────────────────────────────────

class OverlayWindow(QtWidgets.QWidget):
    """
    Frameless, always-on-top translucent window that draws the telemetry trace.

    Plots (all normalised 0–1 on the Y axis):
      - Live throttle    solid green
      - Live brake       solid red
      - Ref throttle     faint green fill
      - Ref brake        faint red fill
      - Live gear        solid blue line   (gear / 6)
      - Ref gear         dashed blue line  (gear / 6)

    Two modes
    ---------
    Scroll   — traces scroll right-to-left at 60 Hz
    Snapshot — freezes after each braking zone + subsequent full-throttle straight
    """

    def __init__(self, relays=None, settings_win=None):
        """
        Parameters
        ----------
        relays       : list of callables that receive every telemetry frame dict
                       (used to forward frames to TrackMapWindow etc.)
        settings_win : SettingsWindow instance to show when the gear icon is clicked
        """
        super().__init__()
        self._relays       = relays or []
        self._settings_win = settings_win

        # Frameless, always on top, hidden from taskbar (Tool flag)
        self.setWindowFlags(
            QtCore.Qt.FramelessWindowHint |
            QtCore.Qt.WindowStaysOnTopHint |
            QtCore.Qt.Tool
        )
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground)

        # Restore saved window position / width (support old top-level key too).
        # Validate that the saved position is actually on the primary screen —
        # if not (e.g. second monitor that no longer exists), use a safe default.
        cfg_all = _load_cfg()
        cfg = cfg_all.get("windows", {}).get("trace") or cfg_all.get("trace", {})
        w   = cfg.get("w", 800)
        self.resize(w, 120)
        screen = QtWidgets.QApplication.primaryScreen().availableGeometry()
        if "x" in cfg and 0 <= cfg["x"] < screen.width() and 0 <= cfg["y"] < screen.height():
            self.move(cfg["x"], cfg["y"])
        else:
            # Default: bottom-left, above the taskbar
            self.move(screen.x() + 50, screen.y() + screen.height() - 180)

        # Semi-transparent black background canvas
        self._canvas_wrap = QtWidgets.QWidget(self)
        self._canvas_wrap.setGeometry(0, 0, w, 120)
        self._apply_bg(_settings["bg_opacity"])
        _bg_callbacks.append(self._apply_bg)

        # pyqtgraph plot — no axes, no menus, fixed Y range 0–1
        self._pw = pg.PlotWidget(parent=self._canvas_wrap)
        self._pw.setBackground(None)
        self._pw.setGeometry(0, 0, w, 120)
        for axis in ("left", "bottom", "right", "top"):
            self._pw.hideAxis(axis)
        self._pw.setMouseEnabled(x=False, y=False)
        self._pw.setMenuEnabled(False)
        self._pw.getPlotItem().hideButtons()
        self._pw.setYRange(0, 1, padding=0)
        self._pw.setXRange(0, SCROLL_BUF - 1, padding=0)

        def _trace(color, width):
            """Convenience: create and add a PlotCurveItem."""
            item = pg.PlotCurveItem(pen=pg.mkPen(color=color, width=width), antialias=True)
            self._pw.addItem(item)
            return item

        # Reference traces (drawn behind live traces)
        self._ref_thr = _trace(COLOR_THR_REF, 2)
        self._ref_thr.setFillLevel(0)
        self._ref_thr.setBrush(pg.mkBrush(COLOR_THR_REF))
        self._ref_brk = _trace(COLOR_BRK_REF, 2)
        self._ref_brk.setFillLevel(0)
        self._ref_brk.setBrush(pg.mkBrush(COLOR_BRK_REF))

        # Live traces (drawn on top)
        self._live_thr = _trace(COLOR_THR, 2)
        self._live_brk = _trace(COLOR_BRK, 2)

        # Gear traces — normalised as gear/6 so they fit the 0-1 Y axis
        # Dashed blue = reference gear, solid blue = live gear
        self._ref_gear_line = pg.PlotCurveItem(
            pen=pg.mkPen(color=(0, 150, 255, 80), width=1.5,
                         style=QtCore.Qt.DashLine),
            antialias=True)
        self._pw.addItem(self._ref_gear_line)

        self._live_gear_line = pg.PlotCurveItem(
            pen=pg.mkPen(color=(0, 150, 255, 200), width=1.5),
            antialias=True)
        self._pw.addItem(self._live_gear_line)

        # Status label shown when iRacing is not connected
        self._status_label = pg.TextItem(
            "Waiting for iRacing\u2026", color=(180, 180, 180), anchor=(0.5, 0.5))
        self._status_label.setPos(SCROLL_BUF / 2, 0.5)
        self._pw.addItem(self._status_label)

        # Overlay control buttons (hidden until mouse hover)
        self._cfg_btn    = _float_btn("\u2699", self._canvas_wrap, self._open_settings)
        self._move_btn   = _DragButton(self._canvas_wrap, self)
        self._close_btn  = _float_btn("\u2715", self._canvas_wrap, _quit)
        self._resize_hdl = _ResizeHandle(self)
        self._cfg_btn.move(6, 5)
        for b in (self._cfg_btn, self._move_btn, self._close_btn):
            b.hide()

        # ── Scroll-mode ring buffers ───────────────────────────────────────
        self._thr_buf      = np.zeros(SCROLL_BUF, dtype=np.float32)
        self._brk_buf      = np.zeros(SCROLL_BUF, dtype=np.float32)
        self._ref_thr_buf  = np.zeros(SCROLL_BUF, dtype=np.float32)
        self._ref_brk_buf  = np.zeros(SCROLL_BUF, dtype=np.float32)
        self._gear_buf     = np.zeros(SCROLL_BUF, dtype=np.float32)
        self._ref_gear_buf = np.zeros(SCROLL_BUF, dtype=np.float32)

        # EMA state (exponential moving average smoothing)
        self._ema_thr = self._ema_brk = 0.0
        self._ema_ref_thr = self._ema_ref_brk = 0.0

        self._scroll_n = 0      # samples written so far (caps at SCROLL_BUF)
        self._has_ref  = False  # True once a ref lap is loaded and live

        # Gear hold state — iRacing briefly reports gear=0 during shifts;
        # we hold the last non-zero value to avoid false dips on the trace.
        self._last_live_gear = 0
        self._last_ref_gear  = 0

        # ── Snapshot state machine ─────────────────────────────────────────
        # Each entry: (ema_thr, ema_brk, ema_ref_thr, ema_ref_brk,
        #              dist_pct, speed_delta_kmh, live_gear_norm, ref_gear_norm)
        self._snap_buf     = deque(maxlen=SNAP_BUF_LEN)
        self._snap_state   = "idle"      # "idle" | "capturing"
        self._snap_count   = 0           # samples captured in current window
        self._straight_cnt = 0           # consecutive full-throttle samples

        # ── iRacing reader ────────────────────────────────────────────────
        self._q: queue.Queue = queue.Queue(maxsize=180)
        self._reader = IRacingReader(on_frame=self._enqueue)
        self._reader.start()

        # ── 60 Hz render timer ────────────────────────────────────────────
        self._timer = QtCore.QTimer()
        self._timer.timeout.connect(self._tick)
        self._timer.start(TIMER_MS)

        _ibt_loaded_callbacks.append(self._on_ibt_loaded)
        self.show()
        self._reposition_btns()

    # ── Background / button helpers ──────────────────────────────────────

    def _apply_bg(self, alpha: int):
        self._canvas_wrap.setStyleSheet(f"background: rgba(0,0,0,{alpha});")

    def _reposition_btns(self):
        w = self._canvas_wrap.width()
        self._close_btn.move(w - 36, 5)
        self._move_btn.move(w // 2 - 16, 5)

    def _show_btns(self, v: bool):
        show = v and not _settings["locked"]
        for b in (self._cfg_btn, self._move_btn, self._close_btn):
            b.setVisible(show)

    def enterEvent(self, e):
        super().enterEvent(e)
        self._show_btns(True)

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._show_btns(False)

    def _open_settings(self):
        if self._settings_win:
            self._settings_win.show()
            self._settings_win.raise_()

    def _on_ibt_loaded(self):
        """Called when the user loads a new IBT file — reset reference buffers."""
        self._ref_thr_buf[:] = 0
        self._ref_brk_buf[:] = 0
        self._ema_ref_thr = self._ema_ref_brk = 0.0
        self._has_ref = False
        self._ref_thr.clear()
        self._ref_brk.clear()

    # ── Thread relay ─────────────────────────────────────────────────────

    def _enqueue(self, frame: dict):
        """Called from the IRacingReader thread at 60 Hz; queues frame for the UI tick."""
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            pass
        # Forward to other windows (e.g. TrackMapWindow)
        for relay in self._relays:
            relay(frame)

    # ── Main tick (runs on the Qt main thread) ───────────────────────────

    def _tick(self):
        """Drain the frame queue and update the plot — called every TIMER_MS ms."""
        # Hide overlay during races / qualifying if practice_only is set
        if not _session_allowed():
            if self.isVisible():
                self.hide()
            return
        elif not self.isVisible():
            self.show()

        dirty = False  # True if scroll-mode buffers were updated this tick

        while True:
            try:
                frame = self._q.get_nowait()
            except queue.Empty:
                break

            live = frame.get("live")
            ref  = frame.get("ref")
            if not live:
                continue

            # ── Parse live telemetry ───────────────────────────────────
            thr        = float(live["throttle"])
            brk        = float(live["brake"])
            dist_pct   = float(live.get("lap_dist_pct", 0.0))
            live_speed = float(live.get("speed", 0.0))  # m/s

            # Hold last non-zero gear to hide the brief neutral during shifts
            raw_gear = max(0, int(live.get("gear", 0)))
            if raw_gear > 0:
                self._last_live_gear = raw_gear
            live_gear = self._last_live_gear

            # EMA smoothing on throttle / brake
            self._ema_thr = EMA_ALPHA * thr + (1 - EMA_ALPHA) * self._ema_thr
            self._ema_brk = EMA_ALPHA * brk + (1 - EMA_ALPHA) * self._ema_brk

            # ── Parse reference telemetry ──────────────────────────────
            ref_gear_val = live_gear  # fallback: show live gear when no ref
            speed_delta  = 0.0

            if ref:
                ref_spd     = float(ref.get("speed", live_speed))
                speed_delta = (live_speed - ref_spd) * 3.6  # m/s → km/h delta

                raw_ref_gear = max(0, int(ref.get("gear", 0)))
                if raw_ref_gear > 0:
                    self._last_ref_gear = raw_ref_gear
                ref_gear_val = self._last_ref_gear

                self._ema_ref_thr = EMA_ALPHA * float(ref.get("throttle", 0)) + (1 - EMA_ALPHA) * self._ema_ref_thr
                self._ema_ref_brk = EMA_ALPHA * float(ref.get("brake",    0)) + (1 - EMA_ALPHA) * self._ema_ref_brk
                self._has_ref = True

            # ── Append to the appropriate mode buffer ──────────────────
            if _settings["mode"] == "scroll":
                # Shift buffers left by one and append the latest sample
                self._thr_buf[:-1]      = self._thr_buf[1:]
                self._thr_buf[-1]       = self._ema_thr
                self._brk_buf[:-1]      = self._brk_buf[1:]
                self._brk_buf[-1]       = self._ema_brk
                self._gear_buf[:-1]     = self._gear_buf[1:]
                self._gear_buf[-1]      = live_gear / 6.0  # normalise to 0-1

                if self._has_ref:
                    self._ref_thr_buf[:-1]  = self._ref_thr_buf[1:]
                    self._ref_thr_buf[-1]   = self._ema_ref_thr
                    self._ref_brk_buf[:-1]  = self._ref_brk_buf[1:]
                    self._ref_brk_buf[-1]   = self._ema_ref_brk
                    self._ref_gear_buf[:-1] = self._ref_gear_buf[1:]
                    self._ref_gear_buf[-1]  = ref_gear_val / 6.0

                if self._scroll_n < SCROLL_BUF:
                    self._scroll_n += 1
                dirty = True

            else:
                # Snapshot mode — push one tuple per sample into the rolling deque
                self._snap_buf.append((
                    self._ema_thr,       # [0] live throttle (smoothed)
                    self._ema_brk,       # [1] live brake (smoothed)
                    self._ema_ref_thr,   # [2] ref throttle (smoothed)
                    self._ema_ref_brk,   # [3] ref brake (smoothed)
                    dist_pct,            # [4] track position 0-1
                    speed_delta,         # [5] live - ref speed in km/h
                    live_gear / 6.0,     # [6] live gear normalised
                    ref_gear_val / 6.0,  # [7] ref gear normalised
                ))
                if self._advance_snap_state(self._ema_brk, self._ema_thr):
                    self._render_snap()

        # ── Redraw scroll mode ─────────────────────────────────────────
        if dirty and _settings["mode"] == "scroll":
            vis = min(self._scroll_n, self.width())
            x   = np.arange(SCROLL_BUF - vis, SCROLL_BUF, dtype=np.int32)
            self._pw.setXRange(SCROLL_BUF - vis, SCROLL_BUF - 1, padding=0)
            self._live_thr.setData(x, self._thr_buf[-vis:])
            self._live_brk.setData(x, self._brk_buf[-vis:])
            self._live_gear_line.setData(x, self._gear_buf[-vis:])
            if self._has_ref:
                self._ref_thr.setData(x, self._ref_thr_buf[-vis:])
                self._ref_brk.setData(x, self._ref_brk_buf[-vis:])
                self._ref_gear_line.setData(x, self._ref_gear_buf[-vis:])
            self._status_label.setVisible(False)

    # ── Snapshot state machine ───────────────────────────────────────────

    def _advance_snap_state(self, brk: float, thr: float) -> bool:
        """
        Two-state machine: idle → capturing → idle.

        Returns True when a snapshot window is complete (i.e. the car has
        reached a sustained full-throttle straight after a braking event).
        """
        straight_samples = max(1, int(_settings["straight_secs"] * 60))
        straight_thr     = _settings["straight_thr"]

        if self._snap_state == "idle":
            # Wait for the driver to lift off throttle (braking zone start)
            if thr < straight_thr:
                self._snap_state   = "capturing"
                self._snap_count   = 1
                self._straight_cnt = 0

        elif self._snap_state == "capturing":
            self._snap_count += 1
            if thr >= straight_thr:
                # Counting consecutive full-throttle samples
                self._straight_cnt += 1
                if self._straight_cnt >= straight_samples:
                    # Enough full-throttle — the snapshot is complete
                    self._snap_state = "idle"
                    return True
            else:
                # Throttle dropped — reset the straight counter
                self._straight_cnt = 0

        return False

    def _render_snap(self):
        """Extract the current snapshot window and push it to the plot and shared state."""
        total = min(PRE_LIFT_S + self._snap_count, len(self._snap_buf))
        snap  = list(self._snap_buf)[-total:]
        n     = len(snap)
        x     = np.arange(n, dtype=np.int32)

        thr          = np.array([s[0] for s in snap], dtype=np.float32)
        brk          = np.array([s[1] for s in snap], dtype=np.float32)
        ref_thr      = np.array([s[2] for s in snap], dtype=np.float32)
        ref_brk      = np.array([s[3] for s in snap], dtype=np.float32)
        dists        = np.array([s[4] for s in snap], dtype=np.float32)
        speed_deltas = np.array([s[5] for s in snap], dtype=np.float32)
        live_gears   = np.array([s[6] for s in snap], dtype=np.float32)
        ref_gears    = np.array([s[7] for s in snap], dtype=np.float32)

        self._pw.setXRange(0, n - 1, padding=0.02)
        self._live_thr.setData(x, thr)
        self._live_brk.setData(x, brk)
        self._ref_thr.setData(x, ref_thr)
        self._ref_brk.setData(x, ref_brk)
        self._live_gear_line.setData(x, live_gears)
        self._ref_gear_line.setData(x, ref_gears)
        self._status_label.setVisible(False)

        # Publish snapshot data to shared state so TrackMapWindow can read it
        state.snap_dist_range  = (float(dists.min()), float(dists.max()))
        state.snap_speed_delta = np.column_stack([dists, speed_deltas])

    # ── Resize / move persistence ────────────────────────────────────────

    def moveEvent(self, e):
        super().moveEvent(e)
        p = self.pos()
        _save_win("trace", p.x(), p.y(), self.width())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        w = self.width()
        self._canvas_wrap.setGeometry(0, 0, w, 120)
        self._pw.setGeometry(0, 0, w, 120)
        self._resize_hdl.setGeometry(w - _ResizeHandle.W, 0, _ResizeHandle.W, 120)
        self._reposition_btns()
        p = self.pos()
        _save_win("trace", p.x(), p.y(), w)


# ── Track map overlay ──────────────────────────────────────────────────────────

class TrackMapWindow(QtWidgets.QWidget):
    """
    Frameless, always-on-top mini track map.

    Displays:
      - Gray base line   — the full reference lap track shape
      - Coloured dots    — speed delta heat map over the last snapshot zone
                           (green = faster, red = slower, ±10 km/h = full colour)
      - White dot        — current car position on the reference line
    """

    _SIZE = 300  # default width/height in pixels (always square)

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            QtCore.Qt.FramelessWindowHint |
            QtCore.Qt.WindowStaysOnTopHint |
            QtCore.Qt.Tool
        )
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground)

        cfg_all = _load_cfg()
        cfg  = cfg_all.get("windows", {}).get("trackmap") or cfg_all.get("trackmap", {})
        size = cfg.get("w", self._SIZE)
        self.resize(size, size)
        screen = QtWidgets.QApplication.primaryScreen().geometry()
        if "x" in cfg and 0 <= cfg["x"] < screen.width() and 0 <= cfg["y"] < screen.height():
            self.move(cfg["x"], cfg["y"])
        else:
            # Default: bottom-right corner, above the taskbar
            self.move(screen.width() - size - 50, screen.height() - size - 60)

        self._canvas_wrap = QtWidgets.QWidget(self)
        self._canvas_wrap.setGeometry(0, 0, size, size)
        self._apply_bg(_settings["bg_opacity"])
        _bg_callbacks.append(self._apply_bg)

        self._pw = pg.PlotWidget(parent=self._canvas_wrap)
        self._pw.setBackground(None)
        self._pw.setGeometry(0, 0, size, size)
        for axis in ("left", "bottom", "right", "top"):
            self._pw.hideAxis(axis)
        self._pw.setMouseEnabled(x=False, y=False)
        self._pw.setMenuEnabled(False)
        self._pw.getPlotItem().hideButtons()
        self._pw.setAspectLocked(True)  # keep track shape proportional

        # Full track outline — drawn once after IBT load
        self._track_base = pg.PlotCurveItem(
            pen=pg.mkPen(color=(160, 160, 160, 60), width=3), antialias=True)
        self._pw.addItem(self._track_base)

        # Speed delta dots — redrawn after each snapshot
        self._speed_scatter = pg.ScatterPlotItem(size=5, pen=None)
        self._pw.addItem(self._speed_scatter)

        # White car position dot
        self._car_dot = pg.ScatterPlotItem(
            size=12,
            pen=pg.mkPen(color=(0, 0, 0, 200), width=2),
            brush=pg.mkBrush(255, 255, 255, 240))
        self._pw.addItem(self._car_dot)

        self._status_label = pg.TextItem(
            "Load IBT\nfor track map", color=(160, 160, 160), anchor=(0.5, 0.5))
        self._status_label.setPos(0, 0)
        self._pw.addItem(self._status_label)

        # Control buttons (hidden until hover)
        self._move_btn  = _DragButton(self._canvas_wrap, self)
        self._close_btn = _float_btn("\u2715", self._canvas_wrap, _quit)
        self._move_btn.hide()
        self._close_btn.hide()
        self._reposition_btns()

        # Track which IBT version and snapshot we last rendered
        self._ibt_ver_drawn    = -1
        self._snap_range_drawn = None

        self._q: queue.Queue = queue.Queue(maxsize=180)
        self._timer = QtCore.QTimer()
        self._timer.timeout.connect(self._tick)
        self._timer.start(TIMER_MS)

        self.show()

    def _apply_bg(self, alpha: int):
        self._canvas_wrap.setStyleSheet(f"background: rgba(0,0,0,{alpha});")

    def _reposition_btns(self):
        w = self._canvas_wrap.width()
        self._close_btn.move(w - 36, 5)
        self._move_btn.move(w // 2 - 16, 5)

    def _show_btns(self, v: bool):
        show = v and not _settings["locked"]
        self._move_btn.setVisible(show)
        self._close_btn.setVisible(show)

    def enterEvent(self, e):
        super().enterEvent(e)
        self._show_btns(True)

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._show_btns(False)

    def enqueue(self, frame: dict):
        """Relay callback — receives frames forwarded by OverlayWindow."""
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            pass

    # ── Track drawing helpers ────────────────────────────────────────────

    @staticmethod
    def _delta_to_brushes(deltas: np.ndarray) -> list:
        """
        Map an array of speed deltas (km/h) to pyqtgraph brush colours.

        0 km/h → white   |  +10 km/h → full green   |  -10 km/h → full red
        Values are clamped at ±10 km/h.
        """
        t = np.clip(deltas / 10.0, -1.0, 1.0)
        r = np.empty(len(t), dtype=np.float32)
        g = np.empty(len(t), dtype=np.float32)
        b = np.empty(len(t), dtype=np.float32)
        pos = t >= 0
        neg = ~pos
        # Faster than ref: blend white → green
        r[pos] = 255 - t[pos]  * (255 - 24)
        g[pos] = 255 - t[pos]  * (255 - 177)
        b[pos] = 255 - t[pos]  * (255 - 26)
        # Slower than ref: blend white → red
        tn = -t[neg]
        r[neg] = 255 - tn * (255 - 208)
        g[neg] = 255 - tn * (255 - 20)
        b[neg] = 255 - tn * (255 - 18)
        return [pg.mkBrush(int(r[i]), int(g[i]), int(b[i]), 220) for i in range(len(t))]

    def _draw_track(self):
        """Render the full track outline from the reference lap dead-reckoned XY data."""
        x = state.ref_track_x
        y = state.ref_track_y
        # Close the loop by appending the first point
        self._track_base.setData(
            np.append(x, x[0]).astype(np.float32),
            np.append(y, y[0]).astype(np.float32))
        self._status_label.setVisible(False)
        self._ibt_ver_drawn    = state.ibt_version
        self._snap_range_drawn = None
        self._speed_scatter.clear()

    def _draw_speed_delta(self):
        """
        Colour each track point in the snapshot range by speed delta.
        Looks up the nearest snapshot sample for each reference track point.
        """
        data = state.snap_speed_delta
        if data is None or state.ref_track_x is None:
            return

        snap_dist  = data[:, 0]
        snap_delta = data[:, 1]
        dist       = state.ref_lap_dist_pct
        x          = state.ref_track_x
        y          = state.ref_track_y
        d_min, d_max = state.snap_dist_range

        # Select the track points that fall within the snapshot dist range
        # Handle wrap-around (e.g. 0.95 → 0.05 crossing the start line)
        mask = ((dist >= d_min) & (dist <= d_max) if d_max >= d_min
                else (dist >= d_min) | (dist <= d_max))
        if mask.sum() < 2:
            return

        pts_x = x[mask]
        pts_y = y[mask]
        pts_d = dist[mask]

        # Map each track point to its nearest snapshot delta value
        idx = np.clip(np.searchsorted(snap_dist, pts_d), 0, len(snap_delta) - 1)
        self._speed_scatter.setData(
            x=pts_x.tolist(), y=pts_y.tolist(),
            brush=self._delta_to_brushes(snap_delta[idx]),
            size=5, pen=None)

    def _zoom_to_range(self, d_min: float, d_max: float):
        """Zoom the plot to show just the snapshot zone (plus a small margin)."""
        dist   = state.ref_lap_dist_pct
        x      = state.ref_track_x
        y      = state.ref_track_y
        mask   = ((dist >= d_min) & (dist <= d_max) if d_max >= d_min
                  else (dist >= d_min) | (dist <= d_max))
        margin = int(len(dist) * 0.02)
        i_min  = max(0, np.argmax(mask) - margin)
        i_max  = min(len(dist) - 1, len(dist) - 1 - np.argmax(mask[::-1]) + margin)
        mask[i_min:i_max] = True
        if mask.sum() < 2:
            return
        sx, sy = x[mask], y[mask]
        rng  = max(sx.max() - sx.min(), sy.max() - sy.min(), 1.0)
        cx   = (sx.max() + sx.min()) / 2
        cy   = (sy.max() + sy.min()) / 2
        half = rng / 2 + rng * 0.05
        self._pw.setXRange(cx - half, cx + half, padding=0)
        self._pw.setYRange(cy - half, cy + half, padding=0)

    def _zoom_full(self):
        """Zoom out to show the entire track."""
        x, y = state.ref_track_x, state.ref_track_y
        rng  = max(x.max() - x.min(), y.max() - y.min(), 1.0)
        cx   = (x.max() + x.min()) / 2
        cy   = (y.max() + y.min()) / 2
        half = rng / 2 + rng * 0.02
        self._pw.setXRange(cx - half, cx + half, padding=0)
        self._pw.setYRange(cy - half, cy + half, padding=0)

    # ── Tick ─────────────────────────────────────────────────────────────

    def _tick(self):
        """Update the track map — called every TIMER_MS ms."""
        if not _session_allowed():
            if self.isVisible():
                self.hide()
            return
        elif not self.isVisible():
            self.show()

        # Redraw track outline when a new IBT is loaded
        if state.ibt_version != self._ibt_ver_drawn and state.ref_track_x is not None:
            self._draw_track()
            self._zoom_full()

        # Redraw speed delta when snapshot changes
        if (self._ibt_ver_drawn >= 0
                and state.ref_track_x is not None
                and state.snap_dist_range != self._snap_range_drawn):
            self._snap_range_drawn = state.snap_dist_range
            if state.snap_dist_range is not None and state.snap_speed_delta is not None:
                self._draw_speed_delta()
                self._zoom_to_range(*state.snap_dist_range)
            else:
                self._speed_scatter.clear()
                self._zoom_full()

        # Move the car dot to the current track position
        latest_dist = None
        while True:
            try:
                frame = self._q.get_nowait()
            except queue.Empty:
                break
            live = frame.get("live")
            if live:
                latest_dist = float(live["lap_dist_pct"])

        if latest_dist is not None and self._ibt_ver_drawn >= 0:
            idx = min(
                int(np.searchsorted(state.ref_lap_dist_pct, latest_dist)),
                len(state.ref_track_x) - 1)
            self._car_dot.setData(
                [state.ref_track_x[idx]], [state.ref_track_y[idx]])

    # ── Resize / move persistence ────────────────────────────────────────

    def moveEvent(self, e):
        super().moveEvent(e)
        p = self.pos()
        _save_win("trackmap", p.x(), p.y(), self.width())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        s = self.width()
        self.resize(s, s)  # keep square
        self._canvas_wrap.setGeometry(0, 0, s, s)
        self._pw.setGeometry(0, 0, s, s)
        self._reposition_btns()
        p = self.pos()
        _save_win("trackmap", p.x(), p.y(), s)


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)  # _quit() manages shutdown explicitly

    _init_settings()

    settings_win = SettingsWindow()
    settings_win.show()

    track_win = TrackMapWindow()

    # OverlayWindow owns the IRacingReader and relays frames to TrackMapWindow
    trace_win = OverlayWindow(
        relays=[track_win.enqueue],
        settings_win=settings_win)

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
