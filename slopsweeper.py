# SlopSweeper — a modern uninstaller that never asks for admin for itself.
# Lists desktop + Store apps, uninstalls per-user and Store apps with zero UAC
# prompts, scans for leftovers and cleans the user-scope ones. Machine-wide
# apps are flagged "ADMIN NEEDED": Windows itself demands elevation to remove
# those, whoever asks — SlopSweeper never elevates itself.
#
# Run:  python slopsweeper.py        (needs: pip install customtkinter)

import json
import os
import re
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox

import customtkinter as ctk

try:
    import winreg
except ImportError:  # non-Windows dev machines
    winreg = None

APP_TITLE = "SlopSweeper"
ACCENT = "#FF7A1A"
BG = "#0F1115"
PANEL = "#171B22"
PANEL2 = "#1E242E"
TEXT = "#E8EAED"
MUTED = "#9AA3AF"

UNINSTALL_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
GENERIC_TOKENS = {"microsoft", "windows", "intel", "google", "update", "setup",
                  "install", "corporation", "software", "installer"}


def fmt_size(n):
    if n is None:
        return "—"
    v = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or u == "TB":
            return f"{v:.1f} {u}" if u != "B" else f"{int(v)} B"
        v /= 1024
    return f"{v:.1f} TB"


def folder_size(path):
    """Fast iterative size walk (scandir, no symlink following, bails on errors)."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


class InstalledApp:
    def __init__(self, name, version="", publisher="", uninstall="", quiet="",
                 location="", size=None, kind="PerUser", package_full_name=""):
        self.name = name
        self.version = version
        self.publisher = publisher
        self.uninstall = uninstall
        self.quiet = quiet
        self.location = location
        self.size = size
        self.kind = kind  # PerUser | MachineWide | Store
        self.package_full_name = package_full_name

    @property
    def kind_text(self):
        return {"Store": "STORE", "MachineWide": "ADMIN NEEDED", "PerUser": "NO ADMIN"}[self.kind]

    @property
    def size_text(self):
        return fmt_size(self.size)


# ---------------------------------------------------------------- scanning

def _scan_uninstall_hive(root, view_flags, kind):
    apps = []
    try:
        base = winreg.OpenKey(root, UNINSTALL_PATH, 0, winreg.KEY_READ | view_flags)
    except OSError:
        return apps
    with base:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(base, i)
            except OSError:
                break
            i += 1
            try:
                key = winreg.OpenKey(base, sub, 0, winreg.KEY_READ | view_flags)
            except OSError:
                continue
            with key:
                def val(n, default=""):
                    try:
                        v, _ = winreg.QueryValueEx(key, n)
                        return v
                    except OSError:
                        return default
                name = val("DisplayName")
                if not name:
                    continue
                if val("SystemComponent", 0) == 1:
                    continue
                if val("ParentKeyName", None):
                    continue
                release = str(val("ReleaseType", ""))
                if "Update" in release or "Hotfix" in release:
                    continue
                est = val("EstimatedSize", 0)
                apps.append(InstalledApp(
                    name=str(name).strip(),
                    version=str(val("DisplayVersion", "")),
                    publisher=str(val("Publisher", "")),
                    uninstall=str(val("UninstallString", "")),
                    quiet=str(val("QuietUninstallString", "")),
                    location=str(val("InstallLocation", "")),
                    size=int(est) * 1024 if est else None,
                    kind=kind,
                ))
    return apps


def scan_desktop_apps():
    if winreg is None:
        return []
    apps, seen = [], set()
    sources = []
    for root, kind in ((winreg.HKEY_CURRENT_USER, "PerUser"),
                       (winreg.HKEY_LOCAL_MACHINE, "MachineWide")):
        for flags in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            sources.append((root, flags, kind))
    for root, flags, kind in sources:
        for app in _scan_uninstall_hive(root, flags, kind):
            dedupe = (app.name + "|" + app.publisher).lower()
            if dedupe in seen:
                continue
            seen.add(dedupe)
            apps.append(app)
    return apps


def scan_store_apps():
    cmd = ("Get-AppxPackage | Where-Object { -not $_.NonRemovable -and -not $_.IsFramework "
           "-and $_.SignatureKind -ne 'System' } | Select-Object Name,PackageFullName,Publisher,"
           "@{N='Version';E={$_.Version.ToString()}},InstallLocation | ConvertTo-Json")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                             capture_output=True, text=True, timeout=60,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(out.stdout) if out.stdout.strip() else []
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    hide = ("Microsoft.Windows.", "Microsoft.NET.", "Microsoft.VCLibs",
            "Microsoft.UI.Xaml", "Microsoft.Services.Store")
    apps = []
    for d in data:
        name = d.get("Name") or ""
        full = d.get("PackageFullName") or ""
        if not name or not full or name.startswith(hide):
            continue
        publisher = d.get("Publisher") or ""
        m = re.search(r"CN=([^,]+)", publisher)
        if m:
            publisher = m.group(1)
        head = name.split("_")[0]
        parts = head.split(".")
        pretty = " ".join(parts[1:]) if len(parts) > 1 and parts[0].lower().startswith("microsoft") else head
        apps.append(InstalledApp(name=pretty, version=str(d.get("Version") or ""),
                                 publisher=publisher, kind="Store",
                                 package_full_name=full,
                                 location=d.get("InstallLocation") or ""))
    return apps


# ---------------------------------------------------------------- uninstall

def split_command(cmd):
    cmd = cmd.strip()
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        if end < 0:
            return None, ""
        return os.path.expandvars(cmd[1:end]), cmd[end + 1:].strip()
    idx = cmd.lower().find(".exe")
    if idx >= 0:
        return os.path.expandvars(cmd[:idx + 4]), cmd[idx + 4:].strip()
    parts = cmd.split(" ", 1)
    return os.path.expandvars(parts[0]), (parts[1] if len(parts) > 1 else "")


def run_uninstall(app, prefer_quiet, done):
    """Runs on a worker thread. done(message) is called back on the UI thread by caller."""
    if app.kind == "Store":
        try:
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 f"Remove-AppxPackage -Package '{app.package_full_name}'"],
                capture_output=True, text=True, timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            msg = "Store app removed." if out.returncode == 0 else "Store removal failed: " + out.stderr.strip()
        except Exception as ex:
            msg = f"Store removal error: {ex}"
        done(msg)
        return

    cmd = app.quiet if (prefer_quiet and app.quiet) else app.uninstall
    if not cmd:
        done("No uninstaller found for this app.")
        return
    cmd = re.sub(r'msiexec(\.exe)?"?\s+/I', "msiexec.exe /X", cmd, flags=re.IGNORECASE)
    file, args = split_command(cmd)
    if not file:
        done("Could not understand the uninstall command.")
        return
    try:
        proc = subprocess.Popen(f'"{file}" {args}' if " " in file else f"{file} {args}",
                                shell=False)
        proc.wait()
        msg = "Uninstaller finished." if proc.returncode == 0 else f"Uninstaller finished (code {proc.returncode})."
    except Exception as ex:
        msg = f"Uninstaller error: {ex}"
    done(msg)


# ---------------------------------------------------------------- leftovers

def build_tokens(app):
    raw = []

    def add_words(s):
        for w in re.split(r"[\s\-_\.()&]+", s or ""):
            if len(w) >= 4:
                raw.append(w)
        squash = re.sub(r"[^A-Za-z0-9]", "", s or "")
        if len(squash) >= 4:
            raw.append(squash)

    add_words(app.name)
    add_words(app.publisher)
    out, seen = [], set()
    for t in raw:
        if t.lower() in GENERIC_TOKENS or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
    return out


def _matches(candidate, tokens):
    squash = re.sub(r"[^A-Za-z0-9]", "", candidate)
    return any(squash.lower() == t.lower() or t.lower() in candidate.lower() for t in tokens)


def scan_leftovers(app):
    """Wide but shallow sweep: many roots, top level only (plus Start Menu
    shortcuts one level deep), sizes computed only for actual matches.
    That keeps it fast — no full-disk recursion, ever."""
    tokens = build_tokens(app)
    items = []  # dicts: display, path, is_reg, admin, size
    if not tokens:
        return items
    seen = set()

    def add_match(full, admin, display=None):
        key = full.lower()
        if key in seen:
            return
        seen.add(key)
        if admin:
            size = 0
        elif os.path.isdir(full):
            size = folder_size(full)
        else:
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
        items.append({"display": display or full, "path": full, "is_reg": False,
                      "admin": admin, "size": size})

    def scan_root(root, admin, depth=0):
        if not root or not os.path.isdir(root):
            return
        try:
            entries = list(os.scandir(root))
        except OSError:
            return
        for entry in entries:
            name = entry.name
            stem = os.path.splitext(name)[0]
            if _matches(name, tokens) or _matches(stem, tokens):
                add_match(entry.path, admin)
            elif depth > 0 and entry.is_dir(follow_symlinks=False):
                scan_root(entry.path, admin, depth - 1)

    roaming = os.environ.get("APPDATA", "")
    local = os.environ.get("LOCALAPPDATA", "")
    programdata = os.environ.get("ProgramData", "")
    home = os.environ.get("USERPROFILE", "")
    temp = os.environ.get("TEMP", "")
    program_files = os.environ.get("ProgramFiles", "")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", "")

    # User-scope roots — deletable with no admin. Includes hidden dot-folders in
    # the home folder (where AI tools stash .cursor, .pinokio, .trae, ...),
    # Store package data, Temp, Documents and Downloads.
    for root in (roaming, local, os.path.join(local, "Programs"),
                 os.path.join(local, "Packages"), home, temp,
                 os.path.join(home, "Documents"), os.path.join(home, "Downloads")):
        scan_root(root, False)
    # Start Menu shortcuts, one folder deep.
    scan_root(os.path.join(roaming, "Microsoft", "Windows", "Start Menu", "Programs"), False, depth=1)
    # Machine-scope roots — listed for honesty, flagged admin, never deleted by us.
    for root in (programdata, program_files, program_files_x86):
        scan_root(root, True)
    scan_root(os.path.join(programdata, "Microsoft", "Windows", "Start Menu", "Programs"), True, depth=1)

    loc = (app.location or "").rstrip("\\")
    if loc and os.path.isdir(loc) and loc.lower() not in seen:
        admin = app.kind == "MachineWide"
        items.append({"display": loc + "  (install folder)", "path": loc, "is_reg": False,
                      "admin": admin, "size": 0 if admin else folder_size(loc)})

    def scan_reg(root, root_name, admin):
        try:
            soft = winreg.OpenKey(root, "Software", 0, winreg.KEY_READ)
        except OSError:
            return
        with soft:
            i = 0
            subs = []
            while True:
                try:
                    subs.append(winreg.EnumKey(soft, i))
                except OSError:
                    break
                i += 1
            for sub in subs:
                if _matches(sub, tokens):
                    path = f"{root_name}\\Software\\{sub}"
                    if path.lower() not in seen:
                        seen.add(path.lower())
                        items.append({"display": path, "path": path, "is_reg": True,
                                      "admin": admin, "size": 0})
                try:
                    pub = winreg.OpenKey(soft, sub, 0, winreg.KEY_READ)
                except OSError:
                    continue
                with pub:
                    j = 0
                    while True:
                        try:
                            inner = winreg.EnumKey(pub, j)
                        except OSError:
                            break
                        j += 1
                        if _matches(inner, tokens):
                            path = f"{root_name}\\Software\\{sub}\\{inner}"
                            if path.lower() not in seen:
                                seen.add(path.lower())
                                items.append({"display": path, "path": path, "is_reg": True,
                                              "admin": admin, "size": 0})

    if winreg is not None:
        scan_reg(winreg.HKEY_CURRENT_USER, "HKEY_CURRENT_USER", False)
        scan_reg(winreg.HKEY_LOCAL_MACHINE, "HKEY_LOCAL_MACHINE", True)

    items.sort(key=lambda x: (x["admin"], x["display"].lower()))
    return items


def delete_leftover(item):
    if item["is_reg"]:
        parts = item["path"].split("\\")
        root = winreg.HKEY_LOCAL_MACHINE if parts[0] == "HKEY_LOCAL_MACHINE" else winreg.HKEY_CURRENT_USER
        parent_path = "\\".join(parts[1:-1])
        leaf = parts[-1]
        parent = winreg.OpenKey(root, parent_path, 0, winreg.KEY_WRITE)
        with parent:
            winreg.DeleteKey(parent, leaf) if False else _delete_tree(parent, leaf)
        return
    path = item["path"]
    if os.path.isdir(path):
        shutil.rmtree(path, onerror=_make_writable)
    elif os.path.isfile(path):
        os.chmod(path, 0o666)
        os.remove(path)


def _delete_tree(parent, sub):
    try:
        key = winreg.OpenKey(parent, sub, 0, winreg.KEY_READ | winreg.KEY_WRITE)
    except OSError:
        return
    with key:
        while True:
            try:
                child = winreg.EnumKey(key, 0)
            except OSError:
                break
            _delete_tree(key, child)
    winreg.DeleteKey(parent, sub)


def _make_writable(func, path, _exc):
    try:
        os.chmod(path, 0o666)
        func(path)
    except OSError:
        pass


# ---------------------------------------------------------------- UI

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")


class SlopSweeperApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1120x720")
        # Window/taskbar icon (icon.png sits next to the script, or inside the
        # PyInstaller bundle when frozen).
        try:
            import sys
            base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
            icon_path = os.path.join(base, "icon.png")
            if os.path.exists(icon_path):
                self._icon_img = tk.PhotoImage(file=icon_path)
                self.iconphoto(True, self._icon_img)
        except Exception:
            pass
        self.configure(fg_color=BG)
        self.apps = []
        self.filtered = []
        self.selected = None
        self.busy = False

        # header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=18, pady=(14, 4))
        ctk.CTkLabel(header, text="SlopSweeper", font=ctk.CTkFont(size=26, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header, text="  by ByteForge", font=ctk.CTkFont(size=13),
                     text_color=ACCENT).pack(side="left", pady=(8, 0))
        self.refresh_btn = ctk.CTkButton(header, text="↻  Refresh", width=110,
                                         fg_color=PANEL2, hover_color="#2A3342",
                                         command=self.start_scan)
        self.refresh_btn.pack(side="right")

        self.count_label = ctk.CTkLabel(self, text="Scanning your apps…",
                                        font=ctk.CTkFont(size=13), text_color=MUTED)
        self.count_label.pack(anchor="w", padx=20)

        # search
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self.apply_filter())
        search = ctk.CTkEntry(self, textvariable=self.search_var, height=38,
                              placeholder_text="Search apps…  (try: cursor, bluestacks, copilot)",
                              fg_color=PANEL, border_color=PANEL2, text_color=TEXT)
        search.pack(fill="x", padx=18, pady=(6, 10))

        # table
        table_frame = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=10)
        table_frame.pack(fill="both", expand=True, padx=18)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Slop.Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=TEXT, rowheight=30, borderwidth=0,
                        font=("Segoe UI", 11))
        style.configure("Slop.Treeview.Heading", background=PANEL2, foreground=TEXT,
                        font=("Segoe UI", 11, "bold"), borderwidth=0)
        style.map("Slop.Treeview", background=[("selected", ACCENT)],
                  foreground=[("selected", "#10131A")])
        self.tree = ttk.Treeview(table_frame, style="Slop.Treeview", show="headings",
                                 columns=("name", "publisher", "size", "kind"),
                                 selectmode="browse")
        self.tree.heading("name", text="App")
        self.tree.heading("publisher", text="Publisher")
        self.tree.heading("size", text="Size")
        self.tree.heading("kind", text="Type")
        self.tree.column("name", width=430)
        self.tree.column("publisher", width=260)
        self.tree.column("size", width=110, anchor="e")
        self.tree.column("kind", width=130, anchor="center")
        scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        scroll.pack(side="right", fill="y", pady=8)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        # action bar
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(10, 4))
        self.detail = ctk.CTkLabel(bar, text="Pick an app from the list.",
                                   font=ctk.CTkFont(size=13), text_color=MUTED)
        self.detail.pack(side="left")
        self.uninstall_btn = ctk.CTkButton(bar, text="Uninstall selected", width=180, height=40,
                                           fg_color=ACCENT, hover_color="#E56A0E",
                                           text_color="#10131A",
                                           font=ctk.CTkFont(size=14, weight="bold"),
                                           state="disabled", command=self.on_uninstall)
        self.uninstall_btn.pack(side="right")
        self.quiet_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(bar, text="Quiet uninstall if available", variable=self.quiet_var,
                        fg_color=ACCENT, hover_color="#E56A0E", text_color=TEXT).pack(side="right", padx=14)

        self.status = ctk.CTkLabel(self, text="", font=ctk.CTkFont(size=12), text_color=MUTED)
        self.status.pack(anchor="w", padx=20, pady=(0, 10))

        self.after(200, self.start_scan)

    # ---- scanning
    def start_scan(self):
        if self.busy:
            return
        self.busy = True
        self.refresh_btn.configure(state="disabled")
        self.set_status("Scanning…")

        def work():
            desktop = scan_desktop_apps()
            store = scan_store_apps()
            apps = sorted(desktop + store, key=lambda a: a.name.lower())
            self.after(0, lambda: self.scan_done(apps))

        threading.Thread(target=work, daemon=True).start()

    def scan_done(self, apps):
        self.apps = apps
        self.busy = False
        self.refresh_btn.configure(state="normal")
        self.apply_filter()
        total = sum(a.size or 0 for a in apps)
        self.count_label.configure(
            text=f"{len(apps)} apps found   •   {fmt_size(total)} in known sizes   •   "
                 f"{sum(1 for a in apps if a.kind != 'MachineWide')} removable with NO admin prompt")
        self.set_status("Ready. Per-user and Store apps uninstall with no admin prompt at all. "
                        "“ADMIN NEEDED” apps are machine-wide — Windows will ask, once, from their own uninstaller.")
        # fill missing sizes in the background
        threading.Thread(target=self.fill_sizes, daemon=True).start()

    def fill_sizes(self):
        for app in list(self.apps):
            if app.size is None and app.location and os.path.isdir(app.location):
                try:
                    app.size = folder_size(app.location)
                    self.after(0, self.refresh_row, app)
                except Exception:
                    pass

    def refresh_row(self, app):
        for iid in self.tree.get_children():
            if self.tree.item(iid, "values") and self._app_for_iid(iid) is app:
                vals = list(self.tree.item(iid, "values"))
                vals[2] = app.size_text
                self.tree.item(iid, values=vals)
                break

    # ---- filtering / selection
    def apply_filter(self):
        q = self.search_var.get().strip().lower()
        self.filtered = [a for a in self.apps
                         if q in a.name.lower() or q in a.publisher.lower()]
        self._iid_to_app = {}
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for idx, app in enumerate(self.filtered):
            iid = self.tree.insert("", "end", values=(app.name, app.publisher,
                                                      app.size_text, app.kind_text))
            self._iid_to_app[iid] = app

    def _app_for_iid(self, iid):
        return getattr(self, "_iid_to_app", {}).get(iid)

    def on_select(self, _event=None):
        sel = self.tree.selection()
        self.selected = self._app_for_iid(sel[0]) if sel else None
        if self.selected is None:
            self.uninstall_btn.configure(state="disabled")
            self.detail.configure(text="Pick an app from the list.")
            return
        a = self.selected
        note = {"PerUser": "No admin prompt — guaranteed.",
                "Store": "No admin prompt — guaranteed.",
                "MachineWide": "Machine-wide app: its uninstaller will ask Windows for admin, once."}[a.kind]
        self.detail.configure(text=f"{a.name}  •  {a.size_text}  •  {note}")
        self.uninstall_btn.configure(state="normal")

    # ---- uninstall flow
    def on_uninstall(self):
        app = self.selected
        if app is None or self.busy:
            return
        extra = ""
        if app.kind == "MachineWide":
            extra = ("\n\nThis one is installed machine-wide, so its own uninstaller will "
                     "show a Windows admin prompt. SlopSweeper itself never elevates.")
        if not messagebox.askyesno("Uninstall", f"Uninstall {app.name}?{extra}"):
            return
        self.busy = True
        self.uninstall_btn.configure(state="disabled")
        self.set_status(f"Uninstalling {app.name}… follow any window its uninstaller opens.")

        def done(msg):
            self.after(0, lambda: self.uninstall_done(app, msg))

        threading.Thread(target=run_uninstall,
                         args=(app, self.quiet_var.get(), done), daemon=True).start()

    def uninstall_done(self, app, msg):
        self.set_status(f"{app.name}: {msg}")
        # Was it actually removed?
        still = [a for a in scan_desktop_apps() + [] if a.name == app.name and a.kind != "Store"]
        gone = app.kind == "Store" or not still
        if gone:
            self.apps = [a for a in self.apps if a is not app]
            self.apply_filter()
        self.busy = False
        self.uninstall_btn.configure(state="normal" if self.selected else "disabled")
        # Offer leftover cleanup either way — partial uninstalls leave the most slop.
        self.offer_leftovers(app)

    def offer_leftovers(self, app):
        self.set_status(f"Scanning for leftovers from {app.name}…")

        def work():
            items = scan_leftovers(app)
            self.after(0, lambda: self.show_leftovers(app, items))

        threading.Thread(target=work, daemon=True).start()

    def show_leftovers(self, app, items):
        if not items:
            self.set_status(f"{app.name}: no leftovers found. Clean.")
            return
        win = ctk.CTkToplevel(self)
        win.title(f"Leftover scan — {app.name}")
        win.geometry("760x480")
        win.configure(fg_color=BG)
        win.grab_set()
        ctk.CTkLabel(win, text=f"{len(items)} possible leftovers from {app.name}",
                     font=ctk.CTkFont(size=16, weight="bold"), text_color=TEXT).pack(anchor="w", padx=16, pady=(14, 2))
        ctk.CTkLabel(win, text="Ticked items get deleted. Admin items are listed for honesty — "
                               "they need elevation, so SlopSweeper leaves them alone.",
                     font=ctk.CTkFont(size=12), text_color=MUTED).pack(anchor="w", padx=16)

        frame = ctk.CTkScrollableFrame(win, fg_color=PANEL)
        frame.pack(fill="both", expand=True, padx=16, pady=10)
        checks = []
        for item in items:
            var = tk.BooleanVar(value=not item["admin"])
            row = ctk.CTkFrame(frame, fg_color="transparent")
            row.pack(fill="x", pady=2)
            cb = ctk.CTkCheckBox(row, text="", variable=var, width=24,
                                 fg_color=ACCENT, hover_color="#E56A0E",
                                 state="disabled" if item["admin"] else "normal")
            cb.pack(side="left")
            label = item["display"]
            if item["is_reg"]:
                label += "   (registry)"
            else:
                label += f"   ({fmt_size(item['size'])})"
            if item["admin"]:
                label += "   — ADMIN, skipped"
            ctk.CTkLabel(row, text=label, font=ctk.CTkFont(size=11),
                         text_color=MUTED if item["admin"] else TEXT).pack(side="left")
            checks.append((var, item))

        def do_delete():
            chosen = [it for var, it in checks if var.get() and not it["admin"]]
            ok = failed = 0
            for it in chosen:
                try:
                    delete_leftover(it)
                    ok += 1
                except Exception:
                    failed += 1
            win.destroy()
            self.set_status(f"Leftover cleanup for {app.name}: deleted {ok}, failed {failed} "
                            f"(failed usually means a file was in use).")

        btns = ctk.CTkFrame(win, fg_color="transparent")
        btns.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(btns, text="Delete ticked leftovers", fg_color=ACCENT,
                      hover_color="#E56A0E", text_color="#10131A",
                      font=ctk.CTkFont(size=13, weight="bold"),
                      command=do_delete).pack(side="right")
        ctk.CTkButton(btns, text="Skip", fg_color=PANEL2, hover_color="#2A3342",
                      command=win.destroy).pack(side="right", padx=10)

    def set_status(self, text):
        self.status.configure(text=text)


if __name__ == "__main__":
    SlopSweeperApp().mainloop()
