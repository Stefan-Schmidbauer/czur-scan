# CZUR Scan

A simple scanner app for **CZUR document cameras on Linux**: live preview,
adjustable crop frame, rotation, color modes, automatic page straightening and
multi-page PDF – in one window, without the vendor software.

![CZUR Scan](assets/screenshots/czur-scan.png)

## Features

- **Live preview** at low CPU load, full camera resolution for the scan itself
- **Crop frame** – drag edges or corners, move it, or draw a new one; it is
  remembered between sessions
- **Rotation** in 90° steps
- **Color, Gray or Black & White** – B&W uses an adaptive threshold that copes
  with uneven lighting
- **Straighten page** – finds a light page on a dark mat and corrects
  perspective (needs OpenCV, included in the standard installation)
- **PNG, JPEG or PDF** – collect several scans into one PDF, optionally fitted
  to A3, A4, A5, Letter or Legal
- **Automatic file names** (`scan.png`, `scan_2.png`, …), the next name is shown
  before you scan
- **Keyboard and remote control** – scan with Space/Enter/F9, or from a
  Stream Deck or any hotkey tool via `--scan`

## Supported cameras

Tested with a CZUR ET24 series camera (V4L2 name `ET24A`). Other CZUR models
that provide an MJPEG video stream should work as well. The camera is detected
by its device name (`ET24` or `CZUR`); any other V4L2 camera can be used by
passing its device, e.g. `./start.sh /dev/video4`.

## Requirements

- Linux with X11 or Wayland (XWayland)
- Debian/Ubuntu-based distribution for the automated installer
- Python 3.10+, `python3-tk`, `python3-venv`, `ffmpeg` (the installer checks
  these and tells you what to install)

## Installation

```bash
git clone https://github.com/Stefan-Schmidbauer/czur-scan.git
cd czur-scan
./install.py
```

The installer is based on [Quickstrap](https://github.com/Stefan-Schmidbauer/quickstrap)
and asks for a profile:

| Profile                   | Description                                                      |
| ------------------------- | ---------------------------------------------------------------- |
| **standard** (recommended) | Includes OpenCV for page straightening and better B&W (~60 MB)  |
| **minimal**               | Without OpenCV – no page straightening, simpler B&W mode         |

It creates a virtual environment in the project folder and adds
**CZUR Scan** to your application menu.

## Usage

Start CZUR Scan from the application menu or with:

```bash
./start.sh
```

1. Place the document under the camera and drag the red frame around it.
2. Choose color mode and output format on the right.
3. Press **SCAN** (or Space / Enter / F9).

In **PDF** mode every scan adds a page; press **Save** next to the page count
(Ctrl+S) when the document is complete. Click the thumbnail next to the SCAN
button to open the last scan.

### Keyboard shortcuts

| Keys                | Action                 |
| ------------------- | ---------------------- |
| Space / Enter / F9  | Scan                   |
| Ctrl+S              | Save collected PDF     |
| Ctrl+O              | Open scan folder       |
| Ctrl+← / Ctrl+→     | Rotate left / right    |
| Ctrl+0              | Reset crop             |
| F1                  | Show keyboard shortcuts |
| Ctrl+Q              | Quit                   |

### Remote control (Stream Deck, hotkeys)

A second call talks to the running window:

```bash
./start.sh --scan       # scan
./start.sh --save-pdf   # save the collected PDF
./start.sh              # bring the window to the front
```

Bind these commands to a Stream Deck button or a global hotkey of your desktop.
Matching Stream Deck icons are in [`assets/icons/streamdeck/`](assets/icons/streamdeck/).

### Settings

Scans are saved to `Scans` in your documents folder (e.g. `~/Documents/Scans`,
localized like `~/Dokumente/Scans`) unless you choose another folder with the
**…** button. The folder is created on the first scan.

All settings (resolution, crop frame, folder, file name, format, …) are saved
automatically in `~/.config/czur-scan/settings.json`.

## Uninstall

```bash
./install.py --uninstall
```

Removes the virtual environment and the menu entry. Your settings in
`~/.config/czur-scan/` and your scans are kept.

## Troubleshooting

- **"No CZUR camera found"** – check that the camera shows up with
  `ls /sys/class/video4linux/*/name` or `v4l2-ctl --list-devices`, then pass
  the device: `./start.sh /dev/videoN`.
- **Preview stays black or stops** – another program may be using the camera.
  Close it and restart CZUR Scan.
- **Page straightening does nothing** – it needs a clear contrast: a light page
  on a dark background. If no page is found, the crop frame is used.

## License

[MIT](LICENSE) © 2026 Stefan Schmidbauer

Private project, not part of any commercial offering; provided free of charge and as is, without warranty or support commitment.

CZUR is a trademark of its owner. This project is not affiliated with or
endorsed by CZUR.
