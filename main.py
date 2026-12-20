"""
main.py - Entry point for the PoE 2 Currency Exchange Arbitrage Scanner.

Run with:  pythonw main.py   (or use run.bat)
"""
from __future__ import annotations

import logging
import os
import sys
import traceback

APP_TITLE = "PoE2 Exchange Arbitrage Scanner"


def get_base_dir() -> str:
    """Folder containing main.py, or the .exe folder when frozen by PyInstaller."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _show_error(title: str, message: str) -> None:
    """Show an error box with plain tkinter; fall back to printing."""
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, message, parent=root)
        root.destroy()
    except Exception:
        print(f"{title}\n{message}", file=sys.stderr)


def _check_dependencies() -> bool:
    missing = []
    for module, package in (("customtkinter", "customtkinter"), ("requests", "requests"), ("PIL", "Pillow")):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if missing:
        _show_error(
            APP_TITLE + " - missing packages",
            "These required Python packages are not installed:\n\n    "
            + ", ".join(missing)
            + "\n\nDouble-click setup.bat in the app folder, or run:\n\n"
            "    pip install -r requirements.txt\n\n"
            "then start the app again with run.bat.",
        )
        return False
    return True


def _setup_logging(base_dir: str) -> str:
    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    log_path = os.path.join(data_dir, "app.log")
    handlers = [logging.FileHandler(log_path, encoding="utf-8")]
    if sys.stderr is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    return log_path


def main() -> int:
    base_dir = get_base_dir()
    try:
        log_path = _setup_logging(base_dir)
    except Exception:
        log_path = "(logging unavailable)"

    if not _check_dependencies():
        return 1

    log = logging.getLogger("main")
    log.info("Starting %s from %s", APP_TITLE, base_dir)

    try:
        import customtkinter as ctk

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        from ui import App

        App(base_dir).mainloop()
    except Exception:
        tb = traceback.format_exc()
        log.critical("Fatal error:\n%s", tb)
        _show_error(
            APP_TITLE + " - fatal error",
            "The app hit an unexpected error and has to close.\n\n"
            f"{tb.strip().splitlines()[-1]}\n\nFull details were written to:\n{log_path}",
        )
        return 1
    log.info("Exited normally")
    return 0


if __name__ == "__main__":
    sys.exit(main())
