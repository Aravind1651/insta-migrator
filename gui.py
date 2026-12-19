"""Simple window for Insta Migrator: paste a reel link, click Post."""

import os
import queue
import sys
import threading

# Python 3.13.0 on Windows: tkinter inside a venv can't find Tcl/Tk; point it at the base install.
for _var, _sub in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
    _p = os.path.join(sys.base_prefix, "tcl", _sub)
    if _var not in os.environ and os.path.isdir(_p):
        os.environ[_var] = _p

import tkinter as tk
import traceback
import webbrowser
from tkinter import messagebox, scrolledtext, simpledialog

import migrate

events: queue.Queue = queue.Queue()  # messages from the worker thread to the window


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.last_url = None
        root.title("Insta Migrator")
        root.geometry("620x440")
        root.minsize(480, 360)

        pad = {"padx": 12, "pady": 6}

        tk.Label(root, text="Reel link:", font=("Segoe UI", 11)).pack(anchor="w", **pad)

        row = tk.Frame(root)
        row.pack(fill="x", padx=12)
        self.link = tk.Entry(row, font=("Segoe UI", 11))
        self.link.pack(side="left", fill="x", expand=True, ipady=4)
        self.link.bind("<Return>", lambda e: self.start())
        tk.Button(row, text="Paste", command=self.paste).pack(side="left", padx=(6, 0))
        self.post_btn = tk.Button(row, text="Post reel", font=("Segoe UI", 10, "bold"),
                                  bg="#2563eb", fg="white", activebackground="#1d4ed8",
                                  activeforeground="white", command=self.start)
        self.post_btn.pack(side="left", padx=(6, 0), ipadx=8)

        self.status = tk.Label(root, justify="left", anchor="w", font=("Segoe UI", 10),
                               fg="#374151")
        self.status.pack(fill="x", **pad)

        tk.Label(root, text="Log:", font=("Segoe UI", 10)).pack(anchor="w", padx=12)
        self.log_box = scrolledtext.ScrolledText(root, height=10, font=("Consolas", 10),
                                                 state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True, padx=12, pady=(0, 6))

        bottom = tk.Frame(root)
        bottom.pack(fill="x", padx=12, pady=(0, 10))
        self.open_btn = tk.Button(bottom, text="Open last posted reel", state="disabled",
                                  command=lambda: webbrowser.open(self.last_url))
        self.open_btn.pack(side="left")

        self.refresh_status()
        self.link.focus_set()
        root.after(100, self.poll)

    # ----- helpers -----

    def paste(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        self.link.delete(0, "end")
        self.link.insert(0, text.strip())

    def log(self, msg: str):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def refresh_status(self):
        self.status.configure(text="Paste a reel link and click Post reel.")

    def set_busy(self, busy: bool):
        self.post_btn.configure(state="disabled" if busy else "normal",
                                text="Working..." if busy else "Post reel")
        self.link.configure(state="disabled" if busy else "normal")

    # ----- worker -----

    def start(self):
        if str(self.post_btn["state"]) == "disabled":
            return
        url = self.link.get().strip()
        if not url:
            messagebox.showinfo("Insta Migrator", "Paste a reel link first.")
            return
        self.set_busy(True)
        self.log(f"--- {url}")
        threading.Thread(target=self.work, args=(url,), daemon=True).start()

    def work(self, url: str):
        """Runs in a background thread so the window doesn't freeze."""
        try:
            new_url = migrate.migrate(url, log=lambda m: events.put(("log", m)),
                                      code_handler=self.ask_code)
            events.put(("done", new_url))
        except migrate.MigrateError as e:
            events.put(("error", str(e)))
        except Exception as e:
            traceback.print_exc()
            events.put(("error", f"{type(e).__name__}: {e}"))

    def ask_code(self, username, choice) -> str:
        """Called from the worker thread; asks the main window for a code and waits."""
        answer = {}
        done = threading.Event()
        events.put(("ask_code", (choice, answer, done)))
        done.wait()
        return answer.get("code", "")

    def poll(self):
        while not events.empty():
            kind, data = events.get()
            if kind == "log":
                self.log(data)
            elif kind == "ask_code":
                choice, answer, done = data
                code = simpledialog.askstring(
                    "Security code", f"Instagram sent a security code ({choice}).\nEnter it:",
                    parent=self.root)
                answer["code"] = (code or "").strip()
                done.set()
            elif kind == "done":
                self.last_url = data
                self.open_btn.configure(state="normal")
                self.link.configure(state="normal")
                self.link.delete(0, "end")
                self.set_busy(False)
                self.refresh_status()
                messagebox.showinfo("Insta Migrator", f"Posted!\n{data}")
            elif kind == "error":
                self.log("Error: " + data)
                self.set_busy(False)
                self.refresh_status()
                messagebox.showwarning("Insta Migrator", data)
        self.root.after(100, self.poll)


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
