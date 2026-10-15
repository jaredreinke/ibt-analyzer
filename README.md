# IBT Overlay

Real-time iRacing telemetry overlays — throttle/brake trace comparison and track map — rendered on top of your sim using a single portable exe.

## Download

**[⬇ Download IBTOverlay.exe](https://github.com/jaredreinke/ibt-analyzer/releases/latest/download/IBTOverlay.exe)**

No Python required. Just download and run.

---

## What it shows

- **Throttle/Brake Trace** — overlays your current inputs against a saved reference lap, aligned by track position
- **Track Map** — dead-reckoned from speed + yaw, with a dot showing your current position

Both windows are transparent, always-on-top, and draggable anywhere on screen.

## Quick start

1. Download `IBTOverlay.exe` from the link above
2. Double-click to launch — a settings panel appears
3. Load a reference lap: click **Load IBT** and pick a `.ibt` file from your iRacing data folder  
   (`Documents\iRacing\telemetry\`)
4. Start iRacing — the overlays appear automatically

## Settings

| Setting | Description |
|---|---|
| Mode | `snapshot` captures a comparison window each time you brake hard after full throttle |
| Straight threshold | Throttle % that counts as "full throttle" for snapshot detection |
| Straight seconds | How long you must hold throttle before a snapshot triggers |
| Opacity | Background opacity of the overlay windows |
| Lock windows | Prevents accidental dragging |
| Practice only | Show overlays in practice sessions only (default: off) |

Window positions are saved automatically to `overlay_config.json` next to the exe.

## Requirements

- Windows 10/11
- iRacing (for live overlay mode)
- Any `.ibt` telemetry file (for reference lap)

## Building from source

```bash
pip install -r requirements.txt
pip install pyinstaller
pyinstaller IBTOverlay.spec --clean
```

Output: `dist\IBTOverlay.exe`
