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
import json
import time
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
    uncertain: bool = False      # ambiguous match - the UI asks the user to confirm it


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

def _read_qty_for_box(img: Image.Image, box: Tuple[int, int, int, int]) -> Optional[int]:
    """OCR the stack count in the top part of an icon box (x, y, w, h)."""
    if not HAS_TESS:
        return None
    try:
        W, H = img.size
        bx0, by0, w_, h_ = box
        cx0 = max(0, int(bx0 - 0.05 * w_))
        cy0 = max(0, int(by0 - 0.05 * h_))
        cx1 = min(W, int(bx0 + w_ + 0.05 * w_))
        cy1 = min(H, int(by0 + 0.5 * h_))
        if cx1 > cx0 and cy1 > cy0:
            return _ocr_stack_count(img.crop((cx0, cy0, cx1, cy1)))
    except Exception:
        return None
    return None


# --- automatic recognition from downloaded poe.ninja icons ------------------ #
AUTO_THRESHOLD = 0.80          # masked TM_CCOEFF_NORMED score needed to accept an icon
AUTO_CONFIDENT = 0.86          # below this an accepted icon is flagged "please confirm"
AUTO_AMBIGUOUS_MARGIN = 0.03   # another currency within this score of the winner -> ambiguous
PROFILE_VERIFY = 0.82          # score needed to re-confirm a saved slot from the screen profile
AUTO_CANDIDATE = 0.70          # masked score for a location to enter the per-slot decision
AUTO_SLOT_ACCEPT = 0.80        # composited (per-slot) score needed to accept the winner
AUTO_PEAKS = 4                 # candidate locations examined per currency
AUTO_MIN_SIZE = 20             # icon edge length range searched during calibration
AUTO_MAX_SIZE = 140            #   (in pixels of the matching image)
AUTO_SIZE_STEP = 1.11
AUTO_TOP_MASK = 0.38           # ignore the top part of the icon (stack-count overlay)
AUTO_PROBE_IDS = ("divine", "exalted", "chaos", "regal", "alch", "aug", "transmute",
                  "annul", "chance", "vaal", "artificers", "gcp", "scrap", "bauble")
AUTO_MAX_PROBES = 6
ICON_EXTS = (".webp", ".png", ".jpg", ".jpeg")


def _tier_rank(cid: str) -> Tuple[int, str]:
    low = cid.lower()
    rank = 0 if "lesser" in low else 3 if "perfect" in low else 2 if "greater" in low else 1
    return (rank, low)


def _masked_template(rgba: "np.ndarray", size: int) -> Tuple["np.ndarray", "np.ndarray"]:
    """Resize an RGBA icon to size x size; return (RGB template, uint8 mask)."""
    interp = cv2.INTER_AREA if size < rgba.shape[0] else cv2.INTER_CUBIC
    r = cv2.resize(rgba, (size, size), interpolation=interp)
    tpl = np.ascontiguousarray(r[:, :, :3])
    mask = np.where(r[:, :, 3] > 140, 255, 0).astype(np.uint8)
    mask[: int(size * AUTO_TOP_MASK), :] = 0
    return tpl, mask


def _match_masked(image: "np.ndarray", tpl: "np.ndarray", mask: "np.ndarray") -> "np.ndarray":
    if tpl.shape[0] > image.shape[0] or tpl.shape[1] > image.shape[1] or not mask.any():
        return np.zeros((1, 1), np.float32)
    mask3 = cv2.merge([mask, mask, mask])
    res = cv2.matchTemplate(image, tpl, cv2.TM_CCOEFF_NORMED, mask=mask3)
    res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
    return np.clip(res, -1.0, 1.0)


