"""Shared entry point for the Windows launcher and console worker."""

import sys
from io import TextIOWrapper


def main():
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    if len(sys.argv) >= 2 and sys.argv[1] == "--ocr-worker":
        from scan_text import main as scan
        return scan(sys.argv[2:])
    if len(sys.argv) == 3 and sys.argv[1] == "--pick":
        from desktop import pick_file
        return pick_file(sys.argv[2])
    try:
        from app import main as start
        return start(desktop=True)
    except (OSError, SystemExit) as exc:
        if sys.stderr is not None or "--no-browser" in sys.argv:
            raise
        from tkinter import Tk, messagebox
        window = Tk()
        window.withdraw()
        try:
            messagebox.showerror("Subtitle Workbench", str(exc), parent=window)
        finally:
            window.destroy()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
