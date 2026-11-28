#!/usr/bin/env python3
"""CZUR Scan - scanner app for CZUR document cameras on Linux.

Live preview, adjustable crop frame, full-resolution capture to PNG, JPEG
or multi-page PDF. Needs Tk, Pillow and ffmpeg; OpenCV is optional.
"""

import io
import json
import os
import platform
import re
import socket
import subprocess
import tempfile
import sys
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

import PIL
from PIL import Image, ImageOps

try:                       # optional: page detection and better B&W
    import cv2
    import numpy as np
except ImportError:
    cv2 = None

APP_NAME = "CZUR Scan"


def git_version():
    """Version from the git tag of this checkout, e.g. tag v1.2.0 -> '1.2.0'.

    Between releases git describe adds the commits since the tag
    ('1.2.0-3-gabc1234'); '-dirty' marks local changes. Without git or tags
    the version is 'dev'.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "describe",
             "--tags", "--match", "v[0-9]*", "--dirty"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "dev"
    tag = out.stdout.strip()
    return tag[1:] if out.returncode == 0 and tag else "dev"


__version__ = git_version()
AUTHOR = "Stefan Schmidbauer"
PROJECT_URL = "https://github.com/Stefan-Schmidbauer/czur-scan"
ICON_DIR = Path(__file__).resolve().parent / "assets" / "icons"

CONFIG_FILE = Path.home() / ".config" / "czur-scan" / "settings.json"
DEVICE_NAMES = ("ET24", "CZUR")   # substrings of the V4L2 device name
PREVIEW_FPS = 10                 # keep CPU load low
PREVIEW_START = (1000, 750)      # initial preview area; follows the window
PREVIEW_MIN = (320, 240)         # smallest preview area
RESIZE_DELAY = 250               # ms after the last resize to restart ffmpeg
WARMUP_FRAMES = 5                # frames dropped before the scan (exposure)
JPEG_QUALITY = 95
EDGE_TOLERANCE = 10              # px around a crop line that grabs it
MIN_CROP = 0.03                  # minimum crop size (fraction of image)
PDF_DPI = 300                    # page size metadata in PDFs
THUMB_SIZE = (144, 108)         # "last scan" preview

# Clockwise rotation in degrees -> PIL transpose / ffmpeg filter
PIL_ROTATE = {90: Image.Transpose.ROTATE_270,
              180: Image.Transpose.ROTATE_180,
              270: Image.Transpose.ROTATE_90}
FFMPEG_ROTATE = {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}
COLOR_MODES = (("color", "Color"), ("gray", "Gray"), ("bw", "B&W"))
# PDF paper sizes in mm (portrait); "Auto" keeps the scan size.
PAPER_SIZES = {"Auto": None, "A3": (297, 420), "A4": (210, 297),
               "A5": (148, 210), "Letter": (215.9, 279.4),
               "Legal": (215.9, 355.6)}
# Remote control: "czur_scan.py --scan" tells the running instance to scan.
SOCKET_PATH = Path(os.environ.get("XDG_RUNTIME_DIR",
                                  tempfile.gettempdir())) / "czur-scan.sock"

# Colors of the UI theme
BG = "#f4f5f7"            # window
SURFACE = "#ffffff"       # entries, buttons
BORDER = "#d3d8df"
HOVER = "#e8edf4"
FG = "#1f2933"
MUTED = "#6b7785"
ACCENT = "#2563eb"
ACCENT_DARK = "#1d4ed8"
SCAN_GREEN = "#16a34a"
SCAN_GREEN_DARK = "#15803d"
DISABLED = "#a7b0bb"
PREVIEW_BG = "#1b1f24"
CROP_COLOR = "#ff4d4f"
STATUS_BG = "#e6e9ee"

SHORTCUTS = (("Space / Enter / F9", "Scan"),
             ("Ctrl+S", "Save collected PDF"),
             ("Ctrl+O", "Open scan folder"),
             ("Ctrl+←  /  Ctrl+→", "Rotate left / right"),
             ("Ctrl+0", "Reset crop"),
             ("F1", "Keyboard shortcuts"),
             ("Ctrl+Q", "Quit"))
REMOTE_HELP = ("czur_scan.py --scan       scan in the running window\n"
               "czur_scan.py --save-pdf   save the collected PDF\n"
               "(via ./start.sh when installed with Quickstrap)")


def send_command(command):
    """Send a command to a running instance. True if one received it."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(str(SOCKET_PATH))
            s.sendall(command.encode())
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Camera helpers
# --------------------------------------------------------------------------

def find_device():
    """Return the capture node of the first CZUR camera, or None."""
    nodes = sorted(Path("/sys/class/video4linux").glob("video*"),
                   key=lambda p: int(p.name[5:]))
    for node in nodes:
        try:
            name = (node / "name").read_text().strip()
            index = (node / "index").read_text().strip()
        except OSError:
            continue
        if index == "0" and any(n in name.upper() for n in DEVICE_NAMES):
            return f"/dev/{node.name}"
    return None


def device_name(device):
    """V4L2 name of a device node, e.g. 'ET24A', or '' if unknown."""
    try:
        return (Path("/sys/class/video4linux") / Path(device).name
                / "name").read_text().strip()
    except OSError:
        return ""


def list_resolutions(device):
    """Return MJPEG resolutions as (w, h), largest first."""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-f", "v4l2", "-list_formats", "all",
         "-i", device],
        capture_output=True, text=True).stderr
    for line in out.splitlines():
        if "mjpeg" in line.lower():
            # The line starts with "[video4linux2,v4l2 @ 0x...]"; the sizes
            # follow the last colon.
            sizes = {(int(w), int(h)) for w, h in
                     re.findall(r"\b(\d+)x(\d+)\b", line.rsplit(":", 1)[-1])}
            return sorted(sizes, key=lambda s: s[0] * s[1], reverse=True)
    return []


def split_jpegs(data):
    """Split a concatenated MJPEG stream into single JPEG frames."""
    frames, start = [], data.find(b"\xff\xd8")
    while start != -1:
        end = data.find(b"\xff\xd9", start)
        if end == -1:
            break
        frames.append(data[start:end + 2])
        start = data.find(b"\xff\xd8", end + 2)
    return frames


def open_path(target):
    """Open a file, folder or URL with the desktop's default program."""
    subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def documents_dir():
    """The user's (localized) documents folder, e.g. ~/Documents or ~/Dokumente."""
    try:
        out = subprocess.run(["xdg-user-dir", "DOCUMENTS"],
                             capture_output=True, text=True).stdout.strip()
        if out and Path(out).is_dir() and Path(out) != Path.home():
            return Path(out)
    except OSError:
        pass
    return Path.home() / "Documents"


def next_filename(folder, name, ext):
    """name.ext for the first scan, then name_2.ext, name_3.ext, ..."""
    pattern = re.compile(rf"^{re.escape(name)}(?:_(\d+))?\.(png|jpe?g|pdf)$",
                         re.IGNORECASE)
    highest = 0
    for f in Path(folder).iterdir() if Path(folder).is_dir() else []:
        m = pattern.match(f.name)
        if m:
            highest = max(highest, int(m.group(1)) if m.group(1) else 1)
    if highest == 0:
        return Path(folder) / f"{name}.{ext}"
    return Path(folder) / f"{name}_{highest + 1}.{ext}"