def _top_peaks(res: "np.ndarray", k: int, radius: int) -> List[Tuple[float, int, int]]:
    """Up to k best (score, x, y) peaks, suppressing a radius around each."""
    res = res.copy()
    peaks = []
    for _ in range(k):
        _, mx, _, loc = cv2.minMaxLoc(res)
        if mx <= 0:
            break
        peaks.append((float(mx), loc[0], loc[1]))
        x0, y0 = max(0, loc[0] - radius), max(0, loc[1] - radius)
        res[y0: loc[1] + radius + 1, x0: loc[0] + radius + 1] = -1.0
    return peaks


def _iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0, min(ax1, bx1) - max(a[0], b[0]))
    ih = max(0, min(ay1, by1) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


class StashScanner:
    def __init__(self, templates_dir, icons_dir=None, profile_dir=None):
        self.templates_dir = Path(templates_dir)
        self.icons_dir = Path(icons_dir) if icons_dir else None
        self.profile_dir = Path(profile_dir) if profile_dir else None
        self._last_scan: Optional[dict] = None
        self._last_icon_px_full: Optional[int] = None
        for d in (self.templates_dir, self.icons_dir, self.profile_dir):
            if d is None:
                continue
            try:
                d.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

    # ---- downloaded icons (automatic recognition) ------------------------- #
    def icon_files(self, currencies: Dict[str, str]) -> Dict[str, str]:
        """cid -> cached icon path for every currency that has a downloaded icon."""
        out: Dict[str, str] = {}
        if not self.icons_dir:
            return out
        for cid in currencies:
            for ext in ICON_EXTS:
                p = self.icons_dir / f"{_safe_id(cid)}{ext}"
                if p.exists():
                    out[cid] = str(p)
                    break
        return out

    # ---- screen calibration profile ---------------------------------------- #
    # profile.json = {"last": "2560x1440",
    #                 "screens": {"2560x1440": {"icon_px": 64, "updated": t,
    #                                          "slots": {cid: [x, y, w, h]}}}}
    # plus <profile_dir>/<WxH>/<cid>.png native-resolution crops of each slot.
    def _load_profile(self) -> dict:
        if not self.profile_dir:
            return {}
        try:
            with open(self.profile_dir / "profile.json", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_profile(self, prof: dict) -> None:
        if not self.profile_dir:
            return
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.profile_dir / "profile.json.part"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(prof, fh, indent=1)
            os.replace(tmp, self.profile_dir / "profile.json")
        except Exception:
            pass

    def calibration_status(self) -> dict:
        prof = self._load_profile()
        key = prof.get("last")
        entry = (prof.get("screens") or {}).get(key) if key else None
        if not entry:
            return {"calibrated": False, "resolution": None, "icon_px": None, "slots": 0, "updated": 0}
        slots = len(entry.get("slots") or {})
        return {"calibrated": slots >= 3, "resolution": key, "icon_px": entry.get("icon_px"),
                "slots": slots, "updated": float(entry.get("updated") or 0)}

    def _verify_profile_slots(self, img: Image.Image, key: str, entry: dict,
                              currencies: Dict[str, str]) -> Dict[str, ScanHit]:
        """Re-check every saved slot of this screen against its native crop."""
        hits: Dict[str, ScanHit] = {}
        full = np.array(img)
        H, W = full.shape[:2]
        res_dir = self.profile_dir / key
        for cid, box in (entry.get("slots") or {}).items():
            if cid not in currencies:
                continue
            try:
                crop = np.array(Image.open(res_dir / f"{_safe_id(cid)}.png").convert("RGB"))
            except Exception:
                continue
            ch, cw = crop.shape[:2]
            lower = crop[int(ch * AUTO_TOP_MASK):, :]       # skip the stack-count overlay
            x, y, w, h = [int(v) for v in box]
            pad = max(4, w // 6)
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
            region = full[y0:y1, x0:x1]
            if lower.shape[0] < 4 or region.shape[0] < lower.shape[0] or region.shape[1] < lower.shape[1]:
                continue
            res = cv2.matchTemplate(region, lower, cv2.TM_CCOEFF_NORMED)
            res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
            _, mx, _, loc = cv2.minMaxLoc(res)
            if mx < PROFILE_VERIFY:
                continue
            nx, ny = x0 + loc[0], y0 + loc[1] - int(ch * AUTO_TOP_MASK)
            nbox = (nx, max(0, ny), cw, ch)
            qty = _read_qty_for_box(img, nbox)
            hits[cid] = ScanHit(cid, currencies.get(cid, cid), qty, round(float(mx), 3), "icon", nbox)
        return hits

    def _update_profile(self, img: Image.Image, key: str, hits: Dict[str, ScanHit],
                        icon_px: Optional[int]) -> None:
        """Save confident slots (native crops + positions) for this screen."""
        if not self.profile_dir:
            return
        good = {cid: h for cid, h in hits.items()
                if h.method == "icon" and h.box and not h.uncertain and h.confidence >= AUTO_CONFIDENT}
        if not good:
            return
        prof = self._load_profile()
        screens = prof.setdefault("screens", {})
        entry = screens.setdefault(key, {"slots": {}})
        slots = entry.setdefault("slots", {})
        res_dir = self.profile_dir / key
        res_dir.mkdir(parents=True, exist_ok=True)
        for cid, h in good.items():
            box = [int(v) for v in h.box]
            # a slot belongs to one currency: drop stale entries that overlap it
            for other in [o for o, ob in slots.items() if o != cid and _iou(tuple(ob), tuple(box)) >= 0.5]:
                slots.pop(other, None)
            try:
                img.crop((box[0], box[1], box[0] + box[2], box[1] + box[3])).save(
                    res_dir / f"{_safe_id(cid)}.png", "PNG")
                slots[cid] = box
            except Exception:
                continue
        sizes = sorted(b[2] for b in slots.values())
        entry["icon_px"] = icon_px or (sizes[len(sizes) // 2] if sizes else None)
        entry["updated"] = time.time()
        prof["last"] = key
        self._save_profile(prof)

    def confirm_slot(self, cid: str) -> bool:
        """The user reviewed an uncertain hit and kept it: remember that slot."""
        last = getattr(self, "_last_scan", None)
        if not last or not self.profile_dir or cid not in last["boxes"]:
            return False
        img, key, box = last["image"], last["key"], [int(v) for v in last["boxes"][cid]]
        prof = self._load_profile()
        entry = prof.setdefault("screens", {}).setdefault(key, {"slots": {}})
        slots = entry.setdefault("slots", {})
        res_dir = self.profile_dir / key
        try:
            res_dir.mkdir(parents=True, exist_ok=True)
            img.crop((box[0], box[1], box[0] + box[2], box[1] + box[3])).save(
                res_dir / f"{_safe_id(cid)}.png", "PNG")
        except Exception:
            return False
        for other in [o for o, ob in slots.items() if o != cid and _iou(tuple(ob), tuple(box)) >= 0.5]:
            slots.pop(other, None)
        slots[cid] = box
        entry.setdefault("icon_px", box[2])
        entry["updated"] = time.time()
        prof["last"] = key
        self._save_profile(prof)
        return True

    def learn_correction(self, wrong_cid: str, right_cid: str) -> bool:
        """The user fixed a misidentified slot: relabel it in the screen profile."""
        last = getattr(self, "_last_scan", None)
        if not last or not self.profile_dir or wrong_cid == right_cid:
            return False
        box = last["boxes"].get(wrong_cid)
        if not box:
            return False
        img, key = last["image"], last["key"]
        prof = self._load_profile()
        entry = prof.setdefault("screens", {}).setdefault(key, {"slots": {}})
        slots = entry.setdefault("slots", {})
        res_dir = self.profile_dir / key
        try:
            res_dir.mkdir(parents=True, exist_ok=True)
            x, y, w, h = [int(v) for v in box]
            img.crop((x, y, x + w, y + h)).save(res_dir / f"{_safe_id(right_cid)}.png", "PNG")
        except Exception:
            return False
        slots.pop(wrong_cid, None)
        try:
            (res_dir / f"{_safe_id(wrong_cid)}.png").unlink()
        except Exception:
            pass
        slots[right_cid] = [int(v) for v in box]
        entry["updated"] = time.time()
        prof["last"] = key
        self._save_profile(prof)
        last["boxes"][right_cid] = last["boxes"].pop(wrong_cid)
        return True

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
            safe_tpl = {_safe_id(t) for t in tpls}
            auto_icons = {cid: p for cid, p in self.icon_files(currencies).items()
                          if _safe_id(cid) not in safe_tpl}
            if not tpls and not auto_icons:
                notes.append("No currency icons available yet - they download automatically on "
                             "your first scan or market refresh (needs internet once).")
            elif not HAS_CV:
                notes.append("OpenCV is not installed, so icon matching is disabled. "
                              "Install it with: pip install opencv-python numpy")
            else:
                key = f"{img.width}x{img.height}"
                entry = (self._load_profile().get("screens") or {}).get(key)
                self._last_icon_px_full = None
                verified: Dict[str, ScanHit] = {}
                if entry:
                    try:
                        verified = self._verify_profile_slots(img, key, entry, currencies)
                        icon_hits.update(verified)
                    except Exception as e:
                        notes.append(f"Screen profile check failed: {e}")
                remaining = {cid: p for cid, p in auto_icons.items() if cid not in verified}
                if remaining:
                    try:
                        icon_hits.update(self._match_auto_icons(
                            img, remaining, currencies, notes,
                            known_size_full=(entry or {}).get("icon_px"),
                            occupied=tuple(h.box for h in verified.values())))
                    except Exception as e:
                        notes.append(f"Automatic icon matching failed: {e}")
                try:
                    self._update_profile(img, key, icon_hits, self._last_icon_px_full)
                except Exception as e:
                    notes.append(f"Could not save the screen profile: {e}")
                self._last_scan = {"image": img, "key": key,
                                   "boxes": {c: h.box for c, h in icon_hits.items() if h.box}}
                st = self.calibration_status()
                if verified:
                    notes.append(f"Screen profile {key}: {len(verified)} saved slot(s) recognised instantly.")
                elif st.get("calibrated"):
                    notes.append(f"Auto-calibrated for your screen ({key}, icons ~{st.get('icon_px')} px); "
                                 "profile saved for faster future scans.")
                unsure = [h.name for h in icon_hits.values() if h.uncertain]
                if unsure:
                    notes.append("Please confirm: " + ", ".join(sorted(unsure)))
                if tpls:
                    try:
                        icon_hits.update(self._match_icons(img, tpls, currencies, notes))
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

    # ---- automatic icon matching (downloaded icons) ----------------------- #
    def _match_auto_icons(self, img: Image.Image, icons: Dict[str, str],
                          currencies: Dict[str, str], notes: List[str],
                          known_size_full: Optional[int] = None,
                          occupied: Tuple = ()) -> Dict[str, ScanHit]:
        full = np.array(img)
        H, W = full.shape[:2]
        f = min(1.0, MATCH_MAX_WIDTH / float(W)) if W else 1.0
        small = cv2.resize(full, (max(1, round(W * f)), max(1, round(H * f))),
                           interpolation=cv2.INTER_AREA) if f < 1.0 else full
        # Coarse copy for fast calibration / candidate search.
        c = 0.5 if small.shape[1] > 900 else 1.0
        coarse = cv2.resize(small, (max(1, round(small.shape[1] * c)), max(1, round(small.shape[0] * c))),
                            interpolation=cv2.INTER_AREA) if c < 1.0 else small

        rgba: Dict[str, "np.ndarray"] = {}
        for cid, p in icons.items():
            try:
                im = Image.open(p).convert("RGBA")
                rgba[cid] = np.array(im)
            except Exception as e:
                notes.append(f"Skipped unreadable icon for {currencies.get(cid, cid)}: {e}")
        if not rgba:
            return {}
        # Lesser/Greater/Perfect tiers often share identical artwork: search each
        # distinct icon once and resolve the tier afterwards.
        by_hash: Dict[bytes, List[str]] = {}
        for cid, arr in rgba.items():
            by_hash.setdefault(arr.tobytes(), []).append(cid)
        groups: Dict[str, List[str]] = {}
        for members in by_hash.values():
            members.sort(key=_tier_rank)
            groups[members[0]] = members
        rgba = {rep: rgba[rep] for rep in groups}

        # 1) calibrate the on-screen icon size with a few common currencies
        best_size, best_quality = None, -1.0
        probes = [p for p in AUTO_PROBE_IDS if p in rgba]
        probes += [cid for cid in rgba if cid not in probes]
        probes = probes[:AUTO_MAX_PROBES]
        max_size = min(AUTO_MAX_SIZE, small.shape[0], small.shape[1])
        sizes = []
        s = float(AUTO_MIN_SIZE)
        while s <= max_size:
            sizes.append(int(round(s)))
            s *= AUTO_SIZE_STEP
        for size in (sizes if not known_size_full else []):
            cs = max(10, int(round(size * c)))
            scores = []
            for cid in probes:
                tpl, mask = _masked_template(rgba[cid], cs)
                scores.append(float(_match_masked(coarse, tpl, mask).max()))
            scores.sort(reverse=True)
            quality = sum(scores[:3]) / max(1, len(scores[:3]))
            if quality > best_quality:
                best_size, best_quality = size, quality
        if known_size_full:   # screen profile already knows the icon size: skip calibration
            best_size = max(AUTO_MIN_SIZE // 2, int(round(known_size_full * f)))
        if best_size is None:
            return {}
        # refine around the coarse optimum at full matching resolution
        refine = [] if known_size_full else sorted(
            {max(AUTO_MIN_SIZE // 2, int(round(best_size * r))) for r in (0.94, 0.97, 1.0, 1.03, 1.06)})
        best_q2 = -1.0
        for size in refine:
            scores = []
            for cid in probes[:4]:
                tpl, mask = _masked_template(rgba[cid], size)
                scores.append(float(_match_masked(small, tpl, mask).max()))
            scores.sort(reverse=True)
            q = sum(scores[:3]) / max(1, len(scores[:3]))
            if q > best_q2:
                best_q2, best_size = q, size
        size = best_size
        self._last_icon_px_full = int(round(size / f))

        # 2) candidate locations for every currency at the calibrated size
        cand: List[Tuple[float, str, Tuple[int, int, int, int]]] = []   # small-image coords
        cs = max(10, int(round(size * c)))
        pad = max(4, size // 4)
        for cid, arr in rgba.items():
            tpl_c, mask_c = _masked_template(arr, cs)
            peaks = _top_peaks(_match_masked(coarse, tpl_c, mask_c), AUTO_PEAKS, max(3, cs // 2))
            for _, px, py in peaks:
                x0 = max(0, int(px / c) - pad)
                y0 = max(0, int(py / c) - pad)
                x1 = min(small.shape[1], x0 + size + 2 * pad)
                y1 = min(small.shape[0], y0 + size + 2 * pad)
                tpl, mask = _masked_template(arr, size)
                res = _match_masked(small[y0:y1, x0:x1], tpl, mask)
                _, mx, _, loc = cv2.minMaxLoc(res)
                if mx >= AUTO_CANDIDATE:
                    cand.append((float(mx), cid, (x0 + loc[0], y0 + loc[1], size, size)))

        # 3) decide each slot: every currency that fits it is composited onto the
        #    slot's own background and compared on identical pixels (handles the
        #    lookalike Lesser/Greater/Perfect tiers fairly).
        occ_small = [tuple(int(round(v * f)) for v in ob) for ob in occupied]
        cand.sort(key=lambda t: -t[0])
        clusters: List[List[Tuple[float, str, Tuple[int, int, int, int]]]] = []
        for item in cand:
            if any(_iou(item[2], ob) >= 0.3 for ob in occ_small):
                continue
            for cl in clusters:
                if _iou(item[2], cl[0][2]) >= 0.3:
                    if all(x[1] != item[1] for x in cl):
                        cl.append(item)
                    break
            else:
                clusters.append([item])

        decided: List[Tuple[float, str, Tuple[int, int, int, int], bool]] = []
        for cl in clusters:
            if cl[0][0] < AUTO_THRESHOLD:          # nothing fits this spot well enough
                continue
            x, y, w, h = cl[0][2]
            sp = 2
            X0, Y0 = max(0, x - sp), max(0, y - sp)
            patch = small[Y0: min(small.shape[0], y + h + sp), X0: min(small.shape[1], x + w + sp)]
            union = np.zeros((h, w), np.uint8)
            tpls = {}
            for _, cid, _ in cl:
                r = cv2.resize(rgba[cid], (w, h), interpolation=cv2.INTER_AREA)
                tpls[cid] = r
                union |= (r[:, :, 3] > 40).astype(np.uint8)
            core = small[y: y + h, x: x + w]
            if core.shape[:2] != (h, w):
                continue
            bg_px = core[union == 0]
            if len(bg_px) >= 8:
                bg = np.median(bg_px, axis=0)
            else:
                flat = core.reshape(-1, 3)
                bg = np.median(flat[np.argsort(flat.sum(1))[: max(1, len(flat) // 10)]], axis=0)
            top = int(h * AUTO_TOP_MASK)
            scored = []
            for _, cid, _ in cl:
                r = tpls[cid].astype(np.float32)
                a = r[:, :, 3:4] / 255.0
                comp = (r[:, :, :3] * a + bg.reshape(1, 1, 3) * (1 - a)).astype(np.uint8)
                res = cv2.matchTemplate(patch[top:, :] if patch.shape[0] > top else patch,
                                        np.ascontiguousarray(comp[top:, :]), cv2.TM_CCOEFF_NORMED)
                res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
                scored.append((float(res.max()), cid))
            scored.sort(reverse=True)
            best_score, best_cid = scored[0]
            if best_score < AUTO_SLOT_ACCEPT:
                continue
            unsure = best_score < AUTO_CONFIDENT or (
                len(scored) > 1 and best_score - scored[1][0] < AUTO_AMBIGUOUS_MARGIN)
            decided.append((best_score, best_cid, (x, y, w, h), unsure))

        # a currency occupies only one slot. Shared-artwork tiers: give each matching
        # slot a different tier in reading order and ask the user to confirm.
        decided.sort(key=lambda t: -t[0])
        by_rep: Dict[str, list] = {}
        for item in decided:
            by_rep.setdefault(item[1], []).append(item)
        assigned: List[Tuple[float, str, Tuple[int, int, int, int], bool]] = []
        for rep, items in by_rep.items():
            members = groups.get(rep, [rep])
            if len(members) == 1:
                assigned.append(items[0])
                continue
            items = items[: len(members)]
            row = max(1, size // 2)
            items.sort(key=lambda t: (t[2][1] // row, t[2][0]))
            for member, (score, _, b, _) in zip(members, items):
                assigned.append((score, member, b, True))
            if len(items) >= 1:
                notes.append("Tiers share the same icon art (" + " / ".join(
                    currencies.get(m, m) for m in members) + ") - please confirm which tier each slot is.")
        hits: Dict[str, ScanHit] = {}
        for score, cid, (x, y, w, h), unsure in assigned:
            box = (int(round(x / f)), int(round(y / f)), int(round(w / f)), int(round(h / f)))
            qty = _read_qty_for_box(img, box)
            hits[cid] = ScanHit(cid, currencies.get(cid, cid), qty, round(score, 3), "icon", box, unsure)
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
