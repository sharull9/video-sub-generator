"""Windows launcher window and native file dialogs."""

import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, ttk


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


def show(server):
    root = tk.Tk()
    root.title("Subtitle Workbench")
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=(24, 20))
    panel.grid(sticky="nsew")
    ttk.Label(panel, text="Subtitle Workbench", font=("Segoe UI", 17, "bold")).grid(sticky="w")
    status = ttk.Label(panel, text="Keep this window open while jobs run.")
    status.grid(sticky="w", pady=(8, 18))
    buttons = ttk.Frame(panel)
    buttons.grid(sticky="ew")

    def open_dashboard():
        threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()

    open_button = ttk.Button(buttons, text="Open dashboard", command=open_dashboard)
    open_button.pack(side="left")
    closed = threading.Event()

    def close():
        if close_button.instate(["disabled"]):
            return
        open_button.state(["disabled"])
        close_button.state(["disabled"])
        status.configure(text="Pausing active jobs…")

        def shutdown():
            try:
                server.shutdown()
                server.jobs.stop()
                server.model_download.stop()
            finally:
                closed.set()

        def wait():
            if closed.is_set():
                root.destroy()
            else:
                root.after(100, wait)

        threading.Thread(target=shutdown, daemon=True).start()
        wait()

    close_button = ttk.Button(buttons, text="Quit", command=close)
    close_button.pack(side="right")
    root.protocol("WM_DELETE_WINDOW", close)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root.after(120, open_dashboard)
    root.mainloop()


if __name__ == "__main__":
    pick_file(sys.argv[1] if len(sys.argv) == 2 else "media")
