"""Screenshot-based Currency Stash scanner for Path of Exile 2.

ToS-safe design
---------------
This module ONLY looks at images the user explicitly hands it:

* an image file the user picks (``load_image_file``),
* an image the user copied to the clipboard (``grab_clipboard_image``),
* a region the user selects with a user-triggered screen snip (``SnipOverlay``).

It never reads or attaches to game memory, never injects into or hooks the
game process, never reads network traffic, and never automates keyboard or
mouse input to the game.  The snip simply takes one ordinary desktop
screenshot when the user clicks a button, exactly like the Windows Snipping
Tool would.

Recognition strategy
--------------------
1. Icon template matching (OpenCV, optional): the user "teaches" icons by
   saving small crops of stash slots as templates (``<currency_id>.png`` or
   ``<currency_id>__N.png``).  Only the lower 60% of each template is
   matched, because the top 40% contains the stack-count overlay that changes
   between screenshots.  The stack count is then read by OCR from the top of
   the matched box.
2. Text OCR (Tesseract, optional): reads item names/quantities from text such
   as tooltips ("Stack Size: 40/5,000") or lists ("500 Exalted Orbs").

All optional dependencies degrade gracefully; ``scan`` never raises, it turns
problems into human-readable notes instead.
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import tkinter as tk
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageEnhance, ImageGrab, ImageOps

try:  # optional: icon template matching
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    HAS_CV = True
except Exception:  # pragma: no cover - depends on environment
    cv2 = None  # type: ignore
    np = None  # type: ignore
    HAS_CV = False

try:  # optional: OCR
    import pytesseract  # type: ignore

    _HAS_PYTESS = True
except Exception:  # pragma: no cover
    pytesseract = None  # type: ignore
    _HAS_PYTESS = False

TESSERACT_INSTALL_URL = "https://github.com/UB-Mannheim/tesseract/wiki"
MAX_QUANTITY = 10_000_000
MATCH_THRESHOLD = 0.78
MATCH_SCALES = (0.8, 0.9, 1.0, 1.12, 1.25)
MATCH_MAX_WIDTH = 1600


def _find_tesseract() -> Optional[str]:
    candidates: List[str] = []
    found = shutil.which("tesseract")
    if found:
        candidates.append(found)
    candidates += [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Programs", "Tesseract-OCR", "tesseract.exe"))
    for c in candidates:
        try:
            if c and os.path.isfile(c):
                return c
        except Exception:
            continue
    return None


TESSERACT_PATH: Optional[str] = _find_tesseract() if _HAS_PYTESS else None
if _HAS_PYTESS and TESSERACT_PATH:
    try:
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_PATH
    except Exception:
        pass
HAS_TESS = bool(_HAS_PYTESS and TESSERACT_PATH)


@dataclass
class ScanHit:
    currency_id: str
    name: str
    quantity: Optional[int]
    confidence: float
    method: str  # "icon" or "ocr-text"
    box: Optional[tuple] = None  # (x, y, w, h) in full-resolution pixels


# --------------------------------------------------------------------------- #
# Capabilities / image sources
# --------------------------------------------------------------------------- #

def tesseract_available() -> bool:
    return HAS_TESS


def scanner_capabilities() -> dict:
    return {"opencv": HAS_CV, "tesseract": HAS_TESS, "tesseract_path": TESSERACT_PATH}


def load_image_file(path) -> Image.Image:
    with Image.open(path) as im:
        im.load()
        return im.convert("RGB")


def grab_clipboard_image() -> Optional[Image.Image]:
    try:
        data = ImageGrab.grabclipboard()
    except Exception:
        return None
    if data is None:
        return None
    if isinstance(data, Image.Image):
        try:
            return data.convert("RGB")
        except Exception:
            return None
    if isinstance(data, (list, tuple)):
        for p in data:
            try:
                if isinstance(p, str) and os.path.isfile(p):
                    return load_image_file(p)
            except Exception:
                continue
    return None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

_UNSAFE = re.compile(r'[\\/:*?"<>|\s]+')


def _safe_id(cid: str) -> str:
    return _UNSAFE.sub("_", str(cid)).strip("._") or "unknown"


def _parse_int(text: str) -> Optional[int]:
    digits = re.sub(r"\D", "", text or "")
    if not digits:
        return None
    try:
        val = int(digits)
    except ValueError:
        return None
    if val <= 0 or val > MAX_QUANTITY:
        return None
    return val


def _ocr_stack_count(crop: Image.Image) -> Optional[int]:
    """OCR the stack-count overlay (bright digits on dark icon)."""
    if not HAS_TESS or crop.width < 2 or crop.height < 2:
        return None
    gray = crop.convert("L")
    gray = gray.resize((gray.width * 4, gray.height * 4), Image.LANCZOS)
    cfg = "--psm 7 -c tessedit_char_whitelist=0123456789,."
    results: List[int] = []
    for t in (170, 140, 200):
        try:
            bw = gray.point(lambda p, t=t: 0 if p > t else 255)
            txt = pytesseract.image_to_string(bw, config=cfg)
        except Exception:
            continue
        val = _parse_int(txt)
        if val is not None:
            results.append(val)
    if not results:
        return None
    best, count = Counter(results).most_common(1)[0]
    return best if count > 1 else results[0]


# --------------------------------------------------------------------------- #
# Scanner
# --------------------------------------------------------------------------- #

class StashScanner:
    def __init__(self, templates_dir):
        self.templates_dir = Path(templates_dir)
        try:
            self.templates_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    # ---- templates -------------------------------------------------------- #
    def templates(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        try:
            files = sorted(self.templates_dir.glob("*.png"))
        except Exception:
            return out
        for f in files:
            stem = f.stem
            cid = stem.split("__", 1)[0] if "__" in stem else stem
            if cid:
                out.setdefault(cid, []).append(str(f))
        return out

    def save_template(self, img: Image.Image, cid: str) -> str:
        self.templates_dir.mkdir(parents=True, exist_ok=True)
        base = _safe_id(cid)
        path = self.templates_dir / f"{base}.png"
        n = 2
        while path.exists():
            path = self.templates_dir / f"{base}__{n}.png"
            n += 1
        img.convert("RGB").save(path, "PNG")
        return str(path)

    # ---- scanning --------------------------------------------------------- #
    def scan(self, image: Image.Image, currencies: Dict[str, str]) -> Tuple[List[ScanHit], List[str]]:
        notes: List[str] = []
        icon_hits: Dict[str, ScanHit] = {}
        text_hits: Dict[str, ScanHit] = {}
        try:
            if image is None:
                return [], ["No image to scan."]
            img = image.convert("RGB")
            currencies = dict(currencies or {})

            # 1) icon template matching
            try:
                tpls = {cid: paths for cid, paths in self.templates().items()
                        if cid in currencies or _safe_id(cid) in {_safe_id(c) for c in currencies}}
            except Exception as e:
                tpls = {}
                notes.append(f"Could not read icon templates: {e}")
            if not tpls:
                notes.append("No icon templates saved yet - use Teach Icons to save a few icon "
                              "templates (one crop per currency) for reliable icon recognition.")
            elif not HAS_CV:
                notes.append("OpenCV is not installed, so icon matching is disabled. "
                              "Install it with: pip install opencv-python numpy")
            else:
                try:
                    icon_hits = self._match_icons(img, tpls, currencies, notes)
                except Exception as e:
                    notes.append(f"Icon matching failed: {e}")

            # 2) text OCR
            if not HAS_TESS:
                if not _HAS_PYTESS:
                    notes.append("pytesseract is not installed (pip install pytesseract) and the "
                                 f"Tesseract OCR engine is needed too: {TESSERACT_INSTALL_URL}")
                else:
                    notes.append("Tesseract OCR engine not found - install it from "
                                 f"{TESSERACT_INSTALL_URL} (stack counts and text reading are disabled).")
            else:
                try:
                    text_hits = self._ocr_text(img, currencies)
                except Exception as e:
                    notes.append(f"Text OCR failed: {e}")

            # 3) merge: icon wins over text for the same id
            merged: Dict[str, ScanHit] = dict(icon_hits)
            for cid, th in text_hits.items():
                if cid in merged:
                    if merged[cid].quantity is None and th.quantity is not None:
                        merged[cid].quantity = th.quantity
                else:
                    merged[cid] = th
            hits = sorted(merged.values(), key=lambda h: (-h.confidence, h.name.lower()))

            no_qty = sum(1 for h in hits if h.quantity is None)
            notes.append(f"Found {len(hits)} currenc{'y' if len(hits) == 1 else 'ies'} "
                         f"({len(icon_hits)} by icon, {len(hits) - len(icon_hits)} by text).")
            if no_qty:
                notes.append(f"{no_qty} hit(s) have no readable stack count - please enter the quantity manually.")
            return hits, notes
        except Exception as e:  # absolute safety net
            notes.append(f"Scan failed: {e}")
            return [], notes

    # ---- icon matching ---------------------------------------------------- #
    def _match_icons(self, img: Image.Image, tpls: Dict[str, List[str]],
                     currencies: Dict[str, str], notes: List[str]) -> Dict[str, ScanHit]:
        full = np.array(img)  # RGB
        H, W = full.shape[:2]
        factor = min(1.0, MATCH_MAX_WIDTH / float(W)) if W else 1.0
        if factor < 1.0:
            small = cv2.resize(full, (max(1, int(round(W * factor))), max(1, int(round(H * factor)))),
                               interpolation=cv2.INTER_AREA)
        else:
            small = full
        sh, sw = small.shape[:2]
        safe_lookup = {_safe_id(c): c for c in currencies}
        hits: Dict[str, ScanHit] = {}

        for tcid, paths in tpls.items():
            cid = tcid if tcid in currencies else safe_lookup.get(tcid)
            if cid is None:
                continue
            best = None  # (score, x, y, eff, th, tw)
            for p in paths:
                try:
                    tpl = np.array(load_image_file(p))
                except Exception as e:
                    notes.append(f"Skipped unreadable template {os.path.basename(p)}: {e}")
                    continue
                th, tw = tpl.shape[:2]
                top_cut = int(th * 0.4)
                lower = tpl[top_cut:, :]
                lh = lower.shape[0]
                if lh < 4 or tw < 4:
                    continue
                for s in MATCH_SCALES:
                    eff = s * factor
                    rw, rh = int(round(tw * eff)), int(round(lh * eff))
                    if rw < 6 or rh < 6 or rw > sw or rh > sh:
                        continue
                    interp = cv2.INTER_AREA if eff < 1 else cv2.INTER_CUBIC
                    t_res = cv2.resize(lower, (rw, rh), interpolation=interp)
                    try:
                        res = cv2.matchTemplate(small, t_res, cv2.TM_CCOEFF_NORMED)
                    except Exception:
                        continue
                    res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
                    _, max_val, _, max_loc = cv2.minMaxLoc(res)
                    if best is None or max_val > best[0]:
                        best = (float(max_val), max_loc[0], max_loc[1], eff, th, tw)
            if best is None or best[0] < MATCH_THRESHOLD:
                continue
            score, x, y, eff, th, tw = best
            # reconstruct the full icon box (in small coords) then map back to full res
            icon_y_small = y - th * 0.4 * eff
            bx = x / factor
            by = icon_y_small / factor
            bw = tw * eff / factor
            bh = th * eff / factor
            bx0 = max(0, int(round(bx)))
            by0 = max(0, int(round(by)))
            bx1 = min(W, int(round(bx + bw)))
            by1 = min(H, int(round(by + bh)))
            if bx1 <= bx0 or by1 <= by0:
                continue
            box = (bx0, by0, bx1 - bx0, by1 - by0)

            qty = None
            if HAS_TESS:
                try:
                    w_, h_ = bx1 - bx0, by1 - by0
                    cx0 = max(0, int(bx0 - 0.05 * w_))
                    cy0 = max(0, int(by0 - 0.05 * h_))
                    cx1 = min(W, int(bx1 + 0.05 * w_))
                    cy1 = min(H, int(by0 + 0.45 * h_ + 0.05 * h_))
                    if cx1 > cx0 and cy1 > cy0:
                        qty = _ocr_stack_count(img.crop((cx0, cy0, cx1, cy1)))
                except Exception:
                    qty = None
            hits[cid] = ScanHit(cid, currencies.get(cid, cid), qty, round(score, 3), "icon", box)
        return hits

    # ---- text OCR --------------------------------------------------------- #
    def _ocr_text(self, img: Image.Image, currencies: Dict[str, str]) -> Dict[str, ScanHit]:
        gray = img.convert("L")
        if gray.width < 1400:
            gray = gray.resize((gray.width * 2, gray.height * 2), Image.LANCZOS)
        variants = [gray, ImageOps.invert(ImageOps.autocontrast(gray))]

        names: List[Tuple[str, str]] = []
        for cid, disp in currencies.items():
            n = re.sub(r"\s+", " ", str(disp or "").lower()).strip()
            if n:
                names.append((n, cid))
        names.sort(key=lambda t: len(t[0]), reverse=True)
        name_list = [n for n, _ in names]
        name_to_id = {n: c for n, c in names}

        def match_name(alpha: str) -> Tuple[Optional[str], float]:
            t = re.sub(r"\s+", " ", alpha.lower()).strip()
            if len(t) < 3:
                return None, 0.0
            for n, cid in names:
                if n in t:
                    return cid, 0.65
            for cand in (t, t[:-1] if t.endswith("s") else None):
                if not cand:
                    continue
                m = difflib.get_close_matches(cand, name_list, n=1, cutoff=0.8)
                if m:
                    return name_to_id[m[0]], 0.5
            return None, 0.0

        hits: Dict[str, ScanHit] = {}

        def record(cid: str, qty: Optional[int], conf: float) -> None:
            old = hits.get(cid)
            if old is None or (old.quantity is None and qty is not None) or \
                    (conf > old.confidence and (qty is not None or old.quantity is None)):
                hits[cid] = ScanHit(cid, currencies.get(cid, cid), qty, conf, "ocr-text", None)

        for v in variants:
            try:
                text = pytesseract.image_to_string(v, config="--psm 6")
            except Exception:
                continue
            pending: Optional[Tuple[str, float]] = None
            for raw in text.splitlines():
                line = raw.strip()
                if not line:
                    continue
                low = line.lower()
                if "stack size" in low or "stack" in low and "/" in low:
                    m = re.search(r"(\d[\d,\.]*)\s*/", line)
                    qty = _parse_int(m.group(1)) if m else None
                    if pending and qty is not None:
                        record(pending[0], qty, pending[1] + 0.1)
                    pending = None
                    continue
                numbers = re.findall(r"\d[\d,\.]*", line)
                alpha = re.sub(r"[^A-Za-z' ]", " ", line)
                alpha = " ".join(tok for tok in alpha.split() if tok.lower() != "x")
                cid, conf = match_name(alpha)
                if cid is None:
                    pending = None
                    continue
                qty = None
                for n in numbers:
                    qty = _parse_int(n)
                    if qty is not None:
                        break
                record(cid, qty, conf)
                pending = (cid, conf) if qty is None else None
        return hits


# --------------------------------------------------------------------------- #
# User-triggered screen snip
# --------------------------------------------------------------------------- #

class SnipOverlay:
    """Fullscreen drag-to-select overlay over a single user-triggered screenshot."""

    GOLD = "#e0a526"
    HEADER = "Drag to select your Currency Stash Tab - Esc to cancel"

    def __init__(self, root, on_done: Callable[[Image.Image], None], delay_ms: int = 350):
        self.root = root
        self.on_done = on_done
        self.top = None
        self.canvas = None
        self.shot: Optional[Image.Image] = None
        self._photo = None  # keep a reference so Tk doesn't garbage-collect it
        self._start = None
        self._rect = None
        self._finished = False
        try:
            root.withdraw()
        except Exception:
            pass
        root.after(max(0, int(delay_ms)), self._capture)

    def _capture(self) -> None:
        try:
            from PIL import ImageTk

            self.shot = ImageGrab.grab().convert("RGB")  # primary screen
            top = tk.Toplevel(self.root)
            self.top = top
            top.overrideredirect(True)
            try:
                top.attributes("-topmost", True)
            except Exception:
                pass
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            top.geometry(f"{sw}x{sh}+0+0")
            dark = ImageEnhance.Brightness(self.shot).enhance(0.45)
            if dark.size != (sw, sh):
                dark = dark.resize((sw, sh), Image.LANCZOS)
            self._photo = ImageTk.PhotoImage(dark, master=top)
            cv = tk.Canvas(top, width=sw, height=sh, highlightthickness=0, bd=0, cursor="crosshair")
            cv.pack(fill="both", expand=True)
            cv.create_image(0, 0, anchor="nw", image=self._photo)
            cv.create_rectangle(sw // 2 - 330, 14, sw // 2 + 330, 58, fill="#111111", outline=self.GOLD)
            cv.create_text(sw // 2, 36, text=self.HEADER, fill=self.GOLD, font=("Segoe UI", 16, "bold"))
            self.canvas = cv
            cv.bind("<ButtonPress-1>", self._press)
            cv.bind("<B1-Motion>", self._drag)
            cv.bind("<ButtonRelease-1>", self._release)
            cv.bind("<Button-3>", lambda e: self._finish(None))
            top.bind("<Escape>", lambda e: self._finish(None))
            top.focus_force()
            cv.focus_set()
        except Exception:
            self._finish(None)

    def _press(self, e) -> None:
        self._start = (e.x, e.y)
        if self._rect is not None:
            self.canvas.delete(self._rect)
        self._rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline=self.GOLD, width=2)

    def _drag(self, e) -> None:
        if self._start and self._rect is not None:
            self.canvas.coords(self._rect, self._start[0], self._start[1], e.x, e.y)

    def _release(self, e) -> None:
        if not self._start or self.shot is None:
            return
        x0, y0 = self._start
        x1, y1 = e.x, e.y
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        rx = self.shot.width / float(cw)
        ry = self.shot.height / float(ch)
        left = int(round(min(x0, x1) * rx))
        right = int(round(max(x0, x1) * rx))
        upper = int(round(min(y0, y1) * ry))
        lower = int(round(max(y0, y1) * ry))
        left, upper = max(0, left), max(0, upper)
        right, lower = min(self.shot.width, right), min(self.shot.height, lower)
        crop = None
        if right - left >= 10 and lower - upper >= 10:
            crop = self.shot.crop((left, upper, right, lower))
        self._finish(crop)

    def _finish(self, crop: Optional[Image.Image]) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            if self.top is not None:
                self.top.destroy()
        except Exception:
            pass
        self.top = None
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass
        if crop is not None and crop.width >= 10 and crop.height >= 10:
            try:
                self.on_done(crop)
            except Exception:
                pass
