"""Tests for automatic stash recognition from downloaded currency icons.

Everything here is synthetic: icons are generated RGBA patterns and stash
screenshots are composed in memory.  No network access, no real game art.

Run from the project folder:
    python -m unittest discover -s tests -v
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageEnhance, ImageFont  # noqa: E402

import api_fetcher  # noqa: E402
import stash_scanner  # noqa: E402
from api_fetcher import Currency, MarketFetcher, MarketSnapshot, icon_filename  # noqa: E402
from stash_scanner import StashScanner  # noqa: E402

ICON_SRC = 108

DISTINCT_IDS = ["divine", "exalted", "chaos", "alch", "aug", "transmute",
                "annul", "chance", "vaal", "scrap", "gcp", "bauble"]
TIER_IDS = ["regal", "greater-regal-orb", "perfect-regal-orb"]
ALL_IDS = DISTINCT_IDS + TIER_IDS
NAMES = {cid: cid.replace("-", " ").title() for cid in ALL_IDS}

# shapes used as alpha masks so the icons also differ in silhouette
_SHAPES = ["circle", "square", "diamond", "triangle", "hex", "ring"]


def _shape_mask(kind: str, n: int = ICON_SRC) -> np.ndarray:
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    c = (n - 1) / 2.0
    dx, dy = xx - c, yy - c
    r = n * 0.44
    if kind == "circle":
        m = dx * dx + dy * dy <= r * r
    elif kind == "square":
        m = (np.abs(dx) <= r * 0.85) & (np.abs(dy) <= r * 0.85)
    elif kind == "diamond":
        m = np.abs(dx) + np.abs(dy) <= r * 1.15
    elif kind == "triangle":
        m = (dy <= r * 0.9) & (dy >= -r * 0.95 + 2 * np.abs(dx) * 0.95)
    elif kind == "hex":
        m = (np.abs(dy) <= r * 0.87) & (np.abs(dx) * 0.87 + np.abs(dy) * 0.5 <= r * 0.87)
    else:  # ring
        d2 = dx * dx + dy * dy
        m = (d2 <= r * r) & (d2 >= (r * 0.35) ** 2)
    return m


def make_icon(seed: int, shape: str) -> Image.Image:
    """A 108x108 RGBA icon: smooth random colour texture inside a shape."""
    rng = np.random.RandomState(seed)
    low = rng.randint(30, 256, size=(7, 7, 3)).astype(np.uint8)
    tex = np.array(Image.fromarray(low, "RGB").resize((ICON_SRC, ICON_SRC), Image.BICUBIC))
    # add a few bright stripes for extra structure
    for _ in range(3):
        y = rng.randint(10, ICON_SRC - 10)
        tex[y:y + 4, :, :] = rng.randint(150, 256, size=3)
    alpha = np.where(_shape_mask(shape), 255, 0).astype(np.uint8)
    rgba = np.dstack([tex, alpha])
    return Image.fromarray(rgba, "RGBA")


def write_icons(icons_dir: str, ids=ALL_IDS, ext: str = ".png") -> dict:
    os.makedirs(icons_dir, exist_ok=True)
    out = {}
    tier_art = make_icon(999, "hex")
    for i, cid in enumerate(ids):
        icon = tier_art if cid in TIER_IDS else make_icon(100 + i * 7, _SHAPES[i % len(_SHAPES)])
        path = os.path.join(icons_dir, f"{cid}{ext}")
        if ext == ".webp":
            icon.save(path, "WEBP", lossless=True)
        else:
            icon.save(path, "PNG")
        out[cid] = icon
    return out


def _font(px: int):
    try:
        return ImageFont.load_default(size=px)
    except TypeError:  # older Pillow
        return ImageFont.load_default()


def compose_stash(icons: dict, placed: list, size=(1280, 720), icon_px=40,
                  origin=(60, 80), cols=12, brightness=1.0, jpeg=False, seed=5):
    """Return (image, truth) where truth = {cid: (x, y, w, h)}."""
    W, H = size
    rng = np.random.RandomState(seed)
    bg = rng.randint(12, 38, size=(H // 4 + 1, W // 4 + 1, 3)).astype(np.uint8)
    bg = Image.fromarray(bg, "RGB").resize((W, H), Image.BILINEAR)
    noise = rng.randint(-6, 7, size=(H, W, 1))
    arr = np.clip(np.array(bg).astype(np.int16) + noise, 0, 255).astype(np.uint8)
    img = Image.fromarray(arr, "RGB")
    draw = ImageDraw.Draw(img)

    slot = int(round(icon_px * 1.3))
    gap = max(2, icon_px // 10)
    rows = 4
    # grid of slots (empty ones included)
    for r in range(rows):
        for c in range(cols):
            x0 = origin[0] + c * (slot + gap)
            y0 = origin[1] + r * (slot + gap)
            draw.rectangle([x0, y0, x0 + slot - 1, y0 + slot - 1], fill=(8, 8, 10), outline=(70, 60, 40))

    truth = {}
    font = _font(max(9, icon_px // 4))
    for k, cid in enumerate(placed):
        r, c = divmod(k * 2 + (k // cols), cols)  # spread icons over the grid
        r = r % rows
        sx = origin[0] + c * (slot + gap) + (slot - icon_px) // 2
        sy = origin[1] + r * (slot + gap) + (slot - icon_px) // 2
        ic = icons[cid].resize((icon_px, icon_px), Image.LANCZOS)
        img.paste(ic, (sx, sy), ic)
        draw.text((sx + 1, sy), str(10 + 37 * k), fill=(255, 255, 255), font=font)
        truth[cid] = (sx, sy, icon_px, icon_px)

    if brightness != 1.0:
        img = ImageEnhance.Brightness(img).enhance(brightness)
    if jpeg:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        buf.seek(0)
        img = Image.open(buf).convert("RGB")
    return img, truth


def icon_hits(hits):
    return {h.currency_id: h for h in hits if h.method == "icon"}


class _TmpMixin:
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="poe2_scan_test_")
        self.icons_dir = os.path.join(self.tmp, "icons")
        self.profile_dir = os.path.join(self.tmp, "profile")
        self.templates_dir = os.path.join(self.tmp, "templates")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scanner(self):
        return StashScanner(self.templates_dir, icons_dir=self.icons_dir, profile_dir=self.profile_dir)

    def assertBoxNear(self, got, want, tol_frac=0.15, msg=""):
        self.assertIsNotNone(got, msg)
        tol = max(3, want[2] * tol_frac)
        for g, w in zip(got, want):
            self.assertLessEqual(abs(g - w), tol, f"{msg} box {got} vs truth {want}")


@unittest.skipUnless(stash_scanner.HAS_CV, "OpenCV not installed")
class AutoCalibrationTests(_TmpMixin, unittest.TestCase):
    PLACED = ["divine", "exalted", "chaos", "alch", "aug", "transmute", "annul", "chance"]

    def test_icon_files_finds_cached_icons(self):
        write_icons(self.icons_dir, ids=["divine", "chaos"], ext=".webp")
        files = self.scanner().icon_files({"divine": "D", "chaos": "C", "mirror": "M"})
        self.assertEqual(set(files), {"divine", "chaos"})
        self.assertTrue(files["divine"].endswith("divine.webp"))

    def test_first_scan_calibrates(self):
        icons = write_icons(self.icons_dir)
        img, truth = compose_stash(icons, self.PLACED, size=(1280, 720), icon_px=40)
        sc = self.scanner()
        hits, notes = sc.scan(img, NAMES)
        got = icon_hits(hits)
        missing = set(self.PLACED) - set(got)
        self.assertFalse(missing, f"placed icons not found: {missing}; notes={notes}")
        false_pos = set(got) - set(self.PLACED)
        self.assertFalse(false_pos, f"false positives for unplaced ids: {false_pos}")
        for cid in self.PLACED:
            self.assertBoxNear(got[cid].box, truth[cid], msg=cid)
            self.assertFalse(got[cid].uncertain, f"{cid} unexpectedly uncertain ({got[cid].confidence})")
        st = sc.calibration_status()
        self.assertTrue(st["calibrated"], st)
        self.assertEqual(st["resolution"], "1280x720")
        self.assertLessEqual(abs(st["icon_px"] - 40), 4, f"icon_px {st['icon_px']} vs 40")
        self.assertGreaterEqual(st["slots"], len(self.PLACED))
        self.assertTrue(any("Auto-calibrated" in n for n in notes), notes)
        # native crops are saved per resolution
        self.assertTrue(os.path.isfile(os.path.join(self.profile_dir, "1280x720", "divine.png")))

    def test_downscaled_hd_screenshot_with_brightness_and_jpeg(self):
        icons = write_icons(self.icons_dir, ext=".webp")
        placed = ["divine", "exalted", "chaos", "vaal", "scrap", "gcp"]
        img, truth = compose_stash(icons, placed, size=(1920, 1080), icon_px=56,
                                   origin=(100, 140), brightness=1.2, jpeg=True, seed=9)
        sc = self.scanner()
        hits, notes = sc.scan(img, NAMES)
        got = icon_hits(hits)
        self.assertEqual(set(got), set(placed), f"notes={notes}")
        for cid in placed:
            self.assertBoxNear(got[cid].box, truth[cid], msg=cid)
        st = sc.calibration_status()
        self.assertEqual(st["resolution"], "1920x1080")
        self.assertLessEqual(abs(st["icon_px"] - 56), 56 * 0.10, st)

    def test_profile_fast_path(self):
        icons = write_icons(self.icons_dir)
        img, truth = compose_stash(icons, self.PLACED, size=(1280, 720), icon_px=40)
        sc = self.scanner()
        t0 = time.perf_counter()
        hits1, _ = sc.scan(img, NAMES)
        first = time.perf_counter() - t0

        img2, _ = compose_stash(icons, self.PLACED, size=(1280, 720), icon_px=40,
                                brightness=0.8, seed=5)
        sc2 = self.scanner()  # fresh instance: profile must come from disk
        t0 = time.perf_counter()
        hits2, notes2 = sc2.scan(img2, NAMES)
        second = time.perf_counter() - t0

        self.assertEqual(set(icon_hits(hits1)), set(icon_hits(hits2)), notes2)
        recognised = any("saved slot(s) recognised" in n for n in notes2)
        self.assertTrue(recognised or second < first,
                        f"no fast path: first={first:.2f}s second={second:.2f}s notes={notes2}")
        self.assertTrue(recognised, f"profile slots were not re-used: {notes2}")
        for cid in self.PLACED:
            self.assertBoxNear(icon_hits(hits2)[cid].box, truth[cid], msg=cid)

    def test_shared_art_tiers(self):
        icons = write_icons(self.icons_dir)
        placed = ["divine", "exalted", "chaos"] + TIER_IDS
        img, _ = compose_stash(icons, placed, size=(1280, 720), icon_px=40)
        sc = self.scanner()
        hits, notes = sc.scan(img, NAMES)
        got = icon_hits(hits)
        for cid in TIER_IDS:
            self.assertIn(cid, got, f"tier {cid} not detected; notes={notes}")
            self.assertTrue(got[cid].uncertain, f"tier {cid} should be flagged uncertain")
        boxes = [got[c].box for c in TIER_IDS]
        self.assertEqual(len({b[:2] for b in boxes}), 3, f"tiers must occupy distinct slots: {boxes}")
        self.assertTrue(any("confirm which tier" in n for n in notes), notes)
        self.assertTrue(any(n.startswith("Please confirm") for n in notes), notes)
        for cid in ("divine", "exalted", "chaos"):
            self.assertIn(cid, got)
            self.assertFalse(got[cid].uncertain)

    def test_learn_correction_relabels_profile_slot(self):
        icons = write_icons(self.icons_dir)
        img, _ = compose_stash(icons, self.PLACED, size=(1280, 720), icon_px=40)
        sc = self.scanner()
        hits, _ = sc.scan(img, NAMES)
        got = icon_hits(hits)
        self.assertIn("divine", got)
        box = list(got["divine"].box)

        self.assertTrue(sc.learn_correction("divine", "gcp"))
        with open(os.path.join(self.profile_dir, "profile.json"), encoding="utf-8") as fh:
            prof = json.load(fh)
        slots = prof["screens"]["1280x720"]["slots"]
        self.assertIn("gcp", slots)
        self.assertNotIn("divine", slots)
        self.assertEqual(slots["gcp"], box)
        self.assertTrue(os.path.isfile(os.path.join(self.profile_dir, "1280x720", "gcp.png")))
        self.assertFalse(os.path.isfile(os.path.join(self.profile_dir, "1280x720", "divine.png")))

        # ids not in the last scan, or no-op relabels, are refused
        self.assertFalse(sc.learn_correction("bauble", "vaal"))
        self.assertFalse(sc.learn_correction("exalted", "exalted"))

        # the corrected label sticks on the next scan of the same screen
        hits2, notes2 = self.scanner().scan(img, NAMES)
        got2 = icon_hits(hits2)
        self.assertIn("gcp", got2, notes2)
        self.assertNotIn("divine", got2, notes2)

    def test_learn_correction_without_scan(self):
        self.assertFalse(self.scanner().learn_correction("divine", "chaos"))


class NoIconsTests(_TmpMixin, unittest.TestCase):
    def test_empty_icons_dir(self):
        img, _ = compose_stash({}, [], size=(640, 360), icon_px=30)
        hits, notes = self.scanner().scan(img, NAMES)
        self.assertEqual([h for h in hits if h.method == "icon"], [])
        self.assertTrue(any("icons" in n.lower() and "download" in n.lower() for n in notes), notes)
        self.assertFalse(self.scanner().calibration_status()["calibrated"])

    def test_scan_none(self):
        hits, notes = self.scanner().scan(None, NAMES)
        self.assertEqual(hits, [])
        self.assertTrue(notes)

    def test_uncalibrated_status(self):
        st = self.scanner().calibration_status()
        self.assertEqual(st, {"calibrated": False, "resolution": None, "icon_px": None,
                              "slots": 0, "updated": 0})

    def test_corrupt_icon_does_not_crash(self):
        os.makedirs(self.icons_dir, exist_ok=True)
        with open(os.path.join(self.icons_dir, "divine.png"), "wb") as fh:
            fh.write(b"not an image")
        img, _ = compose_stash({}, [], size=(640, 360), icon_px=30)
        hits, notes = self.scanner().scan(img, NAMES)
        self.assertIsInstance(hits, list)
        self.assertTrue(notes)


# --------------------------------------------------------------------------- #
# api_fetcher icon download
# --------------------------------------------------------------------------- #
class _FakeResp:
    def __init__(self, status=200, content=b"\x89PNGfake"):
        self.status_code = status
        self.content = content
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class IconDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="poe2_icons_test_")
        self.icons_dir = os.path.join(self.tmp, "icons")
        self.fetcher = MarketFetcher(os.path.join(self.tmp, "cache"), icons_dir=self.icons_dir)
        self.calls = []
        self.responses = {}
        self._gap = api_fetcher.ICON_REQUEST_GAP_S
        api_fetcher.ICON_REQUEST_GAP_S = 0

        def fake_get(url, *a, **k):
            self.calls.append(url)
            if not url.startswith("https://assets.poe.ninja/"):
                raise AssertionError(f"unexpected request to {url}")
            return self.responses.get(url, _FakeResp())

        self.fetcher.session.get = fake_get

    def tearDown(self):
        api_fetcher.ICON_REQUEST_GAP_S = self._gap
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _snap(self, images: dict) -> MarketSnapshot:
        curs = {cid: Currency(cid, cid.title(), 1.0, image=url) for cid, url in images.items()}
        return MarketSnapshot("Standard", curs, [], "live", time.time())

    def test_icon_filename(self):
        self.assertEqual(icon_filename("divine", "https://assets.poe.ninja/a/b/divine.png?v=2"), "divine.png")
        self.assertEqual(icon_filename("divine", "https://assets.poe.ninja/x.webp"), "divine.webp")
        self.assertEqual(icon_filename("divine", "https://assets.poe.ninja/x.gif"), "divine.webp")
        self.assertEqual(icon_filename("divine"), "divine.webp")
        name = icon_filename('a/b\\c:d*e?"f<g>h|i j', "https://assets.poe.ninja/x.PNG")
        self.assertTrue(name.endswith(".png"), name)
        for ch in '/\\:*?"<>| ':
            self.assertNotIn(ch, name[:-4])
        self.assertEqual(icon_filename("///", ""), "item.webp")

    def test_icon_filename_matches_scanner_lookup(self):
        # files written by the fetcher must be found by the scanner
        tmp = os.path.join(self.tmp, "scan")
        sc = StashScanner(os.path.join(tmp, "t"), icons_dir=self.icons_dir)
        cid = "greater regal-orb"
        with open(os.path.join(self.icons_dir, icon_filename(cid, "https://assets.poe.ninja/a.png")), "wb") as fh:
            fh.write(b"x")
        self.assertIn(cid, sc.icon_files({cid: "Greater Regal"}))

    def test_download_only_ninja_and_skip_cached(self):
        snap = self._snap({
            "divine": "https://assets.poe.ninja/img/divine.png",
            "chaos": "https://assets.poe.ninja/img/chaos.webp",
            "evil": "https://evil.example.com/chaos.png",
            "http": "http://assets.poe.ninja/img/http.png",
            "blank": "",
            "cached": "https://assets.poe.ninja/img/cached.png",
        })
        with open(os.path.join(self.icons_dir, "cached.png"), "wb") as fh:
            fh.write(b"old")
        n = self.fetcher.download_icons(snap)
        self.assertEqual(n, 2)
        self.assertEqual(sorted(self.calls), ["https://assets.poe.ninja/img/chaos.webp",
                                              "https://assets.poe.ninja/img/divine.png"])
        self.assertEqual(sorted(os.listdir(self.icons_dir)), ["cached.png", "chaos.webp", "divine.png"])
        with open(os.path.join(self.icons_dir, "cached.png"), "rb") as fh:
            self.assertEqual(fh.read(), b"old")
        # second run downloads nothing
        self.calls.clear()
        self.assertEqual(self.fetcher.download_icons(snap), 0)
        self.assertEqual(self.calls, [])

    def test_download_stops_on_429(self):
        urls = {f"c{i}": f"https://assets.poe.ninja/img/c{i}.png" for i in range(5)}
        snap = self._snap(urls)
        self.responses[urls["c1"]] = _FakeResp(429)
        n = self.fetcher.download_icons(snap)
        self.assertEqual(n, 1)
        self.assertEqual(len(self.calls), 2, self.calls)
        self.assertEqual(os.listdir(self.icons_dir), ["c0.png"])
        self.assertTrue(any("rate limited" in s for s in snap.notes), snap.notes)

    def test_download_error_and_empty_content(self):
        urls = {"a": "https://assets.poe.ninja/a.png", "b": "https://assets.poe.ninja/b.png",
                "c": "https://assets.poe.ninja/c.png"}
        self.responses[urls["a"]] = _FakeResp(500)
        self.responses[urls["b"]] = _FakeResp(200, b"")
        snap = self._snap(urls)
        self.assertEqual(self.fetcher.download_icons(snap), 1)
        self.assertEqual(os.listdir(self.icons_dir), ["c.png"])
        self.assertTrue(any("not downloaded" in s for s in snap.notes), snap.notes)

    def test_no_icons_dir(self):
        f = MarketFetcher(os.path.join(self.tmp, "cache2"))
        snap = self._snap({"divine": "https://assets.poe.ninja/d.png"})
        self.assertEqual(f.download_icons(snap), 0)
        self.assertEqual(f.ensure_icons(snap), 0)

    def test_ensure_icons_looks_up_overview(self):
        snap = self._snap({"divine": "", "chaos": ""})
        got = []

        def fake_api(path, **params):
            got.append((path, params))
            return {"items": [
                {"id": "divine", "name": "Divine Orb", "image": "https://assets.poe.ninja/i/divine.png"},
                {"id": "chaos", "name": "Chaos Orb", "image": "https://assets.poe.ninja/i/chaos.png"},
                {"id": "odd", "name": "Odd", "image": "https://elsewhere.example/odd.png"},
                {"name": "no id"},
            ]}

        self.fetcher._get = fake_api
        progress = []
        n = self.fetcher.ensure_icons(snap, progress.append)
        self.assertEqual(n, 2)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][0], "/economy/exchange/current/overview")
        self.assertEqual(got[0][1].get("league"), "Standard")
        self.assertEqual(sorted(os.listdir(self.icons_dir)), ["chaos.png", "divine.png"])
        self.assertTrue(progress)

    def test_ensure_icons_with_urls_skips_overview(self):
        snap = self._snap({"divine": "https://assets.poe.ninja/i/divine.png"})

        def boom(*a, **k):
            raise AssertionError("overview should not be fetched when URLs are known")

        self.fetcher._get = boom
        self.assertEqual(self.fetcher.ensure_icons(snap), 1)

    def test_currency_image_roundtrip(self):
        snap = self._snap({"divine": "https://assets.poe.ninja/i/divine.png"})
        back = MarketSnapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
        self.assertEqual(back.currencies["divine"].image, "https://assets.poe.ninja/i/divine.png")
        self.assertEqual(Currency("x", "X", 1.0).image, "")


if __name__ == "__main__":
    unittest.main()
