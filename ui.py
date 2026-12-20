"""
ui.py - CustomTkinter GUI for the PoE 2 Currency Exchange Arbitrage Scanner.

* No network traffic at startup: the last cached snapshot (or demo data) is
  shown until the user presses "Refresh Market Data".
* All slow work (market refresh, loop search, stash scanning) runs in daemon
  threads; results come back through a queue.Queue polled with after(100).
  Worker threads never touch Tk widgets.
* The app never reads game memory, never injects input and never automates
  trades. It only does maths on public market data and on screenshots the user
  explicitly hands to it.
"""
from __future__ import annotations

import json
import re
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

try:
    from PIL import Image, ImageTk
except Exception:  # pragma: no cover - Pillow ships with customtkinter setups
    Image = None
    ImageTk = None

from api_fetcher import FALLBACK_LEAGUES, CooldownActive, MarketFetcher
from arbitrage_engine import ArbitrageEngine, EngineSettings, consolidate
from database import Database
from poe_account import (MANAGE_APPS_URL, AccountConfig, AuthError, NotConfigured, NotSupported, PoEAccount,
                         TokenExpired)
from sync_service import SyncService
from trade_import import ImportFormatError, parse_export

try:
    from stash_scanner import (
        SnipOverlay,
        StashScanner,
        grab_clipboard_image,
        load_image_file,
        scanner_capabilities,
    )
    _SCANNER_IMPORT_ERROR = None
except Exception as _exc:  # scanner deps (opencv/tesseract) are optional
    SnipOverlay = StashScanner = grab_clipboard_image = load_image_file = scanner_capabilities = None
    _SCANNER_IMPORT_ERROR = str(_exc)

# --------------------------------------------------------------------------- #
# Theme
# --------------------------------------------------------------------------- #
BG = "#0e0c0a"
PANEL = "#17130f"
PANEL2 = "#1f1a14"
BORDER = "#3a2f1f"
GOLD = "#c8a24a"
AMBER = "#e0a526"
AMBER_HOVER = "#c48d17"
TEXT = "#e8dcc2"
MUTED = "#9c8f78"
GREEN = "#7fc97f"
RED = "#d9665b"
CONFIRM = "#ff6a2b"   # orange-red: ambiguous scan match, please confirm
ENTRY_BG = "#120f0c"
TITLE_FAMILY = "Palatino Linotype"
BODY_FAMILY = "Segoe UI"
ARROW = "\u2192"   # ->
APPROX = "\u2248"  # ~=
DOT = "\u00b7"

DEFAULT_SETTINGS = {
    "league": FALLBACK_LEAGUES[0] if FALLBACK_LEAGUES else "Standard",
    "inventory": {},
    "min_roi_pct": 2.0,
    "min_volume": 20.0,
    "spread_pct": 1.0,
    "top_n": 25,
    "liquidity_share_pct": 5.0,
    "loop_view": "All",
    "cap_mode": "stock",
    "gold_enabled": False,
    "gold_per_trade": 0.0,
    "gold_per_div": 0.0,
    "gold_per_exalt": 0.0,
    "hide_gold_ge_profit": False,
    "drawer_open": True,
    # v1.1
    "min_net_profit_ex": 0.0,
    "min_liquidity": 0.0,
    "max_age_min": 240.0,
    "friction_pct": 0.0,
    "source_mode": "best",
    "status_view": "All",
    "currency_filter": "",
    "auto_refresh": False,
    "official_data": True,
    "oauth_client_id": "",
    "oauth_redirect_uri": "http://127.0.0.1:8765/callback",
    "enable_poe2_stash_api": False,
    "results_tab": "3-Way Arbitrage",
}
SOURCE_MODES = {"Best available": "best", "Official only": "official", "Community only": "community"}
STATUS_VIEWS = ["All", "Affordable", "Needs currency", "Thin liquidity"]
LOOP_TABS = [("2-Way Arbitrage", "2-Way"), ("3-Way Arbitrage", "3-Way"), ("Multi-hop (4-6)", "N-Way")]
OVERVIEW_TAB = "Currency Overview"
AUTO_REFRESH_CHECK_MS = 60_000

INVENTORY_ROW_CAP = 80        # unowned rows shown when not searching
INVENTORY_SEARCH_CAP = 200    # rows shown while searching


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def short_name(name: str) -> str:
    """Exalted Orb -> Exalt, Chaos Orb -> Chaos, Orb of Annulment -> Annulment."""
    special = {"Exalted Orb": "Exalt", "Chaos Orb": "Chaos", "Divine Orb": "Divine"}
    if name in special:
        return special[name]
    if name.startswith("Orb of "):
        return name[len("Orb of "):]
    if name.endswith(" Orb"):
        return name[: -len(" Orb")]
    return name


def fmt_qty(x) -> str:
    if x is None:
        return "-"
    try:
        x = float(x)
    except (TypeError, ValueError):
        return str(x)
    if abs(x - round(x)) < 1e-9:
        return f"{int(round(x)):,}"
    if abs(x) >= 100:
        return f"{x:,.1f}"
    if abs(x) >= 1:
        return f"{x:,.2f}"
    return f"{x:.4g}"


def fmt_rate(x: float) -> str:
    if x >= 100:
        return f"{x:,.1f}"
    if x >= 1:
        return f"{x:,.2f}"
    return f"{x:.4g}"


def parse_number(text: str):
    """Parse '1,234' / '12.5' / '' -> float (''=0). Returns None if invalid."""
    t = (text or "").strip().replace(",", "").replace(" ", "").replace("_", "")
    if t == "":
        return 0.0
    try:
        v = float(t)
    except ValueError:
        return None
    if v != v or v < 0:  # NaN or negative
        return None
    return v


def parse_int(text: str):
    t = (text or "").strip().replace(",", "").replace(" ", "").replace("_", "")
    if t == "":
        return 0
    if not t.isdigit():
        return None
    return int(t)


