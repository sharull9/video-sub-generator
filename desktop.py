"""File picker for the browser dashboard and console worker."""

import sys
import tkinter as tk
from tkinter import filedialog


def pick_file(kind):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    if kind == "model":
        title = "Choose the Whisper large-v3-turbo model"
        types = [("Whisper model", "*.bin")]
    else:
        title = "Choose a video or audio file"
        types = [("Video and audio", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.wav *.mp3 *.flac *.m4a"), ("All files", "*.*")]
    try:
        print(filedialog.askopenfilename(parent=root, title=title, filetypes=types), flush=True)
    finally:
        root.destroy()


if __name__ == "__main__":
    pick_file(sys.argv[1] if len(sys.argv) == 2 else "media")