# --------------------------------------------------------------------------
# Image processing
# --------------------------------------------------------------------------

def rotate_crop(crop, degrees):
    """Rotate a crop box (fractions) clockwise together with the image."""
    x0, y0, x1, y1 = crop
    for _ in range((degrees // 90) % 4):
        x0, y0, x1, y1 = 1.0 - y1, x0, 1.0 - y0, x1
    return [x0, y0, x1, y1]


def order_corners(pts):
    """Order 4 points as top-left, top-right, bottom-right, bottom-left."""
    s = pts.sum(axis=1)
    d = pts[:, 1] - pts[:, 0]
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)],
                     pts[np.argmax(s)], pts[np.argmax(d)]], dtype="float32")


def find_quad(contour):
    """Approximate a contour's convex hull by 4 corners, or None."""
    hull = cv2.convexHull(contour)
    perimeter = cv2.arcLength(hull, True)
    for eps in np.linspace(0.01, 0.1, 19):
        approx = cv2.approxPolyDP(hull, eps * perimeter, True)
        if len(approx) == 4:
            return approx.reshape(4, 2).astype("float32")
    return None


def detect_page(img):
    """Find a page and straighten it (needs OpenCV).

    Works best with a light page on a dark background. Returns the warped
    page as a PIL image, or None if no page was found.
    """
    rgb = np.array(img.convert("RGB"))
    scale = 1000 / max(rgb.shape[:2])
    small = cv2.resize(rgb, None, fx=scale, fy=scale,
                       interpolation=cv2.INTER_AREA)
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (7, 7), 0)
    h, w = gray.shape

    # The page is the largest bright area. Edge detection is not used on
    # purpose: it picks up tables and boxes inside the document.
    _, bright = cv2.threshold(gray, 0, 255,
                              cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = cv2.morphologyEx(bright, cv2.MORPH_OPEN,
                              np.ones((9, 9), np.uint8))
    contours, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    # A page reaching past the crop frame is fine: it is cut at the frame.
    quad = find_quad(max(contours, key=cv2.contourArea))
    if quad is None or cv2.contourArea(quad) < 0.2 * h * w:
        return None

    tl, tr, br, bl = corners = order_corners(quad / scale)
    pw = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    ph = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    target = np.array([[0, 0], [pw - 1, 0], [pw - 1, ph - 1], [0, ph - 1]],
                      dtype="float32")
    matrix = cv2.getPerspectiveTransform(corners, target)
    return Image.fromarray(cv2.warpPerspective(rgb, matrix, (pw, ph),
                                               flags=cv2.INTER_CUBIC))


def apply_color(img, mode):
    if mode == "gray":
        return img.convert("L")
    if mode == "bw":
        gray = img.convert("L")
        if cv2 is not None:
            # adaptive threshold copes with uneven lighting
            block = max(gray.size) // 40 | 1
            bw = cv2.adaptiveThreshold(np.array(gray), 255,
                                       cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                       cv2.THRESH_BINARY, block, 15)
            return Image.fromarray(bw).convert("1", dither=Image.Dither.NONE)
        gray = ImageOps.autocontrast(gray, cutoff=1)
        return gray.point(lambda v: 255 if v > 150 else 0).convert(
            "1", dither=Image.Dither.NONE)
    return img.convert("RGB")


def save_image(img, path, fmt):
    if fmt == "png":
        img.save(path, "PNG", optimize=img.mode == "1")
    else:
        if img.mode == "1":
            img = img.convert("L")
        img.save(path, "JPEG", quality=JPEG_QUALITY, subsampling=0)


def fit_to_paper(img, paper_mm, dpi=PDF_DPI):
    """Scale img to fit the paper (keeping its aspect), centered on white.

    The page is turned to landscape when the image is landscape.
    """
    pw, ph = (round(mm / 25.4 * dpi) for mm in paper_mm)
    if (img.width > img.height) != (pw > ph):
        pw, ph = ph, pw
    scale = min(pw / img.width, ph / img.height)
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    # resize "1" images in gray to avoid ugly scaling, then back to 1 bit
    src = img.convert("L") if img.mode == "1" else img
    resized = src.resize(size, Image.Resampling.LANCZOS)
    if img.mode == "1":
        resized = resized.point(lambda v: 255 if v > 127 else 0).convert(
            "1", dither=Image.Dither.NONE)
    white = 1 if img.mode == "1" else (255 if img.mode == "L"
                                       else (255, 255, 255))
    page = Image.new(img.mode, (pw, ph), white)
    page.paste(resized, ((pw - size[0]) // 2, (ph - size[1]) // 2))
    return page


def thumbnail_ppm(img):
    """Small preview as PPM bytes (tk.PhotoImage needs no ImageTk then).

    The whole image is fitted into a fixed THUMB_SIZE box, so the SCAN
    button next to it does not change its width with the page format.
    """
    thumb = img.convert("RGB")
    thumb.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
    box = Image.new("RGB", THUMB_SIZE, SURFACE)
    box.paste(thumb, ((THUMB_SIZE[0] - thumb.width) // 2,
                      (THUMB_SIZE[1] - thumb.height) // 2))
    buf = io.BytesIO()
    box.save(buf, "PPM")
    return buf.getvalue()


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------

class ScannerApp:
    def __init__(self, root, device):
        self.root = root
        self.device = device
        self.resolutions = list_resolutions(device)
        if not self.resolutions:
            raise RuntimeError(f"No MJPEG resolutions found on {device}")

        cfg = self.load_config()
        self.crop = cfg.get("crop", [0.0, 0.0, 1.0, 1.0])

        self.res_labels = [f"{w} × {h}  ({w * h / 1e6:.1f} MP)"
                           for w, h in self.resolutions]
        res = tuple(cfg.get("resolution", self.resolutions[0]))
        if res not in self.resolutions:
            res = self.resolutions[0]

        self.var_res = tk.StringVar(
            value=self.res_labels[self.resolutions.index(res)])
        self.var_fmt = tk.StringVar(value=cfg.get("format", "png"))
        self.var_folder = tk.StringVar(
            value=cfg.get("folder", str(documents_dir() / "Scans")))
        self.var_name = tk.StringVar(value=cfg.get("name", "scan"))
        self.var_status = tk.StringVar(value="Starting preview ...")
        self.var_crop = tk.StringVar()
        # Always start unrotated; older configs stored the crop rotated.
        self.rotation = 0
        self.crop = rotate_crop(self.crop, -cfg.get("rotation", 0) % 360)
        self.var_rot = tk.StringVar()
        self.var_color = tk.StringVar(value=cfg.get("color", "color"))
        self.var_auto = tk.BooleanVar(
            value=cfg.get("auto_page", False) and cv2 is not None)
        self.var_pdf = tk.StringVar()
        paper = cfg.get("paper", "A4")
        self.var_paper = tk.StringVar(
            value=paper if paper in PAPER_SIZES else "A4")
        self.var_next = tk.StringVar()
        self.var_last = tk.StringVar(value="No scan\nyet")
        self.pdf_pages = []          # temp files of the PDF being collected
        self.pdf_dir = None
        self.thumb = None
        self.last_file = None
        self.about_win = None

        self.preview_proc = None
        self.preview_thread = None
        self.latest_frame = None
        self.frame_lock = threading.Lock()
        self.photo = None
        self.scanning = False
        self.drag = None

        self.build_ui()
        self.update_pdf_ui()
        self.update_next_name()
        self.set_min_size()
        self.apply_resolution()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(50, self.update_preview)
        self.start_listener()

    # ---------------------------------------------------- remote control --

    def start_listener(self):
        SOCKET_PATH.unlink(missing_ok=True)   # stale; main() checked it
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(SOCKET_PATH))
        os.chmod(SOCKET_PATH, 0o600)
        self.server.listen()
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:          # socket closed on exit
                return
            with conn:
                command = conn.recv(64).decode(errors="replace").strip()
            if command == "scan":
                self.root.after(0, self.scan)
            elif command == "pdf":
                self.root.after(0, self.save_pdf)
            elif command == "raise":
                self.root.after(0, self.raise_window)

    def raise_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    # ---------------------------------------------------------------- UI --

    def setup_style(self):
        """Flat, light ttk theme with one accent color."""
        root = self.root
        base = tkfont.nametofont("TkDefaultFont")
        base.configure(size=10)
        for name in ("TkTextFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family=base.cget("family"),
                                              size=10)
        family = base.cget("family")
        self.font_bold = (family, 10, "bold")
        self.font_small = (family, 9)
        self.font_section = (family, 8, "bold")

        root.configure(bg=BG)
        root.option_add("*tearOff", False)
        root.option_add("*Menu.background", SURFACE)
        root.option_add("*Menu.foreground", FG)
        root.option_add("*Menu.activeBackground", ACCENT)
        root.option_add("*Menu.activeForeground", "white")
        root.option_add("*Menu.relief", "flat")
        root.option_add("*Menu.borderWidth", 1)
        # dropdown list of the comboboxes
        root.option_add("*TCombobox*Listbox.background", SURFACE)
        root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        root.option_add("*TCombobox*Listbox.selectForeground", "white")

        s = ttk.Style(root)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, bordercolor=BORDER,
                    lightcolor=SURFACE, darkcolor=BORDER, troughcolor=BG,
                    focuscolor=ACCENT, selectbackground=ACCENT,
                    selectforeground="white")
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Muted.TLabel", foreground=MUTED, font=self.font_small)
        s.configure("Value.TLabel", font=self.font_bold)
        s.configure("Section.TLabel", foreground=ACCENT,
                    font=self.font_section)
        s.configure("Title.TLabel", font=(family, 18, "bold"))
        s.configure("Link.TLabel", foreground=ACCENT)
        s.configure("Status.TFrame", background=STATUS_BG)
        s.configure("Status.TLabel", background=STATUS_BG, foreground=FG)
        s.configure("StatusMuted.TLabel", background=STATUS_BG,
                    foreground=MUTED)
        s.configure("Thumb.TLabel", background=SURFACE, foreground=MUTED,
                    anchor="center", relief="solid", borderwidth=1,
                    bordercolor=BORDER, padding=6)

        s.configure("TButton", background=SURFACE, bordercolor=BORDER,
                    lightcolor=SURFACE, darkcolor=SURFACE, padding=(10, 4),
                    focusthickness=0)
        s.map("TButton",
              background=[("disabled", BG), ("pressed", HOVER),
                          ("active", HOVER)],
              foreground=[("disabled", DISABLED)],
              bordercolor=[("focus", ACCENT)])
        s.configure("Icon.TButton", padding=(6, 4))

        s.configure("Accent.TButton", background=ACCENT, foreground="white",
                    bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)
        s.map("Accent.TButton",
              background=[("disabled", BG), ("pressed", ACCENT_DARK),
                          ("active", ACCENT_DARK)],
              foreground=[("disabled", DISABLED)],
              bordercolor=[("disabled", BORDER)],
              lightcolor=[("disabled", BG)], darkcolor=[("disabled", BG)])

        s.configure("Scan.TButton", background=SCAN_GREEN, foreground="white",
                    bordercolor=SCAN_GREEN, lightcolor=SCAN_GREEN,
                    darkcolor=SCAN_GREEN, font=(family, 18, "bold"),
                    padding=(10, 16))
        s.map("Scan.TButton",
              background=[("disabled", DISABLED), ("pressed", SCAN_GREEN_DARK),
                          ("active", SCAN_GREEN_DARK)],
              foreground=[("disabled", "white")],
              bordercolor=[("disabled", DISABLED)],
              lightcolor=[("disabled", DISABLED)],
              darkcolor=[("disabled", DISABLED)])

        # segmented control: radio buttons drawn as joined buttons
        s.configure("Segment.Toolbutton", background=SURFACE,
                    bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE,
                    relief="solid", borderwidth=1, padding=(8, 4),
                    anchor="center")
        s.map("Segment.Toolbutton",
              relief=[("selected", "solid"), ("active", "solid")],
              background=[("selected", ACCENT), ("active", HOVER)],
              foreground=[("selected", "white")],
              bordercolor=[("selected", ACCENT)],
              lightcolor=[("selected", ACCENT)],
              darkcolor=[("selected", ACCENT)])

        s.configure("TCheckbutton", background=BG, indicatorbackground=SURFACE,
                    indicatorsize=15, indicatormargin=(0, 0, 8, 0))
        s.map("TCheckbutton",
              background=[("active", BG)],
              indicatorbackground=[("disabled", BG), ("selected", ACCENT)],
              indicatorforeground=[("selected", "white")],
              foreground=[("disabled", DISABLED)])

        s.configure("TEntry", fieldbackground=SURFACE, padding=(6, 4),
                    lightcolor=SURFACE)
        s.map("TEntry", bordercolor=[("focus", ACCENT)],
              lightcolor=[("focus", ACCENT)])
        s.configure("TCombobox", fieldbackground=SURFACE, background=SURFACE,
                    padding=(6, 4), arrowcolor=MUTED, lightcolor=SURFACE)
        s.map("TCombobox",
              fieldbackground=[("readonly", SURFACE)],
              selectbackground=[("readonly", SURFACE)],
              selectforeground=[("readonly", FG)],
              background=[("active", HOVER)],
              bordercolor=[("focus", ACCENT)])
        s.configure("TSeparator", background=BORDER)

    def set_window_icon(self):
        files = [ICON_DIR / f"czur-scan-{n}.png" for n in (256, 64)]
        try:
            self.icons = [tk.PhotoImage(file=str(f)) for f in files
                          if f.exists()]
            if self.icons:
                self.root.iconphoto(True, *self.icons)
        except tk.TclError:
            self.icons = []

    def build_menu(self):
        bar = tk.Menu(self.root)
        file_menu = tk.Menu(bar)
        file_menu.add_command(label="Scan", accelerator="Space / F9",
                              command=self.scan)
        file_menu.add_separator()
        file_menu.add_command(label="Choose Scan Folder…",
                              command=self.choose_folder)
        file_menu.add_command(label="Open Scan Folder",
                              accelerator="Ctrl+O", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Save PDF", accelerator="Ctrl+S",
                              command=self.save_pdf)
        file_menu.add_command(label="Discard PDF Pages",
                              command=self.discard_pdf)
        file_menu.add_separator()
        file_menu.add_command(label="Quit", accelerator="Ctrl+Q",
                              command=self.on_close)
        bar.add_cascade(label="File", menu=file_menu)
        self.file_menu = file_menu

        view = tk.Menu(bar)
        view.add_command(label="Rotate Left", accelerator="Ctrl+←",
                         command=lambda: self.rotate(270))
        view.add_command(label="Rotate Right", accelerator="Ctrl+→",
                         command=lambda: self.rotate(90))
        view.add_separator()
        view.add_command(label="Reset Crop", accelerator="Ctrl+0",
                         command=self.reset_crop)
        bar.add_cascade(label="View", menu=view)

        help_menu = tk.Menu(bar)
        help_menu.add_command(label="Keyboard Shortcuts", accelerator="F1",
                              command=self.show_shortcuts)
        help_menu.add_command(label="Project Website",
                              command=lambda: open_path(PROJECT_URL))
        help_menu.add_separator()
        help_menu.add_command(label=f"About {APP_NAME}",
                              command=self.show_about)
        bar.add_cascade(label="Help", menu=help_menu)
        self.root.config(menu=bar)

    def section(self, parent, title):
        """Heading + rule; returns a two-column grid frame for the rows."""
        ttk.Label(parent, text=title.upper(), style="Section.TLabel").pack(
            anchor="w", pady=(10, 2))
        ttk.Separator(parent).pack(fill="x", pady=(0, 6))
        body = ttk.Frame(parent)
        body.pack(fill="x")
        body.columnconfigure(1, weight=1)
        return body

    @staticmethod
    def row_label(body, row, text):
        ttk.Label(body, text=text, style="Muted.TLabel").grid(
            row=row, column=0, sticky="w", padx=(0, 12), pady=2)

    def segmented(self, parent, variable, options, command):
        seg = ttk.Frame(parent)
        for i, (val, txt) in enumerate(options):
            ttk.Radiobutton(seg, text=txt, value=val, variable=variable,
                            style="Segment.Toolbutton", command=command,
                            takefocus=False).grid(row=0, column=i,
                                                  sticky="ew")
            seg.columnconfigure(i, weight=1, uniform="seg")
        return seg

    def build_ui(self):
        self.root.title(APP_NAME)
        self.setup_style()
        self.set_window_icon()
        self.build_menu()

        main = ttk.Frame(self.root)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)

        # ---- preview
        self.canvas = tk.Canvas(main, bg=PREVIEW_BG, highlightthickness=0,
                                cursor="crosshair", width=PREVIEW_START[0],
                                height=PREVIEW_START[1])
        self.canvas.grid(row=0, column=0, sticky="nsew", padx=(12, 0),
                         pady=12)
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Motion>", self.on_motion)
        self.canvas.bind("<Double-Button-1>", lambda e: self.reset_crop())
        self.img_item = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas_size = PREVIEW_START
        self.resize_job = None
        self.canvas.bind("<Configure>", self.on_canvas_resize)

        # ---- side panel
        side = ttk.Frame(main, padding=(18, 0, 16, 12), width=300)
        side.grid(row=0, column=1, sticky="ns")
        self.side = side

        # Bottom: last scan thumbnail next to the SCAN button. Packed first,
        # so it keeps its place when rows above appear or disappear.
        bottom = ttk.Frame(side)
        bottom.pack(side="bottom", fill="x", pady=(14, 0))
        bottom.columnconfigure(1, weight=1)
        # blank image of the thumbnail size, so nothing moves with the
        # first scan
        self.thumb = tk.PhotoImage(width=THUMB_SIZE[0], height=THUMB_SIZE[1])
        self.thumb_label = ttk.Label(bottom, textvariable=self.var_last,
                                     image=self.thumb, compound="center",
                                     style="Thumb.TLabel", cursor="hand2",
                                     anchor="center", justify="center")
        self.thumb_label.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        self.thumb_label.bind("<Button-1>", lambda e: self.open_last())
        self.scan_btn = ttk.Button(bottom, text="SCAN", style="Scan.TButton",
                                   command=self.scan, takefocus=False)
        self.scan_btn.grid(row=0, column=1, sticky="nsew")

        # Camera: resolution, rotation, crop
        cam = self.section(side, "Camera")
        self.row_label(cam, 0, "Resolution")
        cb = ttk.Combobox(cam, textvariable=self.var_res, state="readonly",
                          values=self.res_labels, width=22)
        cb.grid(row=0, column=1, sticky="ew", pady=2)
        cb.bind("<<ComboboxSelected>>", lambda e: self.apply_resolution())
        self.row_label(cam, 1, "Rotation")
        rot = ttk.Frame(cam)
        rot.grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Button(rot, text="⟲", width=3, style="Icon.TButton",
                   takefocus=False,
                   command=lambda: self.rotate(270)).pack(side="left")
        ttk.Label(rot, textvariable=self.var_rot, anchor="center",
                  style="Value.TLabel").pack(side="left", fill="x",
                                             expand=True)
        ttk.Button(rot, text="⟳", width=3, style="Icon.TButton",
                   takefocus=False,
                   command=lambda: self.rotate(90)).pack(side="left")
        self.row_label(cam, 2, "Crop")
        crop = ttk.Frame(cam)
        crop.grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Label(crop, textvariable=self.var_crop,
                  style="Value.TLabel").pack(side="left")
        ttk.Button(crop, text="Reset", takefocus=False,
                   command=self.reset_crop).pack(side="right")

        # Image
        img = self.section(side, "Image")
        self.row_label(img, 0, "Color")
        self.segmented(img, self.var_color, COLOR_MODES,
                       self.save_config).grid(row=0, column=1, sticky="ew",
                                              pady=2)
        auto = ttk.Checkbutton(
            img, variable=self.var_auto, takefocus=False,
            command=self.save_config,
            text="Straighten page (on a dark mat)" if cv2 is not None
            else "Straighten page (needs OpenCV)")
        auto.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        if cv2 is None:
            auto.state(["disabled"])

        # Output
        out = self.section(side, "Output")
        self.row_label(out, 0, "Format")
        self.segmented(out, self.var_fmt,
                       (("png", "PNG"), ("jpg", "JPEG"), ("pdf", "PDF")),
                       self.format_changed).grid(row=0, column=1,
                                                 sticky="ew", pady=2)
        self.paper_label = ttk.Label(out, text="Paper", style="Muted.TLabel")
        self.paper_label.grid(row=1, column=0, sticky="w", pady=2)
        self.paper_cb = ttk.Combobox(out, textvariable=self.var_paper,
                                     state="readonly",
                                     values=list(PAPER_SIZES), width=10)
        self.paper_cb.grid(row=1, column=1, sticky="w", pady=2)
        self.paper_cb.bind("<<ComboboxSelected>>",
                           lambda e: self.save_config())
        self.row_label(out, 2, "Folder")
        fr = ttk.Frame(out)
        fr.grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Entry(fr, textvariable=self.var_folder, width=16).pack(
            side="left", fill="x", expand=True)
        ttk.Button(fr, text="…", width=2, style="Icon.TButton",
                   takefocus=False,
                   command=self.choose_folder).pack(side="left", padx=(4, 0))
        self.row_label(out, 3, "Name")
        ttk.Entry(out, textvariable=self.var_name).grid(
            row=3, column=1, sticky="ew", pady=2)
        self.row_label(out, 4, "Next file")
        nxt = ttk.Frame(out)
        nxt.grid(row=4, column=1, sticky="ew", pady=2)
        ttk.Label(nxt, textvariable=self.var_next, style="Value.TLabel").pack(
            side="left")
        ttk.Button(nxt, text="Open folder", takefocus=False,
                   command=self.open_folder).pack(side="right")

        # PDF row (shown in PDF mode or while pages are collected)
        self.pdf_label = ttk.Label(out, text="PDF", style="Muted.TLabel")
        self.pdf_label.grid(row=5, column=0, sticky="w", pady=2)
        self.pdf_row = ttk.Frame(out)
        self.pdf_row.grid(row=5, column=1, sticky="ew", pady=2)
        ttk.Label(self.pdf_row, textvariable=self.var_pdf,
                  style="Value.TLabel").pack(side="left")
        self.pdf_drop_btn = ttk.Button(self.pdf_row, text="Discard",
                                       width=7, takefocus=False,
                                       command=self.discard_pdf)
        self.pdf_drop_btn.pack(side="right")
        self.pdf_save_btn = ttk.Button(self.pdf_row, text="Save",
                                       style="Accent.TButton", width=6,
                                       takefocus=False, command=self.save_pdf)
        self.pdf_save_btn.pack(side="right", padx=(0, 4))

        # ---- status bar
        bar = ttk.Frame(main, style="Status.TFrame", padding=(12, 4))
        self.status_bar = bar
        bar.grid(row=1, column=0, columnspan=2, sticky="ew")
        ttk.Label(bar, textvariable=self.var_status,
                  style="Status.TLabel").pack(side="left")
        name = device_name(self.device)
        ttk.Label(bar, text=f"{name}  ·  {self.device}" if name
                  else self.device, style="StatusMuted.TLabel").pack(
            side="right")

        for var in (self.var_folder, self.var_name, self.var_fmt):
            var.trace_add("write", lambda *a: self.update_next_name())

        r = self.root
        r.bind("<space>", self.scan_key)
        r.bind("<Return>", self.scan_key)
        r.bind("<KP_Enter>", self.scan_key)
        r.bind("<F9>", lambda e: self.scan())
        r.bind("<F1>", lambda e: self.show_shortcuts())
        r.bind("<Control-s>", lambda e: self.save_pdf())
        r.bind("<Control-o>", lambda e: self.open_folder())
        r.bind("<Control-q>", lambda e: self.on_close())
        # not while typing: Ctrl+arrows jump words in the entries
        outside_entry = lambda f: (lambda e: None if isinstance(
            e.widget, (tk.Entry, ttk.Entry)) else f())
        r.bind("<Control-Left>", outside_entry(lambda: self.rotate(270)))
        r.bind("<Control-Right>", outside_entry(lambda: self.rotate(90)))
        r.bind("<Control-Key-0>", outside_entry(self.reset_crop))

    def scan_key(self, event):
        if isinstance(event.widget, (tk.Entry, ttk.Entry)):
            return
        if event.widget.winfo_toplevel() is not self.root:
            return                    # e.g. Enter in the About dialog
        self.scan()

    def update_next_name(self):
        fmt = self.var_fmt.get()
        name = self.var_name.get().strip() or "scan"
        if "/" in name:
            self.var_next.set("–")
            return
        try:
            path = next_filename(Path(self.var_folder.get()).expanduser(),
                                 name, fmt)
            self.var_next.set(path.name)
        except OSError:
            self.var_next.set("–")

    # ------------------------------------------------------------ dialogs --

    def dialog(self, title):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=BG)
        win.transient(self.root)
        win.resizable(False, False)
        win.bind("<Escape>", lambda e: win.destroy())
        body = ttk.Frame(win, padding=24)
        body.pack(fill="both", expand=True)
        return win, body

    def place_dialog(self, win):
        win.update_idletasks()
        r = self.root
        x = r.winfo_rootx() + (r.winfo_width() - win.winfo_reqwidth()) // 2
        y = r.winfo_rooty() + (r.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        win.grab_set()
        win.focus_set()

    def show_about(self):
        if self.about_win and self.about_win.winfo_exists():
            self.about_win.lift()
            return
        win, body = self.dialog(f"About {APP_NAME}")
        self.about_win = win
        head = ttk.Frame(body)
        head.pack(fill="x")
        icon = ICON_DIR / "czur-scan-64.png"
        if icon.exists():
            win.icon_img = tk.PhotoImage(file=str(icon))
            ttk.Label(head, image=win.icon_img).pack(side="left",
                                                     padx=(0, 16))
        titles = ttk.Frame(head)
        titles.pack(side="left", anchor="w")
        ttk.Label(titles, text=APP_NAME, style="Title.TLabel").pack(
            anchor="w")
        ttk.Label(titles, text=f"Version {__version__}",
                  style="Muted.TLabel").pack(anchor="w")

        ttk.Label(body, text="Scanner app for CZUR document cameras on "
                             "Linux:\nlive preview, crop frame, rotation, "
                             "color modes,\npage straightening and "
                             "multi-page PDF.",
                  justify="left").pack(anchor="w", pady=(16, 0))
        link = ttk.Label(body, text=PROJECT_URL, style="Link.TLabel",
                         cursor="hand2")
        link.pack(anchor="w", pady=(8, 0))
        link.bind("<Button-1>", lambda e: open_path(PROJECT_URL))

        ttk.Separator(body).pack(fill="x", pady=14)
        info = ttk.Frame(body)
        info.pack(fill="x")
        cv = (cv2.__version__ if cv2 is not None
              else "not installed (no page straightening)")
        name = device_name(self.device)
        rows = (("Camera", f"{name} ({self.device})" if name
                 else self.device),
                ("Python", platform.python_version()),
                ("Tk", str(self.root.tk.call("info", "patchlevel"))),
                ("Pillow", PIL.__version__),
                ("OpenCV", cv),
                ("Settings", str(CONFIG_FILE).replace(str(Path.home()),
                                                       "~", 1)))
        for i, (k, v) in enumerate(rows):
            ttk.Label(info, text=k, style="Muted.TLabel").grid(
                row=i, column=0, sticky="w", padx=(0, 16), pady=1)
            ttk.Label(info, text=v).grid(row=i, column=1, sticky="w", pady=1)

        ttk.Separator(body).pack(fill="x", pady=14)
        ttk.Label(body, text=f"© 2026 {AUTHOR}  ·  MIT License",
                  style="Muted.TLabel").pack(anchor="w")
        ttk.Label(body, text="Not affiliated with or endorsed by CZUR.",
                  style="Muted.TLabel").pack(anchor="w")
        ttk.Button(body, text="Close", command=win.destroy).pack(
            anchor="e", pady=(16, 0))
        self.place_dialog(win)

    def show_shortcuts(self):
        win, body = self.dialog("Keyboard Shortcuts")
        ttk.Label(body, text="KEYBOARD", style="Section.TLabel").pack(
            anchor="w")
        ttk.Separator(body).pack(fill="x", pady=(2, 8))
        grid = ttk.Frame(body)
        grid.pack(fill="x")
        for i, (keys, action) in enumerate(SHORTCUTS):
            ttk.Label(grid, text=keys, style="Value.TLabel").grid(
                row=i, column=0, sticky="w", padx=(0, 24), pady=2)
            ttk.Label(grid, text=action).grid(row=i, column=1, sticky="w")
        ttk.Label(body, text="MOUSE", style="Section.TLabel").pack(
            anchor="w", pady=(16, 0))
        ttk.Separator(body).pack(fill="x", pady=(2, 8))
        ttk.Label(body, text="Drag an edge or corner of the crop frame to "
                             "resize it,\ndrag inside to move it, drag "
                             "outside to draw a new one.\nDouble-click "
                             "resets the crop. Click the last scan to "
                             "open it.", justify="left").pack(anchor="w")
        ttk.Label(body, text="REMOTE CONTROL (e.g. Stream Deck)",
                  style="Section.TLabel").pack(anchor="w", pady=(16, 0))
        ttk.Separator(body).pack(fill="x", pady=(2, 8))
        ttk.Label(body, text=REMOTE_HELP, font="TkFixedFont",
                  justify="left").pack(anchor="w")
        ttk.Button(body, text="Close", command=win.destroy).pack(
            anchor="e", pady=(16, 0))
        self.place_dialog(win)

    def choose_folder(self):
        d = filedialog.askdirectory(initialdir=self.var_folder.get())
        if d:
            self.var_folder.set(d)
            self.save_config()

    def open_folder(self):
        folder = Path(self.var_folder.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            open_path(folder)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Cannot open folder:\n{exc}")

    def open_last(self):
        if self.last_file and Path(self.last_file).exists():
            open_path(self.last_file)

    def rotate(self, degrees):
        if self.scanning:
            return
        self.rotation = (self.rotation + degrees) % 360
        self.crop = rotate_crop(self.crop, degrees)
        self.apply_resolution()

    # --------------------------------------------------------------- PDF --

    def format_changed(self):
        self.update_pdf_ui()
        self.save_config()

    def update_pdf_ui(self):
        n = len(self.pdf_pages)
        pdf_mode = self.var_fmt.get() == "pdf"
        for w in (self.pdf_label, self.pdf_row):
            w.grid() if pdf_mode or n else w.grid_remove()
        for w in (self.paper_label, self.paper_cb):
            w.grid() if pdf_mode else w.grid_remove()
        self.var_pdf.set(f"{n} page{'s' if n != 1 else ''}")
        state = ["!disabled"] if n else ["disabled"]
        self.pdf_save_btn.state(state)
        self.pdf_drop_btn.state(state)
        menu_state = "normal" if n else "disabled"
        self.file_menu.entryconfig("Save PDF", state=menu_state)
        self.file_menu.entryconfig("Discard PDF Pages", state=menu_state)

    def save_pdf(self):
        if not self.pdf_pages or self.scanning:
            return False
        folder = Path(self.var_folder.get()).expanduser()
        name = self.var_name.get().strip() or "scan"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = next_filename(folder, name, "pdf")
            files = self.pdf_pages
            paper = PAPER_SIZES.get(self.var_paper.get())
            if paper:
                # fit each page to the paper; written to temp files so only
                # one full page is in memory at a time
                files = []
                for i, src in enumerate(self.pdf_pages):
                    with Image.open(src) as im:
                        page = fit_to_paper(im, paper)
                    ext = "png" if page.mode == "1" else "jpg"
                    dst = Path(self.pdf_dir) / f"fit_{i:04d}.{ext}"
                    save_image(page, dst, ext)
                    files.append(str(dst))
            pages = [Image.open(p) for p in files]
            try:
                pages[0].save(path, "PDF", save_all=True,
                              append_images=pages[1:], resolution=PDF_DPI)
            finally:
                for p in pages:
                    p.close()
                for f in files:
                    if f not in self.pdf_pages:
                        Path(f).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_NAME, f"Cannot save PDF:\n{exc}")
            return False
        n = len(self.pdf_pages)
        self.discard_pdf(ask=False)
        self.last_file = path
        self.var_last.set(Path(path).name)
        self.var_status.set(f"Saved {path}  ({n} pages)")
        self.update_next_name()
        return True

    def discard_pdf(self, ask=True):
        if ask and self.pdf_pages and not messagebox.askyesno(
                APP_NAME,
                f"Discard {len(self.pdf_pages)} collected PDF pages?"):
            return
        for p in self.pdf_pages:
            Path(p).unlink(missing_ok=True)
        if self.pdf_dir:
            Path(self.pdf_dir).rmdir()
        self.pdf_pages, self.pdf_dir = [], None
        self.update_pdf_ui()

    # ------------------------------------------------------- resolution --

    def scan_resolution(self):
        return self.resolutions[self.res_labels.index(self.var_res.get())]

    def output_size(self):
        """Scan resolution after rotation."""
        w, h = self.scan_resolution()
        return (h, w) if self.rotation in (90, 270) else (w, h)

    def apply_resolution(self):
        w, h = self.scan_resolution()
        aspect = w / h
        # Preview: smallest camera mode with the same aspect, >= 1024 wide.
        same = [r for r in self.resolutions
                if abs(r[0] / r[1] - aspect) < 0.01]
        candidates = sorted(same, key=lambda r: r[0])
        big_enough = [r for r in candidates if r[0] >= 1024]
        self.preview_res = (big_enough or candidates or [(w, h)])[0]

        self.disp = self.fit_preview()
        self.var_rot.set(f"{self.rotation}°")
        # The image is fitted and centered in the canvas, so the side panel
        # does not jump when rotating or changing resolution.
        self.center_image()
        self.save_config()
        self.restart_preview()

    def fit_preview(self):
        """Largest preview size with the scan's aspect that fits the canvas."""
        ow, oh = self.output_size()
        cw, ch = (max(a, b) for a, b in zip(self.canvas_size, PREVIEW_MIN))
        scale = min(cw / ow, ch / oh)
        # even sizes keep ffmpeg's scaler happy
        return (max(2, int(ow * scale) // 2 * 2),
                max(2, int(oh * scale) // 2 * 2))

    def set_min_size(self):
        """Window can shrink until the side panel would be cut off."""
        self.root.update_idletasks()
        status_h = self.status_bar.winfo_reqheight()
        self.root.minsize(
            self.side.winfo_reqwidth() + PREVIEW_MIN[0] + 12,
            max(self.side.winfo_reqheight(), PREVIEW_MIN[1] + 24) + status_h)

    def center_image(self):
        cw, ch = self.canvas_size
        self.off = ((cw - self.disp[0]) // 2, (ch - self.disp[1]) // 2)
        self.canvas.coords(self.img_item, *self.off)
        self.draw_overlay()

    def on_canvas_resize(self, event):
        self.canvas_size = (event.width, event.height)
        if not hasattr(self, "disp"):
            return
        self.center_image()          # keep the old frame centered meanwhile
        # restart ffmpeg only once the user has stopped resizing
        if self.resize_job:
            self.root.after_cancel(self.resize_job)
        self.resize_job = self.root.after(RESIZE_DELAY, self.apply_resize)

    def apply_resize(self):
        self.resize_job = None
        disp = self.fit_preview()
        if disp == self.disp:
            return
        self.disp = disp
        self.center_image()
        if not self.scanning:        # scan_done restarts the preview anyway
            self.restart_preview()

    # ----------------------------------------------------------- preview --

    def restart_preview(self):
        self.stop_preview()
        self.start_preview()

    def start_preview(self):
        pw, ph = self.preview_res
        dw, dh = self.disp
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
               "-f", "v4l2", "-input_format", "mjpeg",
               "-video_size", f"{pw}x{ph}", "-i", self.device,
               "-vf", ",".join(filter(None, (
                   f"fps={PREVIEW_FPS}", FFMPEG_ROTATE.get(self.rotation),
                   f"scale={dw}:{dh}"))),
               "-f", "image2pipe", "-vcodec", "ppm", "pipe:1"]
        self.preview_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.preview_thread = threading.Thread(
            target=self.read_preview, args=(self.preview_proc, dw, dh),
            daemon=True)
        self.preview_thread.start()
        self.var_status.set(f"Preview {pw}x{ph} from {self.device}")

    def read_preview(self, proc, dw, dh):
        header_len = len(f"P6\n{dw} {dh}\n255\n")
        size = header_len + dw * dh * 3
        while True:
            data = proc.stdout.read(size)
            if len(data) < size:
                break
            with self.frame_lock:
                self.latest_frame = data

    def stop_preview(self):
        proc = self.preview_proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self.preview_thread:
            self.preview_thread.join(timeout=3)
        self.preview_proc = None
        with self.frame_lock:
            self.latest_frame = None

    def update_preview(self):
        with self.frame_lock:
            frame, self.latest_frame = self.latest_frame, None
        if frame:
            self.photo = tk.PhotoImage(data=frame, format="PPM")
            self.canvas.itemconfig(self.img_item, image=self.photo)
            self.canvas.tag_lower(self.img_item)
        proc = self.preview_proc
        if proc and proc.poll() is not None and not self.scanning:
            err = proc.stderr.read().decode(errors="replace").strip()
            self.preview_proc = None
            self.var_status.set("Preview stopped: "
                                + (err.splitlines()[-1] if err else
                                   "camera not available"))
        self.root.after(1000 // (PREVIEW_FPS * 2), self.update_preview)

    # -------------------------------------------------------------- crop --

    def crop_px(self):
        (dw, dh), (ox, oy) = self.disp, self.off
        x0, y0, x1, y1 = self.crop
        return ox + x0 * dw, oy + y0 * dh, ox + x1 * dw, oy + y1 * dh

    def draw_overlay(self):
        c = self.canvas
        c.delete("overlay")
        # image area on the canvas: left, top, right, bottom
        L, T = self.off
        R, B = L + self.disp[0], T + self.disp[1]
        x0, y0, x1, y1 = self.crop_px()
        shade = dict(fill="black", stipple="gray50", width=0, tags="overlay")
        c.create_rectangle(L, T, R, y0, **shade)
        c.create_rectangle(L, y1, R, B, **shade)
        c.create_rectangle(L, y0, x0, y1, **shade)
        c.create_rectangle(x1, y0, R, y1, **shade)
        line = dict(fill=CROP_COLOR, width=1, tags="overlay")
        c.create_line(x0, T, x0, B, dash=(4, 4), **line)
        c.create_line(x1, T, x1, B, dash=(4, 4), **line)
        c.create_line(L, y0, R, y0, dash=(4, 4), **line)
        c.create_line(L, y1, R, y1, dash=(4, 4), **line)
        c.create_rectangle(x0, y0, x1, y1, outline=CROP_COLOR, width=2,
                           tags="overlay")
        for hx, hy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            c.create_oval(hx - 6, hy - 6, hx + 6, hy + 6, fill=CROP_COLOR,
                          outline="white", width=2, tags="overlay")
        w, h = self.output_size()
        cw = round((self.crop[2] - self.crop[0]) * w)
        ch = round((self.crop[3] - self.crop[1]) * h)
        self.var_crop.set(f"{cw} × {ch} px")

    def hit_edges(self, x, y):
        x0, y0, x1, y1 = self.crop_px()
        t = EDGE_TOLERANCE
        inside_y = y0 - t <= y <= y1 + t
        inside_x = x0 - t <= x <= x1 + t
        edges = set()
        if inside_y and abs(x - x0) <= t:
            edges.add("l")
        elif inside_y and abs(x - x1) <= t:
            edges.add("r")
        if inside_x and abs(y - y0) <= t:
            edges.add("t")
        elif inside_x and abs(y - y1) <= t:
            edges.add("b")
        return edges

    def on_motion(self, e):
        edges = self.hit_edges(e.x, e.y)
        x0, y0, x1, y1 = self.crop_px()
        cursors = {frozenset("l"): "sb_h_double_arrow",
                   frozenset("r"): "sb_h_double_arrow",
                   frozenset("t"): "sb_v_double_arrow",
                   frozenset("b"): "sb_v_double_arrow",
                   frozenset("lt"): "top_left_corner",
                   frozenset("rt"): "top_right_corner",
                   frozenset("lb"): "bottom_left_corner",
                   frozenset("rb"): "bottom_right_corner"}
        if edges:
            cur = cursors[frozenset(edges)]
        elif x0 < e.x < x1 and y0 < e.y < y1:
            cur = "fleur"
        else:
            cur = "crosshair"
        self.canvas.config(cursor=cur)

    def on_press(self, e):
        edges = self.hit_edges(e.x, e.y)
        x0, y0, x1, y1 = self.crop_px()
        if edges:
            self.drag = ("edges", edges)
        elif x0 < e.x < x1 and y0 < e.y < y1:
            self.drag = ("move", (e.x, e.y, list(self.crop)))
        else:
            self.drag = ("new", (self.fx(e.x), self.fy(e.y)))

    def fx(self, x):
        return min(max((x - self.off[0]) / self.disp[0], 0.0), 1.0)

    def fy(self, y):
        return min(max((y - self.off[1]) / self.disp[1], 0.0), 1.0)

    def on_drag(self, e):
        if not self.drag:
            return
        kind, data = self.drag
        x0, y0, x1, y1 = self.crop
        if kind == "edges":
            if "l" in data:
                x0 = min(self.fx(e.x), x1 - MIN_CROP)
            if "r" in data:
                x1 = max(self.fx(e.x), x0 + MIN_CROP)
            if "t" in data:
                y0 = min(self.fy(e.y), y1 - MIN_CROP)
            if "b" in data:
                y1 = max(self.fy(e.y), y0 + MIN_CROP)
        elif kind == "move":
            sx, sy, (a0, b0, a1, b1) = data
            dx = (e.x - sx) / self.disp[0]
            dy = (e.y - sy) / self.disp[1]
            dx = min(max(dx, -a0), 1.0 - a1)
            dy = min(max(dy, -b0), 1.0 - b1)
            x0, y0, x1, y1 = a0 + dx, b0 + dy, a1 + dx, b1 + dy
        else:
            ax, ay = data
            bx, by = self.fx(e.x), self.fy(e.y)
            if abs(bx - ax) < MIN_CROP or abs(by - ay) < MIN_CROP:
                return
            x0, x1 = sorted((ax, bx))
            y0, y1 = sorted((ay, by))
        self.crop = [max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)]
        self.draw_overlay()

    def on_release(self, e):
        self.drag = None
        self.save_config()

    def reset_crop(self):
        self.crop = [0.0, 0.0, 1.0, 1.0]
        self.draw_overlay()
        self.save_config()

    # -------------------------------------------------------------- scan --

    def scan(self):
        if self.scanning:
            return
        name = self.var_name.get().strip() or "scan"
        if "/" in name:
            messagebox.showerror(APP_NAME, "File name must not contain '/'.")
            return
        folder = Path(self.var_folder.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Cannot create folder:\n{exc}")
            return
        self.save_config()
        self.scanning = True
        self.scan_btn.config(text="SCANNING …")
        self.scan_btn.state(["disabled"])
        self.var_status.set("Scanning …")
        self.stop_preview()
        fmt = self.var_fmt.get()
        if fmt == "pdf" and not self.pdf_dir:
            self.pdf_dir = tempfile.mkdtemp(prefix="czur-scan-")
        job = dict(folder=folder, name=name, fmt=fmt,
                   res=self.scan_resolution(), crop=list(self.crop),
                   rotation=self.rotation, color=self.var_color.get(),
                   auto=self.var_auto.get() and cv2 is not None,
                   page_no=len(self.pdf_pages) + 1)
        threading.Thread(target=self.scan_worker, args=(job,),
                         daemon=True).start()

    def scan_worker(self, job):
        path, thumb, notes = None, None, []
        try:
            res, crop = job["res"], job["crop"]
            w, h = res
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-f", "v4l2", "-input_format", "mjpeg",
                   "-video_size", f"{w}x{h}", "-i", self.device,
                   "-frames:v", str(WARMUP_FRAMES + 1),
                   "-c:v", "copy", "-f", "image2pipe", "pipe:1"]
            res_ = subprocess.run(cmd, capture_output=True, timeout=60)
            frames = split_jpegs(res_.stdout)
            if not frames:
                err = res_.stderr.decode(errors="replace").strip()
                raise RuntimeError(err or "No image received from camera")
            img = Image.open(io.BytesIO(frames[-1]))
            img.load()
            if job["rotation"]:
                img = img.transpose(PIL_ROTATE[job["rotation"]])
            iw, ih = img.size
            box = (round(crop[0] * iw), round(crop[1] * ih),
                   round(crop[2] * iw), round(crop[3] * ih))
            if box != (0, 0, iw, ih):
                img = img.crop(box)
            if job["auto"]:
                page = detect_page(img)
                if page is None:
                    notes.append("no page found, crop used")
                else:
                    img = page
                    notes.append("page straightened")
            img = apply_color(img, job["color"])
            if job["fmt"] == "pdf":
                # pages wait in a temp dir until "Save PDF"
                ext = "png" if img.mode == "1" else "jpg"
                path = Path(self.pdf_dir) / f"page_{job['page_no']:04d}.{ext}"
                save_image(img, path, ext)
                msg = f"Page {job['page_no']} added to PDF"
            else:
                path = next_filename(job["folder"], job["name"], job["fmt"])
                save_image(img, path, job["fmt"])
                msg = f"Saved {path}"
            msg += f"  ({img.size[0]} x {img.size[1]} px)"
            if notes:
                msg += "  - " + ", ".join(notes)
            thumb = thumbnail_ppm(img)
        except Exception as exc:  # report every failure in the status bar
            msg, path = f"Scan failed: {exc}", None
        self.root.after(0, self.scan_done, msg, path, thumb, job["fmt"])

    def scan_done(self, msg, path, thumb, fmt):
        self.scanning = False
        self.scan_btn.config(text="SCAN")
        self.scan_btn.state(["!disabled"])
        if path:
            self.last_file = path
            if fmt == "pdf":
                self.pdf_pages.append(str(path))
                self.update_pdf_ui()
                self.var_last.set(f"PDF page {len(self.pdf_pages)}")
            else:
                self.var_last.set(Path(path).name)
                self.update_next_name()
        if thumb:
            self.thumb = tk.PhotoImage(data=thumb, format="PPM")
            self.thumb_label.config(image=self.thumb, compound="image")
        self.start_preview()
        self.var_status.set(msg)

    # ------------------------------------------------------------ config --

    def load_config(self):
        try:
            return json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            return {}

    def save_config(self):
        cfg = {"resolution": list(self.scan_resolution()),
               "format": self.var_fmt.get(),
               "folder": self.var_folder.get(),
               "name": self.var_name.get(),
               # crop in unrotated coordinates (rotation is not restored)
               "crop": rotate_crop(self.crop, -self.rotation % 360),
               "color": self.var_color.get(),
               "auto_page": self.var_auto.get(),
               "paper": self.var_paper.get()}
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
        except OSError:
            pass

    def on_close(self):
        if self.scanning:
            return
        if self.pdf_pages:
            answer = messagebox.askyesnocancel(
                APP_NAME,
                f"{len(self.pdf_pages)} PDF pages are not saved yet.\n"
                "Save the PDF before quitting?")
            if answer is None or (answer and not self.save_pdf()):
                return
            if answer is False:
                self.discard_pdf(ask=False)
        self.save_config()
        self.stop_preview()
        self.server.close()
        SOCKET_PATH.unlink(missing_ok=True)
        self.root.destroy()


USAGE = f"""usage: czur_scan.py [DEVICE] [--scan | --save-pdf]

{APP_NAME} {__version__} - scanner app for CZUR document cameras.

  DEVICE        V4L2 device, e.g. /dev/video4 (default: first CZUR camera)
  --scan        tell the running window to scan
  --save-pdf    tell the running window to save the collected PDF
  --version     print the version
  -h, --help    show this help
"""


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(USAGE, end="")
        return
    if "--version" in args:
        print(f"{APP_NAME} {__version__}")
        return
    for flag, command in (("--scan", "scan"), ("--save-pdf", "pdf")):
        if flag in args:
            if send_command(command):
                return
            print(f"{APP_NAME} is not running.", file=sys.stderr)
            sys.exit(1)
    if send_command("raise"):    # already running: bring it to the front
        return
    device = args[0] if args else find_device()
    root = tk.Tk(className="czur-scan")
    if not device:
        root.withdraw()
        messagebox.showerror(APP_NAME,
                             "No CZUR camera found.\n"
                             "Connect it or pass the device, e.g.\n"
                             "czur_scan.py /dev/video4")
        return
    try:
        ScannerApp(root, device)
    except RuntimeError as exc:
        root.withdraw()
        messagebox.showerror(APP_NAME, str(exc))
        return
    root.mainloop()


if __name__ == "__main__":
    main()