# --------------------------------------------------------------------------- #
# Main application
# --------------------------------------------------------------------------- #
class App(ctk.CTk):
    def __init__(self, base_dir: str):
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        super().__init__()

        self.base_dir = base_dir
        self.data_dir = os.path.join(base_dir, "data")
        self.cache_dir = os.path.join(self.data_dir, "cache")
        self.templates_dir = os.path.join(base_dir, "templates")
        self.icons_dir = os.path.join(self.data_dir, "icons")
        self.profile_dir = os.path.join(self.data_dir, "scanner_profile")
        for d in (self.data_dir, self.cache_dir, self.templates_dir, self.icons_dir, self.profile_dir):
            os.makedirs(d, exist_ok=True)
        self.settings_path = os.path.join(self.data_dir, "settings.json")
        self.settings = self._load_settings()

        self.title("PoE 2 Currency Exchange Arbitrage Scanner")
        self.geometry("1500x900")
        self.minsize(1200, 720)
        self.configure(fg_color=BG)

        # Fonts
        self.f_title = ctk.CTkFont(family=TITLE_FAMILY, size=22, weight="bold")
        self.f_card = ctk.CTkFont(family=TITLE_FAMILY, size=16, weight="bold")
        self.f_big = ctk.CTkFont(family=TITLE_FAMILY, size=19, weight="bold")
        self.f_body = ctk.CTkFont(family=BODY_FAMILY, size=13)
        self.f_bold = ctk.CTkFont(family=BODY_FAMILY, size=13, weight="bold")
        self.f_small = ctk.CTkFont(family=BODY_FAMILY, size=11)
        self.f_btn = ctk.CTkFont(family=BODY_FAMILY, size=12, weight="bold")
        self.f_mono = ctk.CTkFont(family="Consolas", size=13)

        # State
        self.q: queue.Queue = queue.Queue()
        try:
            self.fetcher = MarketFetcher(self.cache_dir, cooldown_s=120, icons_dir=self.icons_dir)
        except TypeError:  # older api_fetcher without icon support
            self.fetcher = MarketFetcher(self.cache_dir, cooldown_s=120)
        try:
            self.fetcher.use_official = bool(self.settings.get("official_data", True))
        except Exception:
            pass
        self.db = Database(os.path.join(self.data_dir, "app.db"))
        self.account = PoEAccount(self.db, AccountConfig(
            client_id=str(self.settings.get("oauth_client_id") or ""),
            redirect_uri=str(self.settings.get("oauth_redirect_uri") or DEFAULT_SETTINGS["oauth_redirect_uri"]),
            enable_poe2_stash_api=bool(self.settings.get("enable_poe2_stash_api"))))
        self.sync = SyncService(self.db, self.fetcher, self.account)
        self._account_busy = False
        self._account_dlg = None
        self._stash_sync_job = None
        self.scanner = None
        self.scanner_error = _SCANNER_IMPORT_ERROR
        if StashScanner is not None:
            try:
                try:
                    self.scanner = StashScanner(self.templates_dir, icons_dir=self.icons_dir,
                                                profile_dir=self.profile_dir)
                except TypeError:  # older stash_scanner without auto-calibration
                    self.scanner = StashScanner(self.templates_dir)
            except Exception as exc:
                self.scanner_error = str(exc)
        self.snapshot = None
        self.engine = None
        self.loops: list = []
        self.inventory: dict = {
            k: int(v) for k, v in (self.settings.get("inventory") or {}).items()
            if isinstance(v, (int, float)) and v > 0
        }
        self.inv_rows: dict = {}        # cid -> dict(frame,name,entry,val,var)
        self.inv_invalid: set = set()
        self.hit_ids: set = set()
        self.uncertain_ids: set = set()   # scan hits the user should confirm
        self._last_scan_ids: set = set()  # every currency detected by the last scan
        self._learn_cleared: set = set()  # scanned ids the user zeroed since the last scan
        self._learn_added: set = set()    # unscanned ids the user entered since the last scan
        self._learn_job = None
        self._programmatic_set = False    # True while the app (not the user) writes an entry
        self.last_image = None
        self._thumb_img = None
        self._fetching = False
        self._scanning = False
        self._calc_gen = 0
        self._recompute_job = None
        self._save_job = None
        self._layout_job = None
        self._sort_col = "roi"
        self._sort_rev = True
        self._iid_loop: dict = {}
        self._iid_keys: dict = {}
        self.sel_loop = None
        self._help = None
        self._teacher = None

        self._build_topbar()
        self._build_body()
        self._style_tree()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind_all("<Control-v>", self._on_ctrl_v, add="+")
        self.bind_all("<Control-V>", self._on_ctrl_v, add="+")

        # Startup: NO network - cached snapshot or demo data only.
        self._load_snapshot(self.fetcher.load_startup_snapshot(self.league_combo.get().strip() or "Standard"))

        self._refresh_calibration_badge()
        self._refresh_account_badge()
        self._refresh_sync_label()
        self.after(100, self._poll_queue)
        self.after(250, self._tick_cooldown)
        self.after(AUTO_REFRESH_CHECK_MS, self._auto_refresh_tick)

    # ------------------------------------------------------------------ #
    # Settings
    # ------------------------------------------------------------------ #
    def _load_settings(self) -> dict:
        s = dict(DEFAULT_SETTINGS)
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                s.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        except Exception:
            pass
        return s

    def _collect_settings(self) -> dict:
        s = dict(self.settings)
        s["league"] = self.league_combo.get().strip() or s.get("league")
        s["inventory"] = {k: v for k, v in self.inventory.items() if v > 0}
        for key, (var, _entry, kind) in self.filter_fields.items():
            v = parse_number(var.get())
            if v is not None:
                s[key] = int(v) if kind == "int" else float(v)
        s["status_view"] = self.status_seg.get()
        s["source_mode"] = SOURCE_MODES.get(self.source_seg.get(), "best")
        s["currency_filter"] = self._currency_filter_id() or ""
        s["auto_refresh"] = bool(self.auto_switch.get())
        try:
            s["results_tab"] = self.results_tabs.get()
        except Exception:
            pass
        s["cap_mode"] = "capital" if self.cap_seg.get() == "Total capital" else "stock"
        s["gold_enabled"] = bool(self.gold_switch.get())
        s["hide_gold_ge_profit"] = bool(self.hide_gold_var.get())
        s["drawer_open"] = self._drawer_open
        return s

    def _save_settings(self) -> None:
        self._save_job = None
        try:
            self.settings = self._collect_settings()
            tmp = self.settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, indent=2)
            os.replace(tmp, self.settings_path)
        except Exception:
            pass

    def _schedule_save(self) -> None:
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(1000, self._save_settings)

    def _on_close(self) -> None:
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_settings()
        self.destroy()

    # ------------------------------------------------------------------ #
    # Widget helpers
    # ------------------------------------------------------------------ #
    def _card(self, parent, title: str = None, **kw):
        card = ctk.CTkFrame(parent, fg_color=PANEL, border_color=BORDER, border_width=1,
                            corner_radius=8, **kw)
        if title:
            ctk.CTkLabel(card, text=title, font=self.f_card, text_color=GOLD, anchor="w").pack(
                fill="x", padx=12, pady=(8, 2))
        return card

    def _button(self, parent, text, command, primary=False, **kw):
        if primary:
            opts = dict(fg_color=AMBER, hover_color=AMBER_HOVER, text_color="#1a1206",
                        font=self.f_bold, border_width=0)
        else:
            opts = dict(fg_color=PANEL2, hover_color="#2b2419", text_color=TEXT,
                        border_color=BORDER, border_width=1, font=self.f_body)
        opts.update(kw)
        return ctk.CTkButton(parent, text=text, command=command, corner_radius=6, **opts)

    def _entry(self, parent, var, width=70, **kw):
        return ctk.CTkEntry(parent, textvariable=var, width=width, fg_color=ENTRY_BG,
                            border_color=BORDER, text_color=TEXT, font=self.f_body, **kw)

    def _label(self, parent, text="", muted=False, font=None, **kw):
        return ctk.CTkLabel(parent, text=text, text_color=MUTED if muted else TEXT,
                            font=font or self.f_body, **kw)

    # ------------------------------------------------------------------ #
    # Top bar
    # ------------------------------------------------------------------ #
    def _build_topbar(self) -> None:
        bar = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, border_color=BORDER, border_width=1,
                           height=64)
        bar.pack(side="top", fill="x")
        self.topbar = bar

        ctk.CTkLabel(bar, text="\u2726 PoE 2 Exchange Arbitrage", font=self.f_title,
                     text_color=GOLD).pack(side="left", padx=(16, 18), pady=10)

        self._label(bar, "League", muted=True).pack(side="left", padx=(0, 6))
        leagues = self._league_values(self.settings.get("league"))
        self.league_combo = ctk.CTkComboBox(
            bar, values=leagues, width=230, fg_color=ENTRY_BG, border_color=BORDER,
            button_color=BORDER, button_hover_color=GOLD, text_color=TEXT, font=self.f_body,
            dropdown_fg_color=PANEL2, dropdown_text_color=TEXT, dropdown_hover_color="#2b2419",
            command=self._on_league_selected)
        self.league_combo.set(self.settings.get("league") or leagues[0])
        self.league_combo.pack(side="left", padx=(0, 12))
        try:
            self.league_combo._entry.bind("<Return>", lambda e: self._on_league_selected(self.league_combo.get()))
        except Exception:
            pass

        self.refresh_btn = self._button(bar, "\u27f3  Refresh Market Data", self._on_refresh, primary=True,
                                        width=210, height=38,
                                        font=ctk.CTkFont(family=BODY_FAMILY, size=14, weight="bold"))
        self.refresh_btn.pack(side="left", padx=(0, 12))

        cd = ctk.CTkFrame(bar, fg_color="transparent")
        cd.pack(side="left", padx=(0, 12))
        self.cooldown_bar = ctk.CTkProgressBar(cd, width=130, height=8, progress_color=AMBER,
                                               fg_color=PANEL2)
        self.cooldown_bar.set(0)
        self.cooldown_bar.pack(anchor="w", pady=(4, 2))
        self.cooldown_lbl = self._label(cd, "Ready", muted=True, font=self.f_small)
        self.cooldown_lbl.pack(anchor="w")

        # far right
        self.help_btn = ctk.CTkButton(bar, text="?", width=34, height=34, corner_radius=17,
                                      fg_color=PANEL2, hover_color="#2b2419", border_color=GOLD,
                                      border_width=2, text_color=GOLD,
                                      font=ctk.CTkFont(family=TITLE_FAMILY, size=17, weight="bold"),
                                      command=self._open_help)
        self.help_btn.pack(side="right", padx=(8, 14))
        acc = ctk.CTkFrame(bar, fg_color="transparent")
        acc.pack(side="right", padx=(8, 4))
        self.account_btn = ctk.CTkButton(
            acc, text="\U0001F517  Connect Path of Exile 2 Account", command=self._open_account,
            fg_color=PANEL2, hover_color="#2b2419", border_color=GOLD, border_width=2, text_color=GOLD,
            corner_radius=6, height=34, font=ctk.CTkFont(family=BODY_FAMILY, size=13, weight="bold"))
        self.account_btn.pack(anchor="e")
        self.account_lbl = self._label(acc, "Not connected", muted=True, font=self.f_small)
        self.account_lbl.pack(anchor="e")
        self.updated_lbl = self._label(bar, "Last updated -", muted=True)
        self.updated_lbl.pack(side="right", padx=(8, 8))
        self.status_lbl = self._label(bar, "", muted=True, anchor="w")
        self.status_lbl.pack(side="left", fill="x", expand=True, padx=(4, 4))

    def _league_values(self, current=None) -> list:
        vals = list(self.fetcher.cached_leagues() if hasattr(self, "fetcher") else FALLBACK_LEAGUES)
        if current and current not in vals:
            vals.insert(0, current)
        return vals or ["Standard"]

    def _on_league_selected(self, league) -> None:
        league = (league or "").strip()
        if not league or self._fetching:
            return
        if self.snapshot is not None and self.snapshot.league == league:
            return
        # Offline switch: cached snapshot for that league or demo data.
        self._load_snapshot(self.fetcher.load_startup_snapshot(league))
        self._schedule_save()

    # ------------------------------------------------------------------ #
    # Body layout
    # ------------------------------------------------------------------ #
    def _build_body(self) -> None:
        body = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        body.pack(side="top", fill="both", expand=True)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(body, fg_color=BG, width=350, corner_radius=0)
        left.grid(row=0, column=0, sticky="nsw", padx=(10, 5), pady=10)
        left.grid_propagate(False)
        left.pack_propagate(False)
        self._build_scanner_card(left)
        self._build_capital_card(left)
        self._build_inventory_card(left)

        main = ctk.CTkFrame(body, fg_color=BG, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew", padx=(5, 10), pady=10)
        self._build_main(main)

    # -- Stash scanner card ------------------------------------------------
    def _build_scanner_card(self, parent) -> None:
        card = self._card(parent, "Stash Scanner")
        card.pack(fill="x", pady=(0, 8))
        self.calib_badge = ctk.CTkLabel(card, text="", font=self.f_small, text_color=MUTED, anchor="w",
                                        fg_color=PANEL2, corner_radius=10, height=22)
        self.calib_badge.pack(anchor="w", padx=12, pady=(0, 4))

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=10, pady=(2, 2))
        btns.grid_columnconfigure((0, 1), weight=1)
        self.paste_btn = self._button(btns, "Paste Screenshot (Ctrl+V)", self._paste_image,
                                      primary=True, height=32, font=self.f_btn)
        self.upload_btn = self._button(btns, "Upload Screenshot", self._on_upload, primary=True, height=32,
                                       font=self.f_btn)
        self.paste_btn.grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self.upload_btn.grid(row=0, column=1, sticky="ew", padx=2, pady=2)

        ctk.CTkLabel(card, text="Open your Currency Stash Tab in game, take a full-screen screenshot "
                                "(Win+Shift+S or PrtSc), then paste it here.",
                     text_color=MUTED, font=self.f_small, justify="left", anchor="w",
                     wraplength=320).pack(fill="x", padx=12, pady=(2, 2))

        links = ctk.CTkFrame(card, fg_color="transparent")
        links.pack(fill="x", padx=8, pady=(0, 2))
        link_opts = dict(fg_color="transparent", hover_color=PANEL2, text_color=GOLD,
                         font=self.f_small, height=22, corner_radius=4, border_width=0)
        self.snip_btn = ctk.CTkButton(links, text="Snip screen", width=10, command=self._on_snip, **link_opts)
        self.snip_btn.pack(side="left")
        self.fix_btn = ctk.CTkButton(links, text="Fix a misread icon...", width=10,
                                     command=self._open_teacher, **link_opts)
        self.fix_btn.pack(side="right")

        trade = ctk.CTkFrame(card, fg_color="transparent")
        trade.pack(fill="x", padx=10, pady=(0, 2))
        trade.grid_columnconfigure((0, 1), weight=1)
        self.trade_btn = self._button(trade, "Import from Trade Site", self._import_trade_clipboard, height=28,
                                      font=self.f_btn)
        self.trade_btn.grid(row=0, column=0, sticky="ew", padx=2)
        self._button(trade, "Extension setup...", self._open_extension_help, height=28,
                     font=self.f_small).grid(row=0, column=1, sticky="ew", padx=2)

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(2, 10))
        self.thumb_lbl = ctk.CTkLabel(row, text="no image", width=96, height=64, fg_color=PANEL2,
                                      corner_radius=4, text_color=MUTED, font=self.f_small)
        self.thumb_lbl.pack(side="left")
        self.scan_status = ctk.CTkLabel(row, text=self._capabilities_text(), text_color=MUTED,
                                        font=self.f_small, justify="left", anchor="nw", wraplength=210)
        self.scan_status.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.sync_lbl = ctk.CTkLabel(card, text="", font=self.f_small, text_color=MUTED, anchor="w",
                                     justify="left", wraplength=320)
        self.sync_lbl.pack(fill="x", padx=12, pady=(0, 6))
        if self.scanner is None:
            for b in (self.upload_btn, self.paste_btn, self.snip_btn, self.fix_btn):
                b.configure(state="disabled")

    def _capabilities_text(self) -> str:
        if self.scanner is None:
            return f"Scanner unavailable: {self.scanner_error or 'module missing'}. Enter amounts manually."
        try:
            caps = scanner_capabilities() or {}
        except Exception:
            caps = {}
        cv = "OpenCV \u2713" if caps.get("opencv") else "OpenCV \u2717"
        ts = "Tesseract \u2713" if caps.get("tesseract") else "Tesseract \u2717 (numbers need manual entry)"
        return f"Every currency is recognised automatically.\n{cv} {DOT} {ts}"

    def _calibration_status(self) -> dict:
        fn = getattr(self.scanner, "calibration_status", None) if self.scanner is not None else None
        if fn is None:
            return {}
        try:
            return fn() or {}
        except Exception:
            return {}

    def _refresh_calibration_badge(self) -> None:
        badge = getattr(self, "calib_badge", None)
        if badge is None:
            return
        if self.scanner is None:
            badge.configure(text="  Scanner unavailable  ", text_color=MUTED)
            return
        st = self._calibration_status()
        if st.get("calibrated"):
            parts = ["\u2713 Auto-Calibrated for Your Screen"]
            if st.get("resolution"):
                parts.append(str(st["resolution"]))
            if st.get("slots"):
                parts.append(f"{st['slots']} slots")
            badge.configure(text="  " + f" {DOT} ".join(parts) + "  ", text_color=GREEN)
        else:
            badge.configure(text="  Not calibrated yet - paste one stash screenshot  ", text_color=MUTED)

    # -- Capital card ------------------------------------------------------
    def _build_capital_card(self, parent) -> None:
        card = self._card(parent, "Total Liquid Capital")
        card.pack(fill="x", pady=(0, 8))
        self.cap_lbls = {}
        for cid in ("exalted", "chaos", "divine"):
            lbl = ctk.CTkLabel(card, text="", font=self.f_big, text_color=TEXT, anchor="w")
            lbl.pack(fill="x", padx=14, pady=0)
            self.cap_lbls[cid] = lbl
        self.cap_note = ctk.CTkLabel(card, text="", font=self.f_small, text_color=MUTED, anchor="w",
                                     justify="left", wraplength=320)
        self.cap_note.pack(fill="x", padx=14, pady=(2, 10))

    # -- Inventory card ----------------------------------------------------
    def _build_inventory_card(self, parent) -> None:
        card = self._card(parent, "Currency Inventory")
        card.pack(fill="both", expand=True)
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=10, pady=(2, 4))
        self.search_var = tk.StringVar()
        self.search_entry = self._entry(top, self.search_var, width=200, placeholder_text="Search currency...")
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_var.trace_add("write", lambda *_: self._schedule_layout())
        self._button(top, "Clear", self._clear_inventory, width=64, height=28).pack(side="left", padx=(6, 0))

        self.inv_frame = ctk.CTkScrollableFrame(card, fg_color=PANEL2, corner_radius=6,
                                                scrollbar_button_color=BORDER,
                                                scrollbar_button_hover_color=GOLD)
        self.inv_frame.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        self.inv_frame.grid_columnconfigure(0, weight=1)
        self.inv_hint = ctk.CTkLabel(card, text="", font=self.f_small, text_color=MUTED, anchor="w")
        self.inv_hint.pack(fill="x", padx=12, pady=(0, 8))

    def _make_inv_row(self, cid: str) -> dict:
        frame = ctk.CTkFrame(self.inv_frame, fg_color="transparent", height=30)
        frame.grid_columnconfigure(0, weight=1)
        name = ctk.CTkLabel(frame, text=self.snapshot.name(cid), text_color=TEXT, font=self.f_body,
                            anchor="w")
        name.grid(row=0, column=0, sticky="ew", padx=(4, 4))
        var = tk.StringVar(value=str(self.inventory.get(cid, 0) or ""))
        entry = ctk.CTkEntry(frame, textvariable=var, width=74, height=26, fg_color=ENTRY_BG,
                             border_color=BORDER, text_color=TEXT, font=self.f_body, justify="right",
                             placeholder_text="0")
        entry.grid(row=0, column=1, padx=2, pady=1)
        val = ctk.CTkLabel(frame, text="", text_color=MUTED, font=self.f_small, width=78, anchor="e")
        val.grid(row=0, column=2, padx=(2, 4))
        row = {"frame": frame, "name": name, "entry": entry, "val": val, "var": var, "shown": False}
        var.trace_add("write", lambda *_a, c=cid: self._on_inv_edit(c))
        self.inv_rows[cid] = row
        self._style_inv_row(cid)
        return row

    def _style_inv_row(self, cid: str) -> None:
        row = self.inv_rows.get(cid)
        if not row:
            return
        if cid in self.inv_invalid:
            row["entry"].configure(border_color=RED, border_width=2)
        elif cid in self.uncertain_ids:
            row["entry"].configure(border_color=CONFIRM, border_width=2)
        elif cid in self.hit_ids:
            row["entry"].configure(border_color=AMBER, border_width=2)
        else:
            row["entry"].configure(border_color=BORDER, border_width=2)
        if cid in self.uncertain_ids:
            name_color = CONFIRM
        elif cid in self.hit_ids:
            name_color = AMBER
        else:
            name_color = TEXT if self.inventory.get(cid, 0) > 0 else MUTED
        row["name"].configure(text_color=name_color)
        ex = self.snapshot.value_in(cid, "exalted") if self.snapshot else None
        qty = self.inventory.get(cid, 0)
        if ex is None:
            row["val"].configure(text="unpriced")
        elif qty > 0:
            row["val"].configure(text=f"{APPROX}{fmt_qty(round(qty * ex, 2))} ex")
        else:
            row["val"].configure(text=f"{fmt_qty(round(ex, 4))} ex ea")

    def _on_inv_edit(self, cid: str) -> None:
        row = self.inv_rows.get(cid)
        if not row:
            return
        v = parse_int(row["var"].get())
        if v is None:
            self.inv_invalid.add(cid)
        else:
            self.inv_invalid.discard(cid)
            if v > 0:
                self.inventory[cid] = v
            else:
                self.inventory.pop(cid, None)
            if not self._programmatic_set:
                if cid in self.uncertain_ids and v > 0:
                    self._schedule_confirm(cid)   # user reviewed it: remember this slot
                self.uncertain_ids.discard(cid)  # the user looked at it: treat as confirmed
                self._track_correction(cid, v)
                self._refresh_inv_hint()
        self._style_inv_row(cid)
        self._schedule_recompute(350)
        self._schedule_save()
        if not self._programmatic_set:
            self._schedule_stash_sync("manual")

    def _set_inventory_value(self, cid: str, qty: int) -> None:
        qty = max(0, int(qty))
        if qty > 0:
            self.inventory[cid] = qty
        else:
            self.inventory.pop(cid, None)
        row = self.inv_rows.get(cid)
        if row:
            self._programmatic_set = True
            try:
                row["var"].set(str(qty) if qty else "")
            finally:
                self._programmatic_set = False

    def _refresh_inv_hint(self) -> None:
        try:
            text = self.inv_hint.cget("text")
            owned_n = sum(1 for q in self.inventory.values() if q > 0)
            self.inv_hint.configure(text=re.sub(r"^\d+ owned", f"{owned_n} owned", text))
        except Exception:
            pass

    # -- Silent self-improvement ------------------------------------------
    def _schedule_confirm(self, cid: str) -> None:
        pending = getattr(self, "_confirm_pending", None)
        if pending is None:
            pending = self._confirm_pending = set()
        pending.add(cid)
        job = getattr(self, "_confirm_job", None)
        if job:
            self.after_cancel(job)
        self._confirm_job = self.after(1500, self._flush_confirms)

    def _flush_confirms(self) -> None:
        self._confirm_job = None
        fn = getattr(self.scanner, "confirm_slot", None) if self.scanner is not None else None
        pending, self._confirm_pending = getattr(self, "_confirm_pending", set()), set()
        if fn is None:
            return
        saved = 0
        for cid in pending:
            if self.inventory.get(cid, 0) <= 0 or cid in self._learn_cleared:
                continue
            try:
                saved += 1 if fn(cid) else 0
            except Exception:
                pass
        if saved:
            self._refresh_calibration_badge()

    def _track_correction(self, cid: str, v: int) -> None:
        """Watch user edits after a scan: a scanned id zeroed + an unscanned id entered
        (exactly one of each) means the scanner mislabelled that slot."""
        if not self._last_scan_ids:
            return
        if cid in self._last_scan_ids:
            if v == 0:
                self._learn_cleared.add(cid)
            else:
                self._learn_cleared.discard(cid)
        else:
            if v > 0:
                self._learn_added.add(cid)
            else:
                self._learn_added.discard(cid)
        if self._learn_job:
            self.after_cancel(self._learn_job)
            self._learn_job = None
        if len(self._learn_cleared) == 1 and len(self._learn_added) == 1:
            # wait until the user stops typing before learning
            self._learn_job = self.after(1500, self._maybe_learn)

    def _maybe_learn(self) -> None:
        self._learn_job = None
        if not (len(self._learn_cleared) == 1 and len(self._learn_added) == 1):
            return
        wrong = next(iter(self._learn_cleared))
        right = next(iter(self._learn_added))
        if wrong not in getattr(self, "_scan_uncertain", set()):
            return   # only relabel slots the scanner itself flagged as uncertain
        if self.inventory.get(wrong, 0) > 0 or self.inventory.get(right, 0) <= 0:
            return
        self._learn_cleared.clear()
        self._learn_added.clear()
        fn = getattr(self.scanner, "learn_correction", None) if self.scanner is not None else None
        if fn is None:
            return
        try:
            ok = fn(wrong, right)
        except Exception:
            ok = False
        if not ok:
            return
        self._last_scan_ids.discard(wrong)
        self._last_scan_ids.add(right)
        for ids in (self.hit_ids, self.uncertain_ids):
            ids.discard(wrong)
        self.hit_ids.add(right)
        for c in (wrong, right):
            self._style_inv_row(c)
        name = self.snapshot.name(right) if self.snapshot else right
        self.scan_status.configure(text=f"Learned: that slot is {name}.", text_color=MUTED)
        self._refresh_calibration_badge()

    def _clear_inventory(self) -> None:
        if self.inventory and not messagebox.askyesno(
                "Clear inventory", "Set every currency quantity to 0?", parent=self):
            return
        for cid in list(self.inventory):
            self._set_inventory_value(cid, 0)
        self.inventory.clear()
        self.hit_ids.clear()
        self.uncertain_ids.clear()
        self._last_scan_ids = set()
        self._learn_cleared.clear()
        self._learn_added.clear()
        self.inv_invalid.clear()
        for cid in self.inv_rows:
            self._style_inv_row(cid)
        self._layout_inventory()
        self._schedule_recompute(50)
        self._schedule_save()

    def _schedule_layout(self) -> None:
        if self._layout_job:
            self.after_cancel(self._layout_job)
        self._layout_job = self.after(200, self._layout_inventory)

    def _layout_inventory(self) -> None:
        """Owned first, then by value. Rows are created lazily and cached."""
        self._layout_job = None
        if self.snapshot is None:
            return
        term = self.search_var.get().strip().lower()
        ids = set(self.snapshot.currencies) | set(self.inventory)

        def ex_val(c):
            v = self.snapshot.value_in(c, "exalted")
            return v if v is not None else -1.0

        ordered = sorted(ids, key=lambda c: (0 if self.inventory.get(c, 0) > 0 else 1,
                                             -(self.inventory.get(c, 0) * max(ex_val(c), 0))
                                             if self.inventory.get(c, 0) > 0 else -ex_val(c),
                                             self.snapshot.name(c)))
        if term:
            ordered = [c for c in ordered
                       if term in self.snapshot.name(c).lower() or term in c.lower()]
            visible = ordered[:INVENTORY_SEARCH_CAP]
        else:
            owned = [c for c in ordered if self.inventory.get(c, 0) > 0 or c in self.hit_ids]
            rest = [c for c in ordered if c not in owned][:INVENTORY_ROW_CAP]
            visible = owned + rest
        vis_set = set(visible)
        for cid, row in self.inv_rows.items():
            if cid not in vis_set and row["shown"]:
                row["frame"].grid_forget()
                row["shown"] = False
        for i, cid in enumerate(visible):
            row = self.inv_rows.get(cid) or self._make_inv_row(cid)
            row["frame"].grid(row=i, column=0, sticky="ew", pady=0)
            row["shown"] = True
            self._style_inv_row(cid)
        hidden = len(ordered) - len(visible)
        owned_n = sum(1 for v in self.inventory.values() if v > 0)
        hint = f"{owned_n} owned {DOT} {len(ordered)} currencies"
        if hidden > 0:
            hint += f" {DOT} {hidden} more - type to search"
        self.inv_hint.configure(text=hint)

    # ------------------------------------------------------------------ #
    # Main panel
    # ------------------------------------------------------------------ #
    def _build_main(self, main) -> None:
        # Data source banner
        self.banner = ctk.CTkFrame(main, fg_color=PANEL, corner_radius=8, border_width=1,
                                   border_color=BORDER)
        self.banner.pack(fill="x", pady=(0, 8))
        self.banner_tag = ctk.CTkLabel(self.banner, text="", width=110, corner_radius=4,
                                       font=self.f_bold, text_color="#120f0c")
        self.banner_tag.pack(side="left", padx=(10, 10), pady=8)
        self.banner_note = ctk.CTkLabel(self.banner, text="", text_color=TEXT, font=self.f_body,
                                        anchor="w", justify="left", wraplength=900)
        self.banner_note.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self._build_filters(main)

        # Drawer packed before results so it keeps its space at the bottom.
        self._build_drawer(main)

        res = self._card(main)
        res.pack(fill="both", expand=True, pady=(8, 0))
        head = ctk.CTkFrame(res, fg_color="transparent")
        head.pack(fill="x", padx=12, pady=(8, 0))
        self.results_lbl = ctk.CTkLabel(head, text="Arbitrage Dashboard", font=self.f_card,
                                        text_color=GOLD, anchor="w")
        self.results_lbl.pack(side="left")
        self.results_hint = ctk.CTkLabel(head, text="", font=self.f_small, text_color=MUTED, anchor="e")
        self.results_hint.pack(side="right")

        self.results_tabs = ctk.CTkTabview(
            res, fg_color=PANEL2, segmented_button_fg_color=PANEL, segmented_button_selected_color=GOLD,
            segmented_button_selected_hover_color=AMBER, segmented_button_unselected_color=PANEL2,
            segmented_button_unselected_hover_color="#2b2419", text_color=TEXT,
            command=self._on_results_tab, height=320)
        self.results_tabs.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        cols = [("route", "Exchange Route", 250, "w"), ("roi", "Net ROI %", 72, "e"),
                ("net", "Net Profit (ex)", 96, "e"), ("gross", "Gross (ex)", 78, "e"),
                ("cost", "Costs (ex)", 74, "e"), ("min_inv", "Min Investment", 120, "w"),
                ("plan", "Your Plan (stock/liquidity capped)", 300, "w"), ("liq", "Liquidity (div)", 92, "e"),
                ("depth", "Book Depth", 78, "e"), ("conf", "Confidence", 80, "w"),
                ("status", "Status", 118, "w"), ("age", "Data Age", 70, "e"), ("src", "Source", 90, "w")]
        self.col_titles = {c[0]: c[1] for c in cols}
        self.trees = {}
        for tab_name, kind in LOOP_TABS:
            tab = self.results_tabs.add(tab_name)
            self.trees[kind] = self._make_tree(tab, cols, stretch=("route", "plan"))
            self.trees[kind].bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree = self.trees["3-Way"]
        ov = self.results_tabs.add(OVERVIEW_TAB)
        top = ctk.CTkFrame(ov, fg_color="transparent")
        top.pack(fill="x", pady=(0, 4))
        self.overview_total = ctk.CTkLabel(top, text="", font=self.f_bold, text_color=TEXT, anchor="w")
        self.overview_total.pack(side="left", padx=4)
        self.overview_sync = ctk.CTkLabel(top, text="", font=self.f_small, text_color=MUTED, anchor="e")
        self.overview_sync.pack(side="right", padx=4)
        ocols = [("name", "Currency", 200, "w"), ("owned", "Owned", 80, "e"), ("sell", "Sell \u2192 Div (bid)", 110, "e"),
                 ("buy", "Buy with Div (ask)", 110, "e"), ("ex_each", "Value each (ex)", 100, "e"),
                 ("total", "Holding value (ex)", 120, "e"), ("vol", "Volume (div)", 100, "e"),
                 ("hist", "Official range (24h, div)", 160, "w"), ("src", "Price source", 150, "w")]
        self.ov_titles = {c[0]: c[1] for c in ocols}
        self.ov_tree = self._make_tree(ov, ocols, stretch=("name",))
        want = self.settings.get("results_tab")
        if want in [t for t, _ in LOOP_TABS] + [OVERVIEW_TAB]:
            self.results_tabs.set(want)
        else:
            self.results_tabs.set("3-Way Arbitrage")
        self._update_heading_arrows()

    def _make_tree(self, parent, cols, stretch=()) -> ttk.Treeview:
        tf = ctk.CTkFrame(parent, fg_color=PANEL2, corner_radius=4)
        tf.pack(fill="both", expand=True)
        tf.grid_rowconfigure(0, weight=1)
        tf.grid_columnconfigure(0, weight=1)
        tree = ttk.Treeview(tf, columns=[c[0] for c in cols], show="headings",
                            style="Arb.Treeview", selectmode="browse")
        for cid, title, width, anchor in cols:
            tree.heading(cid, text=title, command=lambda c=cid, t=tree: self._on_sort(c, t))
            tree.column(cid, width=width, minwidth=44, anchor=anchor, stretch=cid in stretch)
        ysb = ctk.CTkScrollbar(tf, command=tree.yview, button_color=BORDER, button_hover_color=GOLD)
        xsb = ctk.CTkScrollbar(tf, command=tree.xview, orientation="horizontal",
                               button_color=BORDER, button_hover_color=GOLD)
        tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        return tree

    def _on_results_tab(self) -> None:
        if self.results_tabs.get() == OVERVIEW_TAB:
            self._populate_overview()
        self._schedule_save()

    def _build_filters(self, main) -> None:
        fb = self._card(main)
        fb.pack(fill="x")
        s = self.settings
        self.filter_fields = {}

        def field(parent, key, label, kind="float", width=62):
            self._label(parent, label, muted=True, font=self.f_small).pack(side="left", padx=(10, 4))
            val = s.get(key, DEFAULT_SETTINGS[key])
            var = tk.StringVar(value=fmt_qty(val).replace(",", "") if kind == "float" else str(int(val)))
            e = self._entry(parent, var, width=width, height=28)
            e.pack(side="left")
            e.bind("<Return>", lambda _e: self._apply_filters())
            e.bind("<FocusOut>", lambda _e: self._apply_filters())
            self.filter_fields[key] = (var, e, kind)
            return e

        r1 = ctk.CTkFrame(fb, fg_color="transparent")
        r1.pack(fill="x", padx=4, pady=(8, 4))
        field(r1, "min_roi_pct", "Min ROI %", width=52)
        field(r1, "min_net_profit_ex", "Min net profit (ex)", width=56)
        field(r1, "min_volume", "Min liquidity (div/pair)", width=56)
        field(r1, "max_age_min", "Max data age (min)", kind="int", width=52)
        field(r1, "spread_pct", "Spread % (community)", width=48)
        field(r1, "friction_pct", "Friction %/trade", width=48)
        field(r1, "top_n", "Top N", kind="int", width=44)
        field(r1, "liquidity_share_pct", "Max liquidity use %", width=48)
        self._button(r1, "Recalculate", self._apply_filters, primary=True, width=110, height=28).pack(
            side="right", padx=10)

        seg_opts = dict(fg_color=PANEL2, selected_color=GOLD, selected_hover_color=AMBER,
                        unselected_color=PANEL2, unselected_hover_color="#2b2419",
                        text_color=TEXT, font=self.f_small)
        r2 = ctk.CTkFrame(fb, fg_color="transparent")
        r2.pack(fill="x", padx=4, pady=(0, 4))
        self._label(r2, "Prices", muted=True, font=self.f_small).pack(side="left", padx=(10, 4))
        self.source_seg = ctk.CTkSegmentedButton(r2, values=list(SOURCE_MODES),
                                                 command=lambda _v: self._apply_filters(), **seg_opts)
        inv_modes = {v: k for k, v in SOURCE_MODES.items()}
        self.source_seg.set(inv_modes.get(s.get("source_mode"), "Best available"))
        self.source_seg.pack(side="left")
        self._label(r2, "Show", muted=True, font=self.f_small).pack(side="left", padx=(14, 4))
        self.status_seg = ctk.CTkSegmentedButton(r2, values=STATUS_VIEWS,
                                                 command=lambda _v: (self._populate_tree(), self._schedule_save()),
                                                 **seg_opts)
        self.status_seg.set(s.get("status_view") if s.get("status_view") in STATUS_VIEWS else "All")
        self.status_seg.pack(side="left")
        self._label(r2, "Currency", muted=True, font=self.f_small).pack(side="left", padx=(14, 4))
        self.currency_combo = ctk.CTkComboBox(
            r2, values=["All currencies"], width=190, height=28, fg_color=ENTRY_BG, border_color=BORDER,
            button_color=BORDER, button_hover_color=GOLD, text_color=TEXT, font=self.f_small,
            dropdown_fg_color=PANEL2, dropdown_text_color=TEXT, dropdown_hover_color="#2b2419",
            command=lambda _v: self._apply_filters())
        self.currency_combo.set("All currencies")
        self.currency_combo.pack(side="left")
        self.auto_switch = ctk.CTkSwitch(r2, text="Auto-refresh hourly", command=self._schedule_save,
                                         progress_color=GOLD, button_color=TEXT, text_color=TEXT,
                                         font=self.f_small)
        if s.get("auto_refresh"):
            self.auto_switch.select()
        self.auto_switch.pack(side="right", padx=(8, 10))

        r3 = ctk.CTkFrame(fb, fg_color="transparent")
        r3.pack(fill="x", padx=4, pady=(0, 8))
        self._label(r3, "Cap by", muted=True, font=self.f_small).pack(side="left", padx=(10, 4))
        self.cap_seg = ctk.CTkSegmentedButton(r3, values=["Start-currency stock", "Total capital"],
                                              command=lambda _v: self._apply_filters(), **seg_opts)
        self.cap_seg.set("Total capital" if s.get("cap_mode") == "capital" else "Start-currency stock")
        self.cap_seg.pack(side="left")

        self.gold_switch = ctk.CTkSwitch(r3, text="Gold fee", command=self._apply_filters,
                                         progress_color=GOLD, button_color=TEXT, text_color=TEXT,
                                         font=self.f_small)
        if s.get("gold_enabled"):
            self.gold_switch.select()
        self.gold_switch.pack(side="left", padx=(16, 0))
        field(r3, "gold_per_trade", "Gold / trade", width=56)
        field(r3, "gold_per_div", "Gold / Div traded", width=56)
        field(r3, "gold_per_exalt", "Gold per 1 Exalt", width=60)
        self.hide_gold_var = tk.BooleanVar(value=bool(s.get("hide_gold_ge_profit")))
        ctk.CTkCheckBox(r3, text="Hide if gold \u2265 profit", variable=self.hide_gold_var,
                        command=lambda: (self._populate_tree(), self._schedule_save()),
                        fg_color=GOLD, hover_color=AMBER, border_color=BORDER, text_color=TEXT,
                        font=self.f_small, checkbox_width=18, checkbox_height=18).pack(side="left",
                                                                                     padx=(12, 6))

    def _currency_filter_id(self):
        try:
            label = self.currency_combo.get().strip()
        except Exception:
            return None
        if not label or label == "All currencies" or self.snapshot is None:
            return None
        for cid, cur in self.snapshot.currencies.items():
            if cur.name == label or cid == label:
                return cid
        return None

    def _refresh_currency_choices(self) -> None:
        if self.snapshot is None:
            return
        names = sorted((c.name for c in self.snapshot.currencies.values()), key=str.casefold)
        self.currency_combo.configure(values=["All currencies"] + names)
        want = self.settings.get("currency_filter") or ""
        cur = self.snapshot.currencies.get(want)
        current = self.currency_combo.get()
        if current not in names:
            self.currency_combo.set(cur.name if cur else "All currencies")

    def _read_engine_settings(self) -> EngineSettings:
        vals = {}
        for key, (var, entry, kind) in self.filter_fields.items():
            v = parse_number(var.get())
            if v is None:
                entry.configure(border_color=RED)
                v = self.settings.get(key, DEFAULT_SETTINGS[key])
            else:
                entry.configure(border_color=BORDER)
            vals[key] = int(v) if kind == "int" else float(v)
        return EngineSettings(
            min_roi_pct=vals["min_roi_pct"],
            min_volume=min(1.0, vals["min_volume"]),  # hard floor: drop dead pairs only
            spread_pct=vals["spread_pct"],
            top_n=max(3, vals["top_n"]),
            include_2way=True,   # loop-type segmented control is a view filter only
            include_3way=True,
            include_nway=True,
            gold_enabled=bool(self.gold_switch.get()),
            gold_per_trade=vals["gold_per_trade"],
            gold_per_div=vals["gold_per_div"],
            gold_per_exalt=max(vals["gold_per_exalt"], 0.0),
            liquidity_share_pct=vals["liquidity_share_pct"],
            cap_mode="capital" if self.cap_seg.get() == "Total capital" else "stock",
            source_mode=SOURCE_MODES.get(self.source_seg.get(), "best"),
            max_age_min=max(0.0, vals["max_age_min"]),
            friction_pct=vals["friction_pct"],
            min_net_profit_ex=vals["min_net_profit_ex"],
            min_liquidity=vals["min_volume"],
            currency_filter=tuple(x for x in [self._currency_filter_id()] if x),
        )

    def _apply_filters(self) -> None:
        self._schedule_recompute(10)
        self._schedule_save()

    # -- Drawer: custom loop calculator ------------------------------------
    def _build_drawer(self, main) -> None:
        self._drawer_open = bool(self.settings.get("drawer_open", True))
        dr = self._card(main)
        dr.pack(side="bottom", fill="x", pady=(8, 0))
        self.drawer_btn = ctk.CTkButton(dr, text="", anchor="w", fg_color="transparent",
                                        hover_color=PANEL2, text_color=GOLD, font=self.f_card,
                                        command=self._toggle_drawer, height=30)
        self.drawer_btn.pack(fill="x", padx=6, pady=(4, 2))
        self.drawer_body = ctk.CTkFrame(dr, fg_color="transparent")

        top = ctk.CTkFrame(self.drawer_body, fg_color="transparent")
        top.pack(fill="x", padx=10, pady=(0, 4))
        self.calc_route = ctk.CTkLabel(top, text="Select a loop in the table above.", text_color=TEXT,
                                       font=self.f_bold, anchor="w")
        self.calc_route.pack(side="left", fill="x", expand=True)

        row = ctk.CTkFrame(self.drawer_body, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=(0, 4))
        self._label(row, "Commit", muted=True).pack(side="left", padx=(0, 6))
        self.calc_var = tk.StringVar()
        self.calc_entry = self._entry(row, self.calc_var, width=110, height=28)
        self.calc_entry.pack(side="left")
        self.calc_unit = self._label(row, "-", font=self.f_bold)
        self.calc_unit.pack(side="left", padx=(6, 14))
        self.calc_var.trace_add("write", lambda *_: self._update_calc())
        self._button(row, "Use my stock", lambda: self._calc_preset("stock"), width=110, height=28).pack(
            side="left", padx=3)
        self._button(row, "Clean size", lambda: self._calc_preset("clean"), width=100, height=28).pack(
            side="left", padx=3)
        self._button(row, "Capped size", lambda: self._calc_preset("capped"), width=100, height=28).pack(
            side="left", padx=3)

        self.calc_text = ctk.CTkTextbox(self.drawer_body, height=170, fg_color=ENTRY_BG, text_color=TEXT,
                                        border_color=BORDER, border_width=1, font=self.f_mono, wrap="word")
        self.calc_text.pack(fill="x", padx=10, pady=(0, 10))
        self.calc_text.configure(state="disabled")
        self._set_calc_text("Pick a profitable loop in the table to size it with your own commit amount.")
        self._render_drawer()

    def _render_drawer(self) -> None:
        arrow = "\u25be" if self._drawer_open else "\u25b8"
        self.drawer_btn.configure(text=f"{arrow}  Custom Loop Calculator")
        if self._drawer_open:
            self.drawer_body.pack(fill="x")
        else:
            self.drawer_body.pack_forget()

    def _toggle_drawer(self) -> None:
        self._drawer_open = not self._drawer_open
        self._render_drawer()
        self._schedule_save()

    # ------------------------------------------------------------------ #
    # Treeview styling
    # ------------------------------------------------------------------ #
    def _style_tree(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        try:
            scale = float(ctk.ScalingTracker.get_widget_scaling(self))
        except Exception:
            scale = 1.0
        rowh = int(26 * scale)
        style.configure("Arb.Treeview", background=PANEL2, fieldbackground=PANEL2, foreground=TEXT,
                        rowheight=rowh, borderwidth=0, font=(BODY_FAMILY, 10))
        style.map("Arb.Treeview", background=[("selected", "#4a3b1c")], foreground=[("selected", "#fff4d6")])
        style.configure("Arb.Treeview.Heading", background=PANEL, foreground=GOLD, relief="flat",
                        borderwidth=1, bordercolor=BORDER, font=(BODY_FAMILY, 10, "bold"),
                        padding=(6, int(4 * scale)))
        style.map("Arb.Treeview.Heading", background=[("active", "#2b2419")])
        style.layout("Arb.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        for tree in list(self.trees.values()) + [self.ov_tree]:
            tree.tag_configure("odd", background="#1b1611")
            tree.tag_configure("even", background=PANEL2)
            tree.tag_configure("hot", foreground=GREEN)
            tree.tag_configure("need", foreground=AMBER)
            tree.tag_configure("thin", foreground=MUTED)
            tree.tag_configure("owned", foreground=GOLD)

    # ------------------------------------------------------------------ #
    # Snapshot / refresh
    # ------------------------------------------------------------------ #
    def _load_snapshot(self, snap) -> None:
        self.snapshot = snap
        # league combo
        vals = self._league_values(snap.league)
        self.league_combo.configure(values=vals)
        if self.league_combo.get().strip() != snap.league:
            self.league_combo.set(snap.league)
        # banner
        src = getattr(snap, "source", "mock")
        if src == "live":
            tag, color = "LIVE", GREEN
        elif src == "cache":
            tag, color = "CACHED", AMBER
        else:
            tag, color = "DEMO / MOCK", RED
        self.banner_tag.configure(text=tag, fg_color=color)
        self.banner.configure(border_color=color)
        notes = list(getattr(snap, "notes", []) or [])
        self.banner_note.configure(text=notes[0] if notes else "")
        ts = time.strftime("%H:%M:%S", time.localtime(snap.fetched_at)) if snap.fetched_at else "-"
        self.updated_lbl.configure(text=f"Last updated {ts} {DOT} {src}")
        # rows: names may change between snapshots -> rebuild cache lazily
        for row in self.inv_rows.values():
            row["frame"].destroy()
        self.inv_rows.clear()
        self.inv_invalid.clear()
        self._layout_inventory()
        self._refresh_currency_choices()
        self._schedule_recompute(10)

    def _persist_market(self, snap) -> None:
        """Save the snapshot + official history to the local database (worker thread)."""
        league = snap.league

        def worker():
            try:
                self.sync.save_market(snap)
                self.q.put(("market_synced",))
                if snap.source == "live":
                    n = self.sync.top_up_history(league, 12)
                    if n:
                        self.q.put(("market_synced",))
            except Exception as exc:
                self.q.put(("progress", f"Could not save market history: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_refresh_tick(self) -> None:
        """Hourly auto-refresh: only when a new official hour has been published."""
        try:
            if (bool(self.auto_switch.get()) and not self._fetching
                    and self.fetcher.cooldown_remaining() <= 0 and self.snapshot is not None):
                last = getattr(getattr(self.fetcher, "last_official", None), "hour", None)
                stale = time.time() - (self.snapshot.fetched_at or 0) > 55 * 60
                if stale and self.sync.new_official_hour_available(last):
                    self._on_refresh()
                self._try_api_stash_sync()
        finally:
            self.after(AUTO_REFRESH_CHECK_MS, self._auto_refresh_tick)

    # ------------------------------------------------------------------ #
    # Account + stash sync
    # ------------------------------------------------------------------ #
    def _refresh_account_badge(self) -> None:
        try:
            st = self.account.status()
        except Exception as exc:
            st = {"state": "disconnected", "text": f"Account error: {exc}"}
        if self._account_busy:
            self.account_btn.configure(text="\u23f3  Waiting for sign-in ...", state="disabled")
            self.account_lbl.configure(text="Finish signing in on pathofexile.com", text_color=AMBER)
            return
        self.account_btn.configure(state="normal")
        if st["state"] == "connected":
            self.account_btn.configure(text=f"\u2714  {st.get('account', 'Connected')}", border_color=GREEN,
                                       text_color=GREEN)
            self.account_lbl.configure(text="PoE 2 account connected", text_color=GREEN)
        elif st["state"] == "expired":
            self.account_btn.configure(text="\u26a0  Reconnect Path of Exile 2 Account", border_color=AMBER,
                                       text_color=AMBER)
            self.account_lbl.configure(text=st["text"], text_color=AMBER)
        else:
            self.account_btn.configure(text="\U0001F517  Connect Path of Exile 2 Account", border_color=GOLD,
                                       text_color=GOLD)
            self.account_lbl.configure(text="Not connected", text_color=MUTED)

    def _refresh_sync_label(self, extra: str = "") -> None:
        try:
            st = self.sync.last_stash_sync()
            mk = self.sync.last_market_sync()
        except Exception:
            return
        parts = []
        if st:
            src = {"api": "account", "screenshot": "screenshot", "manual": "manual", "trade-site": "trade site"}.get(st["source"], st["source"])
            parts.append("Stash synced " + time.strftime("%H:%M", time.localtime(st["finished_at"])) + f" ({src})")
        else:
            parts.append("Stash not synced yet")
        if mk:
            parts.append("market saved " + time.strftime("%H:%M", time.localtime(mk["finished_at"])))
        text = f" {DOT} ".join(parts) + (f" {DOT} {extra}" if extra else "")
        if hasattr(self, "overview_sync"):
            self.overview_sync.configure(text=text)
        if hasattr(self, "sync_lbl"):
            self.sync_lbl.configure(text=text)

    def _schedule_stash_sync(self, source: str = "manual", delay: int = 2500) -> None:
        self._pending_stash_source = source if source == "screenshot" else getattr(
            self, "_pending_stash_source", source)
        if self._stash_sync_job:
            self.after_cancel(self._stash_sync_job)
        self._stash_sync_job = self.after(delay, self._save_stash_now)

    def _save_stash_now(self) -> None:
        self._stash_sync_job = None
        if self.snapshot is None:
            return
        source = getattr(self, "_pending_stash_source", "manual")
        self._pending_stash_source = "manual"
        holdings = {k: int(v) for k, v in self.inventory.items() if v > 0}
        names = {cid: self.snapshot.name(cid) for cid in holdings}
        league = self.snapshot.league
        try:
            diff = self.sync.save_holdings(league, holdings, source, names=names)
            if diff["added"] or diff["removed"] or diff["changed"]:
                self._refresh_sync_label(diff["message"])
            else:
                self._refresh_sync_label()
        except Exception as exc:
            self._refresh_sync_label(f"stash not saved: {exc}")

    def _names_to_ids(self) -> dict:
        if self.snapshot is None:
            return {}
        return {c.name.casefold(): cid for cid, c in self.snapshot.currencies.items()}

    def _try_api_stash_sync(self, force: bool = False) -> None:
        """Official Currency Stash Tab import - only when GGG's API supports it for PoE 2."""
        try:
            if self.snapshot is None or self.account.status()["state"] != "connected":
                return
            if not self.account.stash_supported():
                return
        except Exception:
            return
        league = self.snapshot.league
        names = self._names_to_ids()

        def worker():
            try:
                diff = self.sync.sync_stash_api(league, names, force=force)
                self.q.put(("stash_api_done", diff))
            except NotSupported as exc:
                self.q.put(("stash_api_info", str(exc)))
            except TokenExpired as exc:
                self.q.put(("account_error", str(exc)))
            except Exception as exc:
                self.q.put(("stash_api_info", f"Stash import failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _open_account(self) -> None:
        if self._account_dlg is not None:
            try:
                if self._account_dlg.winfo_exists():
                    self._account_dlg.lift()
                    self._account_dlg.focus_force()
                    return
            except Exception:
                pass
        self._account_dlg = AccountDialog(self)

    def _account_dialog_refresh(self, text: str = "", color=None) -> None:
        dlg = self._account_dlg
        try:
            if dlg is not None and dlg.winfo_exists():
                dlg.refresh(text, color)
        except Exception:
            pass

    def _start_connect(self) -> None:
        if self._account_busy:
            return
        cfg = self.account.config
        cfg.client_id = str(self.settings.get("oauth_client_id") or "").strip()
        cfg.redirect_uri = str(self.settings.get("oauth_redirect_uri") or DEFAULT_SETTINGS["oauth_redirect_uri"])
        cfg.enable_poe2_stash_api = bool(self.settings.get("enable_poe2_stash_api"))
        if not self.account.configured:
            self._account_dialog_refresh(
                "Enter the client id GGG issued for this app first (see the note above).", AMBER)
            return
        self._account_busy = True
        self._refresh_account_badge()

        def worker():
            try:
                st = self.account.connect()
                self.q.put(("account_done", st["text"]))
            except NotConfigured as exc:
                self.q.put(("account_error", str(exc)))
            except AuthError as exc:
                self.q.put(("account_error", str(exc)))
            except Exception as exc:
                self.q.put(("account_error", f"Sign-in failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _disconnect_account(self) -> None:
        try:
            self.account.disconnect()
        finally:
            self._refresh_account_badge()
            self._account_dialog_refresh("Disconnected. Your tokens were deleted from this PC.", MUTED)

    def _on_refresh(self) -> None:
        if self._fetching or self.fetcher.cooldown_remaining() > 0:
            return
        league = self.league_combo.get().strip()
        if not league:
            self.status_lbl.configure(text="Enter a league name first.", text_color=RED)
            return
        self._fetching = True
        self.refresh_btn.configure(state="disabled")
        self.status_lbl.configure(text="Contacting poe.ninja ...", text_color=MUTED)

        def worker():
            try:
                snap = self.fetcher.refresh(league, progress=lambda m: self.q.put(("progress", m)))
                self.q.put(("refresh_done", snap))
            except CooldownActive as exc:
                self.q.put(("refresh_error", str(exc)))
            except Exception as exc:  # should not happen - fetcher falls back itself
                self.q.put(("refresh_error", f"Refresh failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()
        self._schedule_save()

    def _tick_cooldown(self) -> None:
        try:
            rem = self.fetcher.cooldown_remaining()
            total = max(1.0, float(self.fetcher.cooldown_s))
            if self._fetching:
                self.cooldown_bar.set(1.0)
                self.cooldown_lbl.configure(text="Fetching ...")
                self.refresh_btn.configure(state="disabled")
            elif rem > 0:
                self.cooldown_bar.set(rem / total)
                self.cooldown_lbl.configure(text=f"Cooldown {int(rem + 0.999)}s")
                self.refresh_btn.configure(state="disabled")
            else:
                self.cooldown_bar.set(0)
                self.cooldown_lbl.configure(text="Ready")
                self.refresh_btn.configure(state="normal")
        finally:
            self.after(250, self._tick_cooldown)

    # ------------------------------------------------------------------ #
    # Queue pump (only place where worker results reach widgets)
    # ------------------------------------------------------------------ #
    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    self.status_lbl.configure(text=msg[1], text_color=MUTED)
                elif kind == "refresh_done":
                    self._fetching = False
                    snap = msg[1]
                    self.status_lbl.configure(
                        text=f"Loaded {len(snap.currencies)} currencies / {len(snap.pairs)} pair quotes.",
                        text_color=GREEN if snap.source == "live" else AMBER)
                    self._load_snapshot(snap)
                    self._schedule_save()
                    self._persist_market(snap)
                elif kind == "market_synced":
                    self._refresh_sync_label()
                    self._maybe_overview()
                elif kind == "account_done":
                    self._account_busy = False
                    self._refresh_account_badge()
                    self.status_lbl.configure(text=msg[1], text_color=GREEN)
                    self._account_dialog_refresh(msg[1], GREEN)
                    self._try_api_stash_sync(force=True)
                elif kind == "account_error":
                    self._account_busy = False
                    self._refresh_account_badge()
                    self._account_dialog_refresh(msg[1], RED)
                    self.status_lbl.configure(text=msg[1], text_color=RED)
                elif kind == "stash_api_done":
                    diff = msg[1]
                    for cid in list(self.inventory):
                        if cid not in diff["holdings"]:
                            self._set_inventory_value(cid, 0)
                    for cid, qty in diff["holdings"].items():
                        self._set_inventory_value(cid, qty)
                    self._layout_inventory()
                    self.scan_status.configure(
                        text=f"Imported Currency Stash Tab '{diff['tab'].get('name')}' from your account: "
                             f"{diff['message']}.", text_color=GREEN)
                    self._refresh_sync_label()
                    self._schedule_recompute(50)
                    self._schedule_save()
                elif kind == "stash_api_info":
                    self._refresh_sync_label(msg[1])
                elif kind == "refresh_error":
                    self._fetching = False
                    self.status_lbl.configure(text=msg[1], text_color=RED)
                elif kind == "loops":
                    _k, gen, engine, loops, err = msg
                    if gen == self._calc_gen:
                        self.engine = engine
                        self.loops = loops or []
                        if err:
                            self.results_hint.configure(text=f"Engine error: {err}", text_color=RED)
                        self._populate_tree()
                elif kind == "scan_progress":
                    self.scan_status.configure(text=msg[1], text_color=MUTED)
                elif kind == "scan_done":
                    self._scanning = False
                    self._apply_scan(msg[1], msg[2])
                elif kind == "scan_error":
                    self._scanning = False
                    self.scan_status.configure(text=msg[1], text_color=RED)
        except queue.Empty:
            pass
        except Exception as exc:  # never let the pump die
            self.status_lbl.configure(text=f"UI error: {exc}", text_color=RED)
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------------ #
    # Recompute (capital + loops)
    # ------------------------------------------------------------------ #
    def _schedule_recompute(self, delay: int = 350) -> None:
        if self._recompute_job:
            self.after_cancel(self._recompute_job)
        self._recompute_job = self.after(delay, self._recompute_now)

    def _recompute_now(self) -> None:
        self._recompute_job = None
        snap = self.snapshot
        if snap is None:
            return
        inv = {k: int(v) for k, v in self.inventory.items() if v > 0}
        self._update_capital(inv)
        settings = self._read_engine_settings()
        self._calc_gen += 1
        gen = self._calc_gen
        self.results_hint.configure(text="Searching loops ...", text_color=MUTED)

        def worker():
            try:
                engine = ArbitrageEngine(snap, settings)
                loops = engine.find_loops(inv)
                self.q.put(("loops", gen, engine, loops, None))
                if snap.source in ("live", "cache"):
                    try:
                        self.db.save_opportunities(snap.league, loops, snap)
                    except Exception:
                        pass
            except Exception as exc:
                self.q.put(("loops", gen, None, [], str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _update_capital(self, inv: dict) -> None:
        try:
            totals, unknown = consolidate(inv, self.snapshot)
        except Exception as exc:
            totals, unknown = {}, []
            self.cap_note.configure(text=f"Could not value inventory: {exc}")
        names = {"exalted": "Exalted Orbs", "chaos": "Chaos Orbs", "divine": "Divine Orbs"}
        for cid, lbl in self.cap_lbls.items():
            v = (totals or {}).get(cid)
            if v is None:
                lbl.configure(text=f"{APPROX} - {names[cid]}", text_color=MUTED)
            else:
                txt = f"{v:,.0f}" if v >= 1000 else f"{v:,.2f}"
                lbl.configure(text=f"{APPROX} {txt} {names[cid]}", text_color=TEXT)
        unknown = list(unknown or [])
        if unknown:
            nm = ", ".join(self.snapshot.name(u) for u in unknown[:4])
            more = f" +{len(unknown) - 4} more" if len(unknown) > 4 else ""
            self.cap_note.configure(text=f"{len(unknown)} unpriced item type(s) excluded: {nm}{more}",
                                    text_color=AMBER)
        elif not inv:
            self.cap_note.configure(text="Enter or scan your stash to see your capital.", text_color=MUTED)
        else:
            self.cap_note.configure(text="Index-price estimate; selling everything would move prices.",
                                    text_color=MUTED)

    # ------------------------------------------------------------------ #
    # Results table
    # ------------------------------------------------------------------ #
    def _route_ids(self, loop) -> list:
        edges = getattr(loop, "edges", None) or []
        if edges:
            return [e.src for e in edges] + [edges[-1].dst]
        path = getattr(loop, "path", None)
        if isinstance(path, (list, tuple)):
            ids = list(path)
            if ids and ids[0] != ids[-1]:
                ids.append(ids[0])
            return ids
        return []

    def _route_text(self, loop) -> str:
        ids = self._route_ids(loop)
        if ids:
            return f" {ARROW} ".join(short_name(self.snapshot.name(c)) for c in ids)
        return str(getattr(loop, "path", ""))

    def _plan_text(self, plan) -> str:
        if plan is None or not plan.steps:
            return "-"
        sn = lambda c: short_name(self.snapshot.name(c))  # noqa: E731
        start = plan.steps[0].give_id
        parts = [f"{fmt_qty(plan.steps[0].give_qty)} {sn(start)}"]
        for st in plan.steps:
            parts.append(f"{fmt_qty(st.get_qty)} {sn(st.get_id)}")
        return f" {ARROW} ".join(parts) + f" (+{fmt_qty(plan.profit_qty)} {sn(start)})"

    def _profit_text(self, plan) -> str:
        if plan is None or not plan.steps:
            return "-"
        unit = short_name(self.snapshot.name(plan.steps[0].give_id))
        return f"+{fmt_qty(plan.profit_qty)} {unit} ({APPROX}{plan.profit_ex:.2f} ex)"

    def _plan_start_ex(self, plan) -> float:
        if plan is None or not plan.steps:
            return float("-inf")
        v = self.snapshot.value_in(plan.steps[0].give_id, "exalted")
        return plan.start_qty * v if v is not None else float("-inf")

    def _age_text(self, ts: float) -> str:
        if not ts:
            return "-"
        m = max(0, int((time.time() - ts) / 60))
        return f"{m} min" if m < 120 else f"{m // 60} h"

    def _src_text(self, loop) -> str:
        names = {"official": "Official", "pair": "Community", "index": "Estimated", "mock": "DEMO"}
        return " + ".join(names.get(x, x) for x in loop.sources)

    def _status_text(self, loop) -> str:
        st = getattr(loop, "status", "")
        if st == "needs currency":
            need = getattr(loop, "need_qty", 0)
            return f"Need +{fmt_qty(need)} {short_name(self.snapshot.name(loop.start))}" if need else "Needs currency"
        return {"affordable": "Affordable", "thin liquidity": "Thin liquidity",
                "unprofitable": "Unprofitable"}.get(st, st or "-")

    def _populate_tree(self) -> None:
        if not hasattr(self, "trees"):
            return
        prev_key = getattr(self.sel_loop, "key", None) if self.sel_loop is not None else None
        view = self.status_seg.get()
        hide_gold = bool(self.hide_gold_var.get()) and bool(self.gold_switch.get())
        NEG = float("-inf")
        counts = {}
        sel_found = None
        self._iid_loop.clear()
        for kind, tree in self.trees.items():
            tree.delete(*tree.get_children())
            rows = []
            for loop in self.loops:
                if loop.kind != kind:
                    continue
                st = getattr(loop, "status", "")
                if view == "Affordable" and st != "affordable":
                    continue
                if view == "Needs currency" and st != "needs currency":
                    continue
                if view == "Thin liquidity" and st != "thin liquidity":
                    continue
                plan = loop.capped or loop.clean
                if hide_gold and plan is not None and plan.gold_ex >= plan.profit_ex:
                    continue
                roi = plan.roi_pct if plan is not None else loop.roi_pct
                clean = loop.clean
                min_inv = (f"{fmt_qty(clean.start_qty)} {short_name(self.snapshot.name(clean.steps[0].give_id))}"
                           if clean else "-")
                values = (
                    self._route_text(loop), f"{roi:.2f}",
                    f"{plan.net_ex:+.2f}" if plan else "-",
                    f"{plan.gross_profit_ex:+.2f}" if plan else "-",
                    f"{plan.cost_ex:.2f}" if plan else "-",
                    min_inv,
                    self._plan_text(loop.capped) if loop.capped else (loop.capped_note or "-"),
                    f"{loop.min_volume:,.1f}",
                    fmt_qty(loop.min_depth) if loop.min_depth else "-",
                    f"{loop.confidence_label} ({loop.confidence * 100:.0f})",
                    self._status_text(loop),
                    self._age_text(loop.observed_at or self.snapshot.fetched_at),
                    self._src_text(loop),
                )
                keys = {
                    "route": values[0].lower(), "roi": roi, "net": plan.net_ex if plan else NEG,
                    "gross": plan.gross_profit_ex if plan else NEG, "cost": plan.cost_ex if plan else NEG,
                    "min_inv": self._plan_start_ex(clean), "plan": self._plan_start_ex(loop.capped),
                    "liq": loop.min_volume, "depth": loop.min_depth, "conf": loop.confidence,
                    "status": values[10], "age": -(loop.observed_at or 0), "src": values[12],
                }
                rows.append((loop, values, keys))
            col = self._sort_col if self._sort_col in self.col_titles else "roi"
            try:
                rows.sort(key=lambda r: r[2][col], reverse=self._sort_rev)
            except TypeError:
                pass
            # 3-way and multi-hop: rank by net profit when ROI ties
            for i, (loop, values, keys) in enumerate(rows):
                tags = ["odd" if i % 2 else "even"]
                st = getattr(loop, "status", "")
                if st == "affordable" and loop.roi_pct >= 3:
                    tags.append("hot")
                elif st == "needs currency":
                    tags.append("need")
                elif st == "thin liquidity":
                    tags.append("thin")
                iid = f"{kind}:{i}"
                tree.insert("", "end", iid=iid, values=values, tags=tags)
                self._iid_loop[iid] = loop
                if prev_key is not None and loop.key == prev_key:
                    sel_found = (tree, iid)
            counts[kind] = len(rows)
        for tab_name, kind in LOOP_TABS:
            try:
                self.results_tabs._segmented_button._buttons_dict[tab_name].configure(
                    text=f"{tab_name} ({counts.get(kind, 0)})")
            except Exception:
                pass
        total = len(self.loops)
        shown = sum(counts.values())
        afford = sum(1 for lp in self.loops if getattr(lp, "status", "") == "affordable")
        hint = f"{total} profitable loop(s), {afford} affordable with your stash"
        if shown != total:
            hint += f", {total - shown} hidden by filters"
        rej = dict(getattr(self.engine, "rejected", {}) or {})
        bad = {k: v for k, v in rej.items() if k in ("stale price", "unrealistic ratio", "rounding removes profit",
                                                     "fees remove profit")}
        if bad:
            hint += "   " + DOT + "   rejected: " + ", ".join(f"{v} {k}" for k, v in bad.items())
        self.results_hint.configure(text=hint, text_color=MUTED)
        if sel_found:
            tree, iid = sel_found
            tree.selection_set(iid)
            tree.see(iid)
            self.sel_loop = self._iid_loop[iid]
        elif self.sel_loop is not None:
            self.sel_loop = None
            self._on_loop_changed(reset_qty=True)
            self._maybe_overview()
            return
        self._update_calc()
        self._maybe_overview()

    def _maybe_overview(self) -> None:
        try:
            if self.results_tabs.get() == OVERVIEW_TAB:
                self._populate_overview()
        except Exception:
            pass

    def _official_quote(self, give: str, get: str):
        if self.snapshot is None:
            return None
        best = None
        for p in self.snapshot.pairs:
            if p.source == "official" and p.base == give and p.quote == get:
                best = p
        return best

    def _populate_overview(self) -> None:
        if not hasattr(self, "ov_tree") or self.snapshot is None:
            return
        snap = self.snapshot
        tree = self.ov_tree
        tree.delete(*tree.get_children())
        ex = snap.currencies.get("exalted")
        rows = []
        total_ex = 0.0
        try:
            ranges = self.db.history_ranges(snap.league, "divine", 24)
        except Exception:
            ranges = {}
        for cid, cur in snap.currencies.items():
            owned = int(self.inventory.get(cid, 0) or 0)
            v_ex = snap.value_in(cid, "exalted")
            sell = self._official_quote(cid, "divine")
            buy = self._official_quote("divine", cid)
            sell_txt = fmt_rate(sell.rate) if sell else (fmt_rate(cur.value) + " ~" if cur.value else "-")
            buy_txt = fmt_rate(1.0 / buy.rate) if buy and buy.rate > 0 else "-"
            hold = owned * v_ex if (v_ex is not None and owned) else 0.0
            total_ex += hold
            hist = "-"
            h = ranges.get(cid)
            if h and h[0]:
                hist = f"{fmt_rate(h[0])} \u2013 {fmt_rate(h[1])} ({h[2]} h)"
            src = "Official + poe.ninja" if (sell or buy) else ("DEMO" if snap.is_mock else "poe.ninja index (estimate)")
            rows.append((owned > 0, hold, cur.volume, (
                cur.name, fmt_qty(owned) if owned else "", sell_txt, buy_txt,
                fmt_rate(v_ex) if v_ex else "-", f"{hold:,.2f}" if hold else "",
                f"{cur.volume:,.0f}", hist, src)))
        rows.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)
        for i, (owned, _h, _v, values) in enumerate(rows):
            tags = ["odd" if i % 2 else "even"] + (["owned"] if owned else [])
            tree.insert("", "end", iid=f"ov{i}", values=values, tags=tags)
        div = snap.value_in("exalted", "divine") if ex else None
        txt = f"Estimated stash value: {APPROX} {total_ex:,.1f} Exalted"
        if div:
            txt += f"  ({APPROX} {total_ex * div:,.2f} Divine)"
        txt += f"   {DOT}   {sum(1 for r in rows if r[0])} currencies owned"
        self.overview_total.configure(text=txt)
        self._refresh_sync_label()

    def _on_sort(self, col: str, tree=None) -> None:
        if tree is not None and tree is getattr(self, "ov_tree", None):
            return  # overview keeps its owned-first order
        if self._sort_col == col:
            self._sort_rev = not self._sort_rev
        else:
            self._sort_col = col
            self._sort_rev = col not in ("route", "status", "src", "min_inv")
        self._update_heading_arrows()
        self._populate_tree()

    def _update_heading_arrows(self) -> None:
        for tree in getattr(self, "trees", {}).values():
            for c, title in self.col_titles.items():
                arrow = ""
                if c == self._sort_col:
                    arrow = " \u25bc" if self._sort_rev else " \u25b2"
                tree.heading(c, text=title + arrow)

    def _on_tree_select(self, event=None) -> None:
        tree = event.widget if event is not None else self.tree
        sel = tree.selection()
        if not sel:
            return
        loop = self._iid_loop.get(sel[0])
        if loop is None or loop is self.sel_loop:
            return
        for other in self.trees.values():
            if other is not tree and other.selection():
                other.selection_remove(*other.selection())
        self.sel_loop = loop
        self._on_loop_changed(reset_qty=True)

    # ------------------------------------------------------------------ #
    # Custom loop calculator
    # ------------------------------------------------------------------ #
    def _on_loop_changed(self, reset_qty: bool) -> None:
        loop = self.sel_loop
        if loop is None:
            self.calc_route.configure(text="Select a loop in the table above.")
            self.calc_unit.configure(text="-")
            self._set_calc_text("Pick a profitable loop to size it with your own commit amount.")
            return
        self.calc_route.configure(text=f"{loop.kind}:  {self._route_text(loop)}    ROI {loop.roi_pct:.2f}%")
        self.calc_unit.configure(text=self.snapshot.name(loop.start))
        if reset_qty:
            preset = "capped" if loop.capped else "clean"
            self._calc_preset(preset)
        else:
            self._update_calc()

    def _calc_preset(self, which: str) -> None:
        loop = self.sel_loop
        if loop is None:
            return
        qty = None
        if which == "stock":
            qty = self.inventory.get(loop.start, 0)
        elif which == "clean" and loop.clean:
            qty = loop.clean.start_qty
        elif which == "capped":
            if loop.capped:
                qty = loop.capped.start_qty
            else:
                self._set_calc_text(loop.capped_note or "No capital-capped size available for this loop.")
                return
        if qty is None:
            return
        self.calc_var.set(fmt_qty(qty).replace(",", ""))  # trace -> _update_calc

    def _set_calc_text(self, text: str) -> None:
        self.calc_text.configure(state="normal")
        self.calc_text.delete("1.0", "end")
        self.calc_text.insert("1.0", text)
        self.calc_text.configure(state="disabled")

    def _update_calc(self) -> None:
        loop = self.sel_loop
        if loop is None or self.snapshot is None:
            return
        qty = parse_number(self.calc_var.get())
        if qty is None:
            self.calc_entry.configure(border_color=RED)
            self._set_calc_text("Enter a positive number to commit.")
            return
        self.calc_entry.configure(border_color=BORDER)
        if qty <= 0:
            self._set_calc_text("Enter how many units of the start currency you want to commit.")
            return
        if self.engine is None:
            self._set_calc_text("Engine not ready yet - recalculating ...")
            return
        try:
            plan = self.engine.custom_plan(loop, int(qty) if float(qty).is_integer() else qty)
        except Exception as exc:
            self._set_calc_text(f"Could not size this loop: {exc}")
            return
        name = self.snapshot.name
        start_name = name(loop.start)
        if plan is None or not plan.steps:
            self._set_calc_text(
                f"Committing {fmt_qty(qty)} {start_name} cannot complete every step with whole numbers "
                f"(or exceeds available pair liquidity). Try the Clean size or a larger amount.")
            return
        lines = [f"SIMULATION ONLY - nothing is traded for you.   {loop.kind}  {DOT}  {self._route_text(loop)}",
                 f"Commit {fmt_qty(plan.start_qty)} {start_name}", ""]
        src_names = {"official": "official", "pair": "poe.ninja pair", "index": "index estimate", "mock": "DEMO"}
        for i, (st, e) in enumerate(zip(plan.steps, loop.edges), 1):
            gname, rname = name(st.give_id), name(st.get_id)
            gs, rs = short_name(gname), short_name(rname)
            rate = e.rate
            if rate >= 1:
                rate_txt = f"{fmt_rate(rate)} {rs} per {gs}"
            else:
                rate_txt = f"1 {rs} per {fmt_rate(1 / rate)} {gs}"
            lines.append(f"Step {i}: {gname} {ARROW} {rname}   rate {rate_txt} (net, {src_names.get(e.source, e.source)})")
            lines.append(f"        Give {fmt_qty(st.give_qty)} {gname}  {ARROW}  receive {fmt_qty(st.get_qty)} {rname}")
            extra = [f"pair volume {e.volume:,.1f} div"]
            if e.depth:
                extra.append(f"book depth {fmt_qty(e.depth)} {rs}")
            if e.spread_pct:
                extra.append(f"observed spread {e.spread_pct:.1f}%")
            if e.observed_at:
                extra.append("data " + time.strftime("%H:%M", time.localtime(e.observed_at)))
            lines.append("        " + f" {DOT} ".join(extra))
            lines.append(f"        Alva order: I have {gname} x{fmt_qty(st.give_qty)}, I want {rname} "
                         f"x{fmt_qty(st.get_qty)} - do not accept less.")
        roi = plan.roi_pct if plan.start_ex else ((plan.profit_qty / plan.start_qty * 100.0) if plan.start_qty else 0.0)
        lines += [
            "",
            f"Starting investment: {fmt_qty(plan.start_qty)} {start_name}  ({APPROX}{plan.start_ex:.2f} ex)",
            f"Final amount:        {fmt_qty(plan.end_qty)} {start_name}",
            f"Gross profit:        {APPROX}{plan.gross_profit_ex:+.2f} ex  (before spread/friction)",
            f"Trading costs:       {APPROX}{plan.cost_ex:.2f} ex"
            + (f"  (incl. {fmt_qty(round(plan.gold))} gold)" if self.gold_switch.get() else ""),
            f"Net profit:          {'+' if plan.profit_qty >= 0 else '-'}{fmt_qty(abs(plan.profit_qty))} "
            f"{start_name}  ({APPROX}{plan.net_ex:+.2f} ex)",
            f"Net ROI:             {roi:.2f}%      Confidence: {loop.confidence_label} ({loop.confidence * 100:.0f}/100)",
        ]
        if loop.clean:
            lines.append(f"Minimum investment:  {fmt_qty(loop.clean.start_qty)} {start_name} "
                         "(smallest whole-number size that still profits)")
        have = int(self.inventory.get(loop.start, 0) or 0)
        if have >= plan.start_qty:
            after = loop.remaining_after(self.inventory, plan)
            moved = sorted({s_.give_id for s_ in plan.steps} | {s_.get_id for s_ in plan.steps},
                           key=lambda c: c != loop.start)
            lines.append("Holdings after:      " + ", ".join(
                f"{short_name(name(c))} {fmt_qty(self.inventory.get(c, 0))}{ARROW}{fmt_qty(after.get(c, 0))}"
                for c in moved))
        else:
            lines.append(f"You hold {fmt_qty(have)} {start_name}: acquire {fmt_qty(plan.start_qty - have)} more "
                         "to run this size.")
        if getattr(plan, "limited_by", None) and plan.limited_by != "custom":
            lines.append(f"Limited by:          {plan.limited_by}")
        if getattr(loop, "uses_index", False):
            lines.append("Note: at least one step uses an index-implied (estimated) rate - weaker lead.")
        lines += [
            "",
            "\u26a0 Rates are the latest published market data, not a live order book. Before EACH step, check "
            "the current ratio and depth in Alva's Currency Exchange; if a rate moved against you, stop.",
        ]
        self._set_calc_text("\n".join(lines))

    # ------------------------------------------------------------------ #
    # Stash scanning
    # ------------------------------------------------------------------ #
    def _on_ctrl_v(self, event=None):
        w = self.focus_get()
        if isinstance(w, (tk.Entry, tk.Text)):
            return None  # normal text paste
        # only for the main window (toplevels handle their own focus)
        try:
            if w is not None and w.winfo_toplevel() is not self:
                return None
        except Exception:
            pass
        self._paste_image()
        return "break"

    def _paste_image(self) -> None:
        if self.scanner is None:
            return
        try:
            img = grab_clipboard_image()
        except Exception as exc:
            self.scan_status.configure(text=f"Clipboard error: {exc}", text_color=RED)
            return
        if img is None:
            self.scan_status.configure(
                text="No image on the clipboard. Use Win+Shift+S on your stash tab, then Ctrl+V.",
                text_color=AMBER)
            return
        self._set_image(img, "clipboard")

    def _on_upload(self) -> None:
        if self.scanner is None:
            return
        path = filedialog.askopenfilename(
            parent=self, title="Choose a stash screenshot",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.webp"), ("All files", "*.*")])
        if not path:
            return
        try:
            img = load_image_file(path)
        except Exception as exc:
            self.scan_status.configure(text=f"Could not open image: {exc}", text_color=RED)
            return
        if img is None:
            self.scan_status.configure(text="Could not open image.", text_color=RED)
            return
        self._set_image(img, os.path.basename(path))

    def _on_snip(self) -> None:
        if self.scanner is None:
            return

        def done(img):
            try:
                self.deiconify()
                self.lift()
            except Exception:
                pass
            if img is not None:
                self._set_image(img, "snip")
            else:
                self.scan_status.configure(text="Snip cancelled.", text_color=MUTED)

        try:
            # SnipOverlay withdraws this window itself and grabs the screen after a short delay.
            self._snip = SnipOverlay(self, done)
        except Exception as exc:
            self.deiconify()
            self.scan_status.configure(text=f"Snip failed: {exc}", text_color=RED)

    def _set_image(self, img, label: str) -> None:
        self.last_image = img
        try:
            if Image is not None:
                th = img.copy()
                th.thumbnail((96, 64))
                self._thumb_img = ctk.CTkImage(light_image=th, dark_image=th, size=th.size)
                self.thumb_lbl.configure(image=self._thumb_img, text="")
        except Exception:
            self.thumb_lbl.configure(text=label)
        self._start_scan()

    def _start_scan(self) -> None:
        if self.scanner is None or self.last_image is None or self._scanning or self.snapshot is None:
            return
        self._scanning = True
        self.scan_status.configure(text="Scanning image ...", text_color=MUTED)
        img = self.last_image
        names = {cid: self.snapshot.name(cid) for cid in self.snapshot.currencies}
        scanner = self.scanner
        fetcher = self.fetcher
        snapshot = self.snapshot

        def worker():
            pre_notes = []
            try:
                icon_fn = getattr(scanner, "icon_files", None)
                ensure_fn = getattr(fetcher, "ensure_icons", None)
                if icon_fn is not None and ensure_fn is not None:
                    have = {}
                    try:
                        have = icon_fn(names) or {}
                    except Exception:
                        have = {}
                    if not have:
                        self.q.put(("scan_progress", "Downloading currency icons (first time only)..."))

                        def progress(*args):
                            if args and isinstance(args[0], str):
                                text = args[0]
                            elif len(args) >= 2:
                                text = f"Downloading currency icons (first time only)... {args[0]}/{args[1]}"
                            else:
                                text = "Downloading currency icons (first time only)..."
                            self.q.put(("scan_progress", text))

                        try:
                            n = ensure_fn(snapshot, progress=progress)
                            if not n:
                                pre_notes.append("No currency icons could be downloaded.")
                        except Exception as exc:
                            pre_notes.append(f"Icon download failed: {exc}")
                        self.q.put(("scan_progress", "Scanning image ..."))
                hits, notes = scanner.scan(img, names)
                self.q.put(("scan_done", hits, pre_notes + list(notes or [])))
            except Exception as exc:
                self.q.put(("scan_error", f"Scan failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_scan(self, hits, notes) -> None:
        hits = list(hits or [])
        notes = list(notes or [])
        self.hit_ids = set()
        self.uncertain_ids = set()
        self._learn_cleared = set()
        self._learn_added = set()
        if self._learn_job:
            self.after_cancel(self._learn_job)
            self._learn_job = None
        no_qty = []
        unsure = []
        for h in hits:
            self.hit_ids.add(h.currency_id)
            if getattr(h, "uncertain", False):
                self.uncertain_ids.add(h.currency_id)
                unsure.append(h.name)
        self._last_scan_ids = set(self.hit_ids)
        self._scan_uncertain = set(self.uncertain_ids)
        for h in hits:
            if h.quantity is None:
                no_qty.append(h.name)
                continue
            try:
                self._set_inventory_value(h.currency_id, int(h.quantity))
            except (TypeError, ValueError):
                no_qty.append(h.name)
        self._layout_inventory()
        for cid in list(self.inv_rows):
            self._style_inv_row(cid)
        if hits:
            msg = f"Found {len(hits)} currency stack(s) - highlighted in amber. Review every value!"
            if unsure:
                msg += f"\nPlease confirm: {', '.join(unsure[:4])}{' ...' if len(unsure) > 4 else ''}"
            if no_qty:
                msg += f"\nNo number read for: {', '.join(no_qty[:3])}{' ...' if len(no_qty) > 3 else ''}"
            color = CONFIRM if unsure else AMBER
        else:
            msg = ("No currency stacks found. Make sure the Currency Stash Tab is open and "
                   "fully visible in the screenshot.")
            color = AMBER
        useful = [n for n in notes if str(n).startswith(("Screen profile", "Auto-calibrated"))]
        if not useful:
            useful = [n for n in notes if not str(n).startswith(("Tiers share", "Please confirm", "Found "))
                      and "Tesseract" not in str(n) and "stack count" not in str(n)]
        if useful:
            msg += "\n" + str(useful[0])
        self.scan_status.configure(text=msg, text_color=color)
        self._refresh_calibration_badge()
        self._schedule_recompute(50)
        self._schedule_save()
        if hits:
            self._schedule_stash_sync("screenshot", delay=300)

    # -- trade-site import (browser extension) ------------------------------
    def _import_trade_clipboard(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            text = ""
        if not (text or "").lstrip().startswith("{"):
            path = filedialog.askopenfilename(
                title="Open the stash file saved by the extension (or Cancel and copy it first)",
                filetypes=[("JSON", "*.json"), ("All files", "*.*")])
            if not path:
                self.scan_status.configure(
                    text="Nothing to import: click the PoE2 Stash Sync extension first, then this button.",
                    text_color=AMBER)
                return
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read(5_000_001)
            except OSError as exc:
                self.scan_status.configure(text=f"Could not read file: {exc}", text_color=RED)
                return
        self._apply_trade_import(text)

    def _apply_trade_import(self, text: str) -> None:
        if self.snapshot is None:
            return
        try:
            imp = parse_export(text, self._names_to_ids())
        except ImportFormatError as exc:
            self.scan_status.configure(text=str(exc), text_color=RED)
            return
        league = self.snapshot.league
        if imp.league and imp.league.casefold() != league.casefold():
            self.scan_status.configure(
                text=f"That export is for league '{imp.league}', but the app is on '{league}'. "
                     "Switch league in the top bar first.", text_color=AMBER)
            return
        if not imp.holdings:
            msg = "No known currencies in that export."
            if not imp.tabs:
                msg += " Is your Currency Stash Tab set to Public on the trade site?"
            self.scan_status.configure(text=msg, text_color=AMBER)
            return
        for cid in list(self.inventory):
            if cid not in imp.holdings:
                self._set_inventory_value(cid, 0)
        for cid, qty in imp.holdings.items():
            self._set_inventory_value(cid, qty)
        self.hit_ids = set(imp.holdings)
        self.uncertain_ids = set()
        self._layout_inventory()
        for cid in list(self.inv_rows):
            self._style_inv_row(cid)
        try:
            diff = self.sync.save_holdings(league, imp.holdings, "trade-site", names=imp.names,
                                           tab_id=imp.tab_id, tab_name=imp.tab_name, raw=imp.raw, meta=imp.meta)
            change = diff["message"]
        except Exception as exc:
            change = f"not saved: {exc}"
        when = time.strftime("%H:%M", time.localtime(imp.fetched_at)) if imp.fetched_at else "?"
        msg = (f"Imported {len(imp.holdings)} currencies from {imp.tab_name} ({imp.account}, read {when}). "
               f"{change}.")
        if imp.unknown:
            msg += f"\nNot priced/unknown: {', '.join(imp.unknown[:4])}{' ...' if len(imp.unknown) > 4 else ''}"
        if imp.truncated:
            msg += "\nThe trade site returned only part of your listings."
        self.scan_status.configure(text=msg, text_color=GREEN)
        self._refresh_sync_label()
        self._schedule_recompute(50)
        self._schedule_save()

    def _open_extension_help(self) -> None:
        ext = os.path.join(self.base_dir, "browser-extension")
        self._open_help()
        try:
            self._help.show_tab("Trade-Site Import")
        except Exception:
            pass
        if os.path.isdir(ext):
            try:
                os.startfile(ext)  # type: ignore[attr-defined]  # Windows: show the folder to load
            except Exception:
                pass

    def _open_teacher(self) -> None:
        if self.scanner is None or self.snapshot is None:
            return
        if self.last_image is None:
            self.scan_status.configure(
                text="Paste or upload a stash screenshot first, then use 'Fix a misread icon'.",
                text_color=AMBER)
            return
        if self._teacher is not None:
            try:
                if self._teacher.winfo_exists():
                    self._teacher.set_image(self.last_image)
                    self._teacher.lift()
                    self._teacher.focus_force()
                    return
            except Exception:
                pass
        names = {cid: self.snapshot.name(cid) for cid in self.snapshot.currencies}
        self._teacher = TemplateTeacher(self, self.last_image, names, self.scanner, on_rescan=self._start_scan)

    # ------------------------------------------------------------------ #
    # Help
    # ------------------------------------------------------------------ #
    def _open_help(self) -> None:
        if self._help is not None:
            try:
                if self._help.winfo_exists():
                    self._help.lift()
                    self._help.focus_force()
                    return
            except Exception:
                pass
        self._help = HelpDialog(self)


# --------------------------------------------------------------------------- #
# Template teacher
# --------------------------------------------------------------------------- #
class TemplateTeacher(ctk.CTkToplevel):
    MAX_W, MAX_H = 1100, 650

    def __init__(self, app: App, image, names: dict, scanner, on_rescan=None):
        super().__init__(app)
        self.app = app
        self.scanner = scanner
        self.on_rescan = on_rescan
        self.title("Fix a Misread Icon")
        self.configure(fg_color=BG)
        self.transient(app)
        self.name_to_id = {}
        for cid, nm in sorted(names.items(), key=lambda kv: kv[1].lower()):
            label = nm if nm not in self.name_to_id else f"{nm} ({cid})"
            self.name_to_id[label] = cid
        self._photo = None
        self._sel = None
        self._rect = None
        self._start = None

        ctk.CTkLabel(self, text="Optional override: if the scanner keeps misreading an icon, drag a tight box "
                                "around that ONE icon (without the stack number), pick its correct name, then "
                                "Save Template and Re-scan image.",
                     text_color=TEXT, font=app.f_body, wraplength=1080, justify="left").pack(
            fill="x", padx=12, pady=(10, 6))
        self.canvas = tk.Canvas(self, bg=PANEL2, highlightthickness=1, highlightbackground=BORDER,
                                cursor="crosshair")
        self.canvas.pack(padx=12, pady=4)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=12, pady=(6, 4))
        ctk.CTkLabel(bar, text="Currency", text_color=MUTED, font=app.f_body).pack(side="left", padx=(0, 6))
        self.combo = ctk.CTkComboBox(bar, values=list(self.name_to_id) or ["-"], width=300,
                                     fg_color=ENTRY_BG, border_color=BORDER, button_color=BORDER,
                                     button_hover_color=GOLD, text_color=TEXT,
                                     dropdown_fg_color=PANEL2, dropdown_text_color=TEXT)
        self.combo.set("")
        self.combo.pack(side="left")
        app._button(bar, "Save Template", self._save, primary=True, width=130, height=30).pack(
            side="left", padx=8)
        app._button(bar, "Re-scan image", self._rescan, width=120, height=30).pack(side="left")
        self.preview = ctk.CTkLabel(bar, text="", width=48, height=48, fg_color=PANEL2, corner_radius=4)
        self.preview.pack(side="left", padx=10)
        self._preview_img = None
        self.status = ctk.CTkLabel(self, text="No selection yet.", text_color=MUTED, font=app.f_small,
                                   anchor="w")
        self.status.pack(fill="x", padx=12, pady=(0, 10))

        self.set_image(image)
        self.after(150, self._raise)

    def _raise(self):
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def set_image(self, image) -> None:
        self.image = image
        w, h = image.size
        self.scale = min(self.MAX_W / w, self.MAX_H / h, 1.0)
        dw, dh = max(1, int(w * self.scale)), max(1, int(h * self.scale))
        disp = image.resize((dw, dh), Image.LANCZOS) if self.scale < 1.0 else image
        if disp.mode not in ("RGB", "RGBA"):
            disp = disp.convert("RGB")
        self._photo = ImageTk.PhotoImage(disp, master=self.canvas)
        self.canvas.configure(width=dw, height=dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self._sel = None
        self._rect = None

    def _on_press(self, e):
        self._start = (e.x, e.y)
        if self._rect:
            self.canvas.delete(self._rect)
        self._rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline=AMBER, width=2)

    def _on_drag(self, e):
        if self._start and self._rect:
            self.canvas.coords(self._rect, self._start[0], self._start[1], e.x, e.y)

    def _on_release(self, e):
        if not self._start:
            return
        x0, y0 = self._start
        x1, y1 = e.x, e.y
        self._start = None
        w, h = self.image.size
        ox0 = int(max(0, min(x0, x1)) / self.scale)
        oy0 = int(max(0, min(y0, y1)) / self.scale)
        ox1 = int(min(max(x0, x1) / self.scale, w))
        oy1 = int(min(max(y0, y1) / self.scale, h))
        if ox1 - ox0 < 6 or oy1 - oy0 < 6:
            self._sel = None
            self.status.configure(text="Selection too small - drag a box around the icon.", text_color=AMBER)
            return
        self._sel = (ox0, oy0, ox1, oy1)
        try:
            crop = self.image.crop(self._sel)
            pv = crop.copy()
            pv.thumbnail((48, 48))
            self._preview_img = ctk.CTkImage(light_image=pv, dark_image=pv, size=pv.size)
            self.preview.configure(image=self._preview_img)
        except Exception:
            pass
        self.status.configure(text=f"Selected {ox1 - ox0}x{oy1 - oy0}px at ({ox0}, {oy0}). "
                                   f"Pick the currency and press Save Template.", text_color=TEXT)

    def _save(self):
        if self._sel is None:
            self.status.configure(text="Drag a box around an icon first.", text_color=AMBER)
            return
        label = self.combo.get().strip()
        cid = self.name_to_id.get(label)
        if cid is None:  # allow typing a name case-insensitively
            for k, v in self.name_to_id.items():
                if k.lower() == label.lower():
                    cid = v
                    break
        if cid is None:
            self.status.configure(text="Choose a currency name from the list.", text_color=RED)
            return
        try:
            crop = self.image.crop(self._sel)  # original resolution
            self.scanner.save_template(crop, cid)
        except Exception as exc:
            self.status.configure(text=f"Could not save template: {exc}", text_color=RED)
            return
        self.status.configure(text=f"Saved template for {label}. Press Re-scan image to apply it.",
                              text_color=GREEN)

    def _rescan(self):
        if self.on_rescan:
            self.on_rescan()
            self.status.configure(text="Re-scanning - results appear in the main window.", text_color=MUTED)


# --------------------------------------------------------------------------- #
# Help dialog
# --------------------------------------------------------------------------- #
HELP_TABS = [
    ("Stash Screenshot", """\
FILLING YOUR INVENTORY FROM A SCREENSHOT

All you need to do is paste ONE screenshot of your open Currency Stash Tab.
There is nothing to label or teach - every currency is recognised
automatically.

1. In Path of Exile 2, open your Currency Stash Tab (the one with fixed slots
   for each orb) so every stack and its number is visible.

2. Take a full-screen screenshot (PrtSc, or Win+Shift+S and select the whole
   screen or just the stash), then press Ctrl+V in this app or click
   "Paste Screenshot (Ctrl+V)". You can also click "Upload Screenshot" for a
   saved image, or "Snip screen" to drag a box over the stash directly.

3. The very first scan downloads the official currency icons once (from
   poe.ninja's public image server) and auto-calibrates: it finds the stash
   panel, works out your resolution, UI scale and brightness/HDR, and saves
   a local screen profile. The badge then reads "Auto-Calibrated for Your
   Screen" and every later scan is instant.

4. Review the result:
   - Amber entries were filled by the scan - compare them with the game.
   - Orange "Please confirm" entries were ambiguous matches; check the name
     and the amount (editing the value marks it as confirmed).
   - An invalid entry gets a red border and is ignored.
   OCR can misread digits (1 vs 7, 0 vs 8, a missing digit on large stacks),
   so just type over any wrong number.

5. Correcting a wrong value teaches the scanner. If a slot was read as the
   wrong currency, set that currency to 0 and type the amount into the right
   one - the scanner quietly remembers that slot for next time. (For a
   stubborn icon you can also use "Fix a misread icon...".)

6. Stack numbers are read with Tesseract OCR if it is installed (the scanner
   card shows whether it was found). Without Tesseract the icons are still
   recognised and highlighted, but you must type the amounts yourself.

Privacy / ToS: the app only analyses screenshots or clipboard images you
give it. It never reads game memory, never hooks the game client, never
automates or sends keyboard/mouse input to the game, and never uploads your
screenshots anywhere.
"""),
    ("Trade-Site Import", """\
IMPORT YOUR CURRENCY STASH FROM THE TRADE SITE (recommended)

GGG's official API has no Path of Exile 2 stash access. Like PoeStash, this
app reads your PUBLIC stash tabs from the official trade site, using a small
browser extension that runs in YOUR logged-in browser. The app never sees
your password or session cookie, and nothing is sent anywhere else.

ONE-TIME SETUP (Chrome or Edge)
  1. Open chrome://extensions (or edge://extensions).
  2. Turn on "Developer mode" (top right).
  3. Click "Load unpacked" and pick the "browser-extension" folder inside
     this app's folder ("Extension setup..." opens it for you).
  4. Pin "PoE2 Arbitrage Scanner - Stash Sync" to the toolbar.
  5. In game, right-click your Currency Stash Tab > tick "Public".

EACH TIME YOU WANT TO SYNC
  1. Be logged in at www.pathofexile.com in that browser.
  2. Click the extension, enter your account name (Name#1234) and league,
     and press "Read my public currency stash". It goes slowly on purpose
     (about 1.5 s per 10 stacks) to respect the trade site's limits.
  3. Back in the app press "Import from Trade Site". The amounts replace
     your inventory and are saved as a sync (new / removed / changed
     currencies are shown).

NOTES
  - Unofficial: GGG doesn't document the trade site API and could change or
    block it at any time. If it breaks, use the screenshot scanner.
  - Only public tabs can be read, and the trade site returns at most 100
    listings per search.
"""),
    ("Account & Stash", """\
CONNECT PATH OF EXILE 2 ACCOUNT

Click "Connect Path of Exile 2 Account" (top right).

  - Sign-in happens on pathofexile.com in your own browser, using GGG's
    official OAuth (Authorization Code + PKCE). The app never sees or stores
    your password. Tokens are encrypted with Windows DPAPI on this PC and
    can be deleted with Disconnect (revoke them fully on pathofexile.com >
    My Account > Applications).
  - Permissions asked: account:profile and account:leagues only.

WHAT GGG'S API ALLOWS TODAY (checked December 2026)

  - The stash API (account:stashes) is documented as Path of Exile 1 ONLY.
    A PoE 2 Currency Stash Tab cannot be read from your account yet.
    The account dialog has an opt-in switch for when GGG adds it; the app
    then finds your Currency Stash Tab by its type automatically and keeps
    the original API response.
  - GGG issues a client id to each registered app, and their developer page
    currently says they cannot process new applications. Without one the
    Connect button explains this instead of pretending to connect.

UNTIL THEN: THE SCREENSHOT IS YOUR STASH SYNC

  Paste a screenshot of your Currency Stash Tab (see the first tab). Every
  scan or edit is saved to the local database (data/app.db) as your
  Currency Stash Tab: new, removed and changed currencies are detected, no
  duplicates are created, and the last sync time is shown on the scanner
  card and the Currency Overview tab.
"""),
    ("Arbitrage Dashboard", """\
HOW LOOPS ARE FOUND

Currencies are nodes, exchange rates are directed edges. The engine checks
every 2-edge and 3-edge cycle (and 4-6 edge cycles with Bellman-Ford) and
multiplies the rates: R = r1 x r2 x r3. R > 1 is a THEORETICAL opportunity.
It is only listed when, after spread, friction, whole-number rounding,
liquidity/depth and gold fees, the plan still ends with MORE of the start
currency than it began with.

DATA SOURCES (Prices: Best available / Official only / Community only)
  Official  - GGG's Currency Exchange history (hourly). Each market reports
              the lowest and highest ratio of the hour; the app always uses
              the WORSE one in your direction, so a pair's buy/sell spread is
              built in and a round trip on one pair can never look profitable.
  Community - poe.ninja direct pair rates (recent averages). The "Spread %
              (community)" haircut is applied on every hop.
  Estimated - poe.ninja index-implied rates; weakest, lower confidence.
  One currency pair never mixes sources, which would invent fake profits.

THE TABS
  2-Way / 3-Way / Multi-hop: ranked by net ROI (click any column to sort,
  e.g. Net Profit). Columns: route, net ROI, net profit, gross profit,
  costs, minimum investment, your capped plan, liquidity (thinnest pair's
  volume in Divine), book depth, confidence, status, data age and source.
  Currency Overview: what you own, official bid/ask against Divine, value
  each, holding value, volume, the official 24h price range and the total
  estimated stash value.

STATUS
  Affordable      - you hold enough of the start currency.
  Need +N X       - acquire N more of X to run the minimum size.
  Thin liquidity  - profitable on paper, but a pair trades less than
                    "Min liquidity" or the order book is too shallow.

FILTERS
  Min ROI, Min net profit, Min liquidity, Max data age (older quotes are
  rejected), Friction % per trade, Currency (only loops touching it),
  League (top bar) and Show (status). Loops above 60% ROI are rejected as
  bad data. The hint above the tables counts what was rejected and why.

CLEAN vs CAPPED
  Minimum investment = the smallest whole-number loop that still profits.
  Your plan = that loop scaled by your stock (or total capital), by "Max
  liquidity use %" of each pair's volume and by the official book depth.
"""),
    ("Calculator & Alva", """\
USING THE CUSTOM LOOP CALCULATOR

1. Select a loop in any results tab. The calculator drawer at the bottom
   simulates it: nothing is ever traded for you.

2. Type how much of the start currency you want to commit, or press:
     Use my stock - everything you own of the start currency,
     Clean size   - the minimal whole-number loop,
     Capped size  - the capital/liquidity capped loop.
   The plan is recomputed on every keystroke.

3. Each step shows its rate, data source, pair volume, book depth and data
   time, plus the order to place at Alva's Currency Exchange. The summary
   lists investment, gross profit, costs, net profit, ROI, confidence and
   your holdings after the loop. Place step 1, wait for it to fill, then use the proceeds for step 2,
   and so on. Never accept fewer units than the plan says.

THINGS THAT GO WRONG
  - Order book depth: the averages may not have enough volume at that price
    right now. Look at the order book before each step.
  - Partial fills: a large order may only partly fill. Only continue with what
    actually filled, and re-check that the remaining steps are still profitable
    for that smaller amount (type it into the calculator).
  - Gold fee: Alva charges gold per trade. Check the fee shown in the exchange
    before confirming; set the Gold fields so the app models it.
  - Prices move: other players trade the same pairs. Do the steps quickly, one
    after another.
  - STOP if any rate has moved against you. Ending holding an intermediate
    currency is usually better than finishing a losing loop.
"""),
    ("Data & ToS", """\
WHERE THE DATA COMES FROM

  - Official: GGG's public Currency Exchange API (web.poecdn.com), hourly
    digests. Closed hours never change, so each is downloaded once and
    cached; the newest one appears a few minutes after the hour.
  - Community: poe.ninja's public PoE 2 exchange data (third-party site).
  - Nothing is downloaded at startup. Press "Refresh Market Data", or turn
    on "Auto-refresh hourly" to refresh once per newly published hour.
    Refreshes have a cooldown and obey the servers' rate-limit headers.
  - The red DEMO banner means built-in sample data: NOT real prices.

HOW TO READ THE RESULTS

  - Data is the latest published market history, not a live order book.
    A loop is a LEAD TO VERIFY in-game before each step.
  - Confidence combines source, data age, volume and spread.

TERMS OF SERVICE

  - No automation: the app never sends inputs to the game, never reads game
    memory or files, and never places trades. You place every order yourself.
  - Stash screenshots and your database stay on your PC.
  - This app is not affiliated with or endorsed by Grinding Gear Games.
"""),
]


class AccountDialog(ctk.CTkToplevel):
    """Connect / disconnect the official Path of Exile account (OAuth + PKCE)."""

    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("Path of Exile 2 Account")
        self.geometry("720x620")
        self.minsize(600, 520)
        self.configure(fg_color=BG)
        self.transient(app)
        ctk.CTkLabel(self, text="Connect Path of Exile 2 Account", font=app.f_title, text_color=GOLD).pack(
            anchor="w", padx=16, pady=(12, 2))
        self.state_lbl = ctk.CTkLabel(self, text="", font=app.f_bold, text_color=TEXT, anchor="w")
        self.state_lbl.pack(fill="x", padx=16, pady=(0, 6))

        info = app._card(self, "What the official API allows today")
        info.pack(fill="x", padx=12, pady=(0, 8))
        ctk.CTkLabel(info, text=ACCOUNT_INFO, font=app.f_small, text_color=TEXT, justify="left", anchor="w",
                     wraplength=660).pack(fill="x", padx=12, pady=(0, 10))

        cfg = app._card(self, "Sign-in settings")
        cfg.pack(fill="x", padx=12, pady=(0, 8))
        r1 = ctk.CTkFrame(cfg, fg_color="transparent")
        r1.pack(fill="x", padx=12, pady=(0, 4))
        app._label(r1, "Client id (issued by GGG)", muted=True, font=app.f_small, width=170, anchor="w").pack(
            side="left")
        self.client_var = tk.StringVar(value=str(app.settings.get("oauth_client_id") or ""))
        app._entry(r1, self.client_var, width=300, height=28).pack(side="left", fill="x", expand=True)
        r2 = ctk.CTkFrame(cfg, fg_color="transparent")
        r2.pack(fill="x", padx=12, pady=(0, 4))
        app._label(r2, "Redirect URI (registered)", muted=True, font=app.f_small, width=170, anchor="w").pack(
            side="left")
        self.redirect_var = tk.StringVar(value=str(app.settings.get("oauth_redirect_uri")
                                                   or DEFAULT_SETTINGS["oauth_redirect_uri"]))
        app._entry(r2, self.redirect_var, width=300, height=28).pack(side="left", fill="x", expand=True)
        self.stash_var = tk.BooleanVar(value=bool(app.settings.get("enable_poe2_stash_api")))
        ctk.CTkCheckBox(cfg, text="Also request stash access (account:stashes) - only once GGG supports PoE 2 stashes",
                        variable=self.stash_var, fg_color=GOLD, hover_color=AMBER, border_color=BORDER,
                        text_color=TEXT, font=app.f_small, checkbox_width=18, checkbox_height=18).pack(
            anchor="w", padx=12, pady=(2, 10))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(0, 6))
        self.connect_btn = app._button(btns, "Connect", self._connect, primary=True, width=150, height=34)
        self.connect_btn.pack(side="left")
        self.disconnect_btn = app._button(btns, "Disconnect", self._disconnect, width=120, height=34)
        self.disconnect_btn.pack(side="left", padx=8)
        app._button(btns, "Manage / revoke on pathofexile.com", lambda: webbrowser.open(MANAGE_APPS_URL),
                    width=250, height=34).pack(side="left")
        self.msg_lbl = ctk.CTkLabel(self, text="", font=app.f_small, text_color=MUTED, justify="left",
                                    anchor="w", wraplength=680)
        self.msg_lbl.pack(fill="x", padx=16, pady=(4, 4))
        ctk.CTkLabel(self, text="This app is not affiliated with or endorsed by Grinding Gear Games.",
                     font=app.f_small, text_color=MUTED, anchor="w").pack(fill="x", padx=16, pady=(0, 6))
        app._button(self, "Close", self.destroy, width=100).pack(anchor="e", padx=14, pady=(0, 12))
        self.refresh()
        self.after(150, self._raise)

    def _store(self) -> None:
        s = self.app.settings
        s["oauth_client_id"] = self.client_var.get().strip()
        s["oauth_redirect_uri"] = self.redirect_var.get().strip() or DEFAULT_SETTINGS["oauth_redirect_uri"]
        s["enable_poe2_stash_api"] = bool(self.stash_var.get())
        self.app._schedule_save()

    def _connect(self) -> None:
        self._store()
        self.refresh("Opening pathofexile.com in your browser. Sign in there and approve access; "
                     "the app never sees your password.", MUTED)
        self.app._start_connect()

    def _disconnect(self) -> None:
        self.app._disconnect_account()

    def refresh(self, text: str = "", color=None) -> None:
        st = self.app.account.status()
        busy = self.app._account_busy
        self.state_lbl.configure(text=("Waiting for sign-in ..." if busy else st["text"]),
                                 text_color={"connected": GREEN, "expired": AMBER}.get(st["state"], MUTED))
        self.connect_btn.configure(text="Reconnect" if st["state"] != "disconnected" else "Connect",
                                   state="disabled" if busy else "normal")
        self.disconnect_btn.configure(state="normal" if st["state"] != "disconnected" else "disabled")
        if text:
            self.msg_lbl.configure(text=text, text_color=color or MUTED)

    def _raise(self):
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass


ACCOUNT_INFO = (
    "\u2022 Sign-in uses GGG's official OAuth page in your browser (Authorization Code + PKCE). The app never asks "
    "for or stores your password; tokens are encrypted with Windows DPAPI on this PC.\n"
    "\u2022 Permissions requested: account:profile and account:leagues (your account name and PoE 2 leagues).\n"
    "\u2022 Currency Stash Tab: GGG's stash API is documented as Path of Exile 1 only, so PoE 2 stash tabs "
    "cannot be read from your account yet. Until GGG adds it, paste a screenshot of your Currency Stash Tab "
    "into the Stash Scanner; it is saved and diffed the same way.\n"
    "\u2022 A client id is needed: GGG issues one per registered app, and their developer page currently says "
    "they cannot process new applications. If you have one, enter it below with its registered "
    "http://127.0.0.1:<port>/callback redirect.\n"
    "\u2022 Market prices do not need an account: official exchange history and poe.ninja are public."
)


class HelpDialog(ctk.CTkToplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.title("Help - PoE 2 Exchange Arbitrage")
        self.geometry("820x640")
        self.minsize(640, 480)
        self.configure(fg_color=BG)
        self.transient(app)
        ctk.CTkLabel(self, text="How to use the scanner", font=app.f_title, text_color=GOLD).pack(
            anchor="w", padx=16, pady=(12, 4))
        tabs = ctk.CTkTabview(self, fg_color=PANEL, border_color=BORDER, border_width=1,
                              segmented_button_fg_color=PANEL2, segmented_button_selected_color=GOLD,
                              segmented_button_selected_hover_color=AMBER,
                              segmented_button_unselected_color=PANEL2,
                              segmented_button_unselected_hover_color="#2b2419", text_color=TEXT)
        tabs.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        self.tabs = tabs
        for title, body in HELP_TABS:
            tab = tabs.add(title)
            box = ctk.CTkTextbox(tab, fg_color=ENTRY_BG, text_color=TEXT, border_color=BORDER,
                                 border_width=1, wrap="word",
                                 font=ctk.CTkFont(family="Consolas", size=13))
            box.pack(fill="both", expand=True, padx=4, pady=4)
            box.insert("1.0", body)
            box.configure(state="disabled")
        app._button(self, "Close", self.destroy, width=100).pack(anchor="e", padx=14, pady=(0, 12))
        self.after(150, self._raise)

    def _raise(self):
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def show_tab(self, name: str) -> None:
        self.tabs.set(name)


if __name__ == "__main__":  # convenience: python ui.py
    App(os.path.dirname(os.path.abspath(__file__))).mainloop()
