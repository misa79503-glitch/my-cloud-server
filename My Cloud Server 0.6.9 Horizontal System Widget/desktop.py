from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from tkinter import Tk, StringVar, filedialog, messagebox, colorchooser
from tkinter import ttk
import tkinter as tk

from config_store import store
from cloud_server import APP_VERSION, HOST, PORT, runtime
from branding import make_brand_icon
from PIL import ImageTk

BG = "#09090B"
SIDEBAR = "#101014"
PANEL = "#15151B"
PANEL2 = "#1C1C24"
LINE = "#2A2A33"
TEXT = "#F4F4F5"
MUTED = "#A1A1AA"
ACCENT = "#8B5CF6"
GREEN = "#22C55E"
RED = "#EF4444"


def _contrast_text(hex_color: str) -> str:
    """Return black or white text with the stronger WCAG contrast on a solid accent."""
    try:
        value = hex_color.lstrip("#")
        channels = [int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        luminance = 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
        white_contrast = 1.05 / (luminance + 0.05)
        black_contrast = (luminance + 0.05) / 0.05
        return "#000000" if black_contrast >= white_contrast else "#FFFFFF"
    except (ValueError, AttributeError):
        return "#FFFFFF"


def _clean_executable_path(value: str | None) -> str | None:
    """Normalize a Windows executable path; never pass shell-escaped quotes to CreateProcess."""
    if not value:
        return None
    value = os.path.expandvars(str(value).strip())
    # Some PATH entries are accidentally stored with quotes or CMD-style \" escapes.
    value = value.replace('\\"', '"').replace("\\'", "'").strip()
    while len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value or None


def tailscale_exe() -> str | None:
    found = shutil.which("tailscale") or shutil.which("tailscale.exe")
    candidates: list[str] = []
    cleaned = _clean_executable_path(found)
    if cleaned:
        candidates.append(cleaned)

    program_files = _clean_executable_path(os.environ.get("ProgramFiles")) or r"C:\Program Files"
    program_files_x86 = _clean_executable_path(os.environ.get("ProgramFiles(x86)")) or r"C:\Program Files (x86)"
    candidates.extend([
        str(Path(program_files) / "Tailscale" / "tailscale.exe"),
        str(Path(program_files_x86) / "Tailscale" / "tailscale.exe"),
    ])

    for candidate in candidates:
        clean_candidate = _clean_executable_path(candidate)
        if clean_candidate and Path(clean_candidate).is_file():
            return str(Path(clean_candidate).resolve())
    return None


def tailscale_remote_url() -> str:
    exe = tailscale_exe()
    if not exe:
        return ""
    try:
        result = subprocess.run([exe, "serve", "status"], capture_output=True, text=True, timeout=12,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = (result.stdout or "") + "\n" + (result.stderr or "")
        match = re.search(r"https://[a-zA-Z0-9.-]+\.ts\.net(?::\d+)?", text)
        return match.group(0) if match else ""
    except (OSError, subprocess.SubprocessError):
        return ""


class MyCloudDesktop:
    def __init__(self) -> None:
        self.root = Tk()
        self.root.title(f"My Cloud Server · Windows Manager {APP_VERSION}")
        self.root.geometry("850x600")
        self.root.minsize(760, 550)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.status_var = StringVar(value="Запуск веб-сервера…")
        self.local_url_var = StringVar(value=f"http://127.0.0.1:{PORT}/")
        self.remote_url_var = StringVar(value="Tailscale не настроен")
        self.server_state_var = StringVar(value="ЗАПУСК")
        self.ts_state_var = StringVar(value="Проверка Tailscale…")
        self._closing = False
        self._ts_checking = False
        self._ts_enable_running = False
        self._ts_lock = threading.Lock()
        self._remote_url_cache = ""
        self._storage_roots_snapshot: tuple[str, ...] = ()
        self.accent = store.get_accent()
        self._primary_buttons: list[tk.Button] = []
        self._accent_labels: list[tk.Label] = []
        self._brand_photo = None
        self._brand_ico_path = store.directory / "brand-icon.ico"
        self._configure_style()
        self._build_ui()
        self.root.after(120, lambda: self._apply_windows_backdrop(self.root, 3))
        self.root.after(350, self.start_server)
        self.root.after(900, self._open_dashboard_if_online)
        self.root.after(2500, self.refresh_status)

    def _apply_windows_backdrop(self, window, backdrop_type: int = 3) -> None:
        """Ask Windows 11 DWM for a Mica/Acrylic backdrop when supported.

        Tkinter widgets remain readable dark surfaces; on unsupported Windows
        versions this is a no-op and the glass styling gracefully degrades.
        backdrop_type: 2=Mica, 3=transient Acrylic (Windows 11 22H2+).
        """
        if os.name != "nt":
            return
        try:
            import ctypes
            hwnd = int(window.winfo_id())
            dwmapi = ctypes.windll.dwmapi
            dark_mode = ctypes.c_int(1)
            backdrop = ctypes.c_int(backdrop_type)
            # DWMWA_USE_IMMERSIVE_DARK_MODE=20; DWMWA_SYSTEMBACKDROP_TYPE=38.
            dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
            dwmapi.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(backdrop), ctypes.sizeof(backdrop))
            # DWMWA_WINDOW_CORNER_PREFERENCE=33; 2 means rounded corners.
            corners = ctypes.c_int(2)
            dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corners), ctypes.sizeof(corners))
        except Exception:
            # Cosmetic Windows API support must never prevent the server from starting.
            pass

    def _configure_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                        borderwidth=0, rowheight=27, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background=PANEL2, foreground=MUTED,
                        relief="flat", font=("Segoe UI Semibold", 9))
        style.map("Treeview", background=[("selected", self.accent)], foreground=[("selected", "#FFFFFF")])

    def _button(self, parent, text, command, primary=False, width=None):
        primary_text = _contrast_text(self.accent) if primary else TEXT
        options = dict(text=text, command=command, bg=self.accent if primary else PANEL2,
                       fg=primary_text, activebackground=self._darken(self.accent) if primary else "#2B2B34",
                       activeforeground=primary_text, relief="flat", bd=0, padx=15, pady=9,
                       font=("Segoe UI Semibold", 9), cursor="hand2",
                       highlightthickness=1, highlightbackground=(self._darken(self.accent) if primary else LINE))
        if width is not None:
            options["width"] = width
        button = tk.Button(parent, **options)
        if primary:
            self._primary_buttons.append(button)
        return button

    @staticmethod
    def _darken(color: str) -> str:
        try:
            value = color.lstrip("#")
            channels = [max(0, int(value[i:i+2], 16) - 28) for i in (0, 2, 4)]
            return "#" + "".join(f"{channel:02X}" for channel in channels)
        except (ValueError, AttributeError):
            return "#6D45C7"

    def apply_accent(self, color: str, save: bool = True) -> None:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color or ""):
            return
        self.accent = color.upper()
        if save:
            store.update(accent=self.accent)
        for button in self._primary_buttons:
            try:
                readable = _contrast_text(self.accent)
                button.configure(bg=self.accent, fg=readable, activebackground=self._darken(self.accent),
                                 activeforeground=readable, highlightbackground=self._darken(self.accent))
            except tk.TclError:
                pass
        try:
            self.storage_list.configure(selectbackground=self.accent)
        except (AttributeError, tk.TclError):
            pass
        try:
            ttk.Style().map("Treeview", background=[("selected", self.accent)],
                            foreground=[("selected", _contrast_text(self.accent))])
        except tk.TclError:
            pass
        for label in self._accent_labels:
            try:
                label.configure(fg=self.accent)
            except tk.TclError:
                pass
        self._refresh_brand_icon()

    def _refresh_brand_icon(self) -> None:
        """Refresh the in-window logo and Windows taskbar/window icon."""
        try:
            image = make_brand_icon(self.accent, 64)
            self._brand_photo = ImageTk.PhotoImage(image)
            if hasattr(self, "brand_logo"):
                self.brand_logo.configure(image=self._brand_photo, bg="#000000")
            # Keep a generated ICO in AppData; the running window can use the
            # selected accent even though the packaged EXE file icon is static.
            make_brand_icon(self.accent, 256).save(
                self._brand_ico_path, format="ICO",
                sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
            )
            try:
                self.root.iconbitmap(default=str(self._brand_ico_path))
            except tk.TclError:
                self.root.iconphoto(True, self._brand_photo)
        except Exception:
            # Branding is cosmetic: a failed icon refresh must not stop the server.
            pass

    def open_appearance_settings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Внешний вид · My Cloud Server")
        dialog.configure(bg=BG)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.geometry("520x470")
        dialog.minsize(520, 470)
        tk.Label(dialog, text="ВНЕШНИЙ ВИД", bg=BG, fg=TEXT,
                 font=("Segoe UI Semibold", 14)).pack(anchor="w", padx=22, pady=(20, 4))
        tk.Label(dialog, text="Акцентный цвет применяется к кнопкам и выделениям Windows Manager,\n"
                 "а также синхронизируется с мобильным веб-интерфейсом.\n"
                 "В Windows 11 используется системный Acrylic/Mica backdrop.",
                 bg=BG, fg=MUTED, justify="left", font=("Segoe UI", 9)).pack(anchor="w", padx=22, pady=(0, 16))
        preview = tk.Frame(dialog, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        preview.pack(fill="x", padx=22, pady=(0, 14))
        chip = tk.Label(preview, text="●  Текущий акцент", bg=PANEL, fg=self.accent,
                        font=("Segoe UI Semibold", 11), padx=14, pady=12)
        chip.pack(side="left")
        custom_row = tk.Frame(dialog, bg=BG)
        custom_row.pack(fill="x", padx=22, pady=4)
        self._button(custom_row, "Выбрать любой цвет…", lambda: choose_custom(), primary=True).pack(side="left")
        hex_var = StringVar(value=self.accent)
        tk.Label(custom_row, textvariable=hex_var, bg=BG, fg=MUTED, font=("Consolas", 10)).pack(side="right")
        palette = tk.Frame(dialog, bg=BG)
        palette.pack(anchor="w", padx=22, pady=15)
        colors = ["#8B5CF6", "#3B82F6", "#06B6D4", "#10B981", "#22C55E", "#EAB308", "#F97316", "#EF4444", "#EC4899", "#FFFFFF"]
        def choose(color: str):
            self.apply_accent(color)
            chip.configure(fg=self.accent)
            hex_var.set(self.accent)
        def choose_custom():
            chosen = colorchooser.askcolor(color=self.accent, parent=dialog, title="Выбери акцентный цвет")[1]
            if chosen:
                choose(chosen)
        for color in colors:
            tk.Button(palette, bg=color, activebackground=color, width=4, height=2, relief="flat", bd=0,
                      command=lambda c=color: choose(c), cursor="hand2",
                      highlightthickness=1, highlightbackground="#454550").pack(side="left", padx=(0, 8))
        tk.Label(dialog, text="Цвет сохраняется в AppData и будет таким же на телефоне.", bg=BG, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w", padx=22, pady=(3, 0))
        done_button = self._button(dialog, "Применить и закрыть", dialog.destroy, primary=True)
        done_button.configure(font=("Segoe UI Semibold", 12), padx=28, pady=16, height=2,
                              highlightthickness=1, cursor="hand2")
        done_button.pack(fill="x", padx=22, pady=(17, 24), ipady=10)
        dialog.after(80, lambda: self._apply_windows_backdrop(dialog, 3))

    def _build_ui(self):
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=26, pady=(22, 16))
        self.brand_logo = tk.Label(header, bg="#000000", bd=0, highlightthickness=0)
        self.brand_logo.pack(side="left", padx=(0, 13))
        self._refresh_brand_icon()
        title_box = tk.Frame(header, bg=BG)
        title_box.pack(side="left", fill="y")
        tk.Label(title_box, text="My Cloud Server", bg=BG, fg=TEXT,
                 font=("Segoe UI Semibold", 20)).pack(anchor="w")
        tk.Label(title_box, text=f"WINDOWS SERVER MANAGER  ·  VERSION {APP_VERSION}", bg=BG,
                 fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w", pady=(2, 0))
        self.status_pill = tk.Label(header, textvariable=self.server_state_var, bg="#14251B", fg=GREEN,
                                    font=("Segoe UI Semibold", 8), padx=11, pady=7)
        self.status_pill.pack(side="right", anchor="n")

        panel = tk.Frame(self.root, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        panel.pack(fill="x", padx=26, pady=4)
        tk.Label(panel, text="СОСТОЯНИЕ ВЕБ-СЕРВЕРА", bg=PANEL, fg=MUTED,
                 font=("Segoe UI Semibold", 8)).pack(anchor="w", padx=18, pady=(16, 6))
        tk.Label(panel, textvariable=self.status_var, bg=PANEL, fg=TEXT,
                 font=("Segoe UI", 10), wraplength=680, justify="left").pack(anchor="w", padx=18, pady=(0, 13))
        url_line = tk.Frame(panel, bg=PANEL)
        url_line.pack(fill="x", padx=18, pady=(0, 17))
        tk.Label(url_line, text="Локальный адрес", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        local_url_label = tk.Label(url_line, textvariable=self.local_url_var, bg=PANEL, fg=self.accent,
                                   font=("Consolas", 9))
        local_url_label.pack(side="right")
        self._accent_labels.append(local_url_label)

        actions = tk.Frame(self.root, bg=BG)
        actions.pack(fill="x", padx=26, pady=(16, 5))
        tk.Label(actions, text="УПРАВЛЕНИЕ", bg=BG, fg=MUTED, font=("Segoe UI Semibold", 8)).pack(anchor="w", pady=(0, 9))
        row = tk.Frame(actions, bg=BG)
        row.pack(fill="x")
        self.start_button = self._button(row, "Запустить сервер", self.start_server, primary=True)
        self.start_button.pack(side="left", padx=(0, 8))
        self.stop_button = self._button(row, "Остановить", self.stop_server)
        self.stop_button.pack(side="left", padx=(0, 8))
        self._button(row, "Открыть веб-интерфейс", self.open_dashboard).pack(side="left", padx=(0, 8))
        self._button(row, "Аккаунты и активность", self.open_account_management).pack(side="left", padx=(0, 8))
        self._button(row, "Внешний вид", self.open_appearance_settings).pack(side="left")

        storage_panel = tk.Frame(self.root, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        storage_panel.pack(fill="both", expand=True, padx=26, pady=(17, 0))
        top = tk.Frame(storage_panel, bg=PANEL)
        top.pack(fill="x", padx=16, pady=(13, 8))
        tk.Label(top, text="ПАПКИ ХРАНИЛИЩА", bg=PANEL, fg=MUTED,
                 font=("Segoe UI Semibold", 8)).pack(side="left")
        self._button(top, "+ Добавить папку", self.add_storage).pack(side="right")
        self.storage_list = tk.Listbox(storage_panel, bg=PANEL, fg=TEXT, selectbackground=self.accent,
                                       highlightthickness=0, borderwidth=0, font=("Segoe UI", 9),
                                       height=4, activestyle="none")
        self.storage_list.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        self.refresh_storage_list()
        bottom = tk.Frame(storage_panel, bg=PANEL)
        bottom.pack(fill="x", padx=16, pady=(0, 13))
        self._button(bottom, "Убрать выбранную папку", self.remove_storage).pack(side="left")
        tk.Label(bottom, text="Файлы из удалённой папки не удаляются.", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="right")

        remote = tk.Frame(self.root, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        remote.pack(fill="x", padx=26, pady=14)
        rleft = tk.Frame(remote, bg=PANEL)
        rleft.pack(side="left", fill="both", expand=True, padx=16, pady=12)
        tk.Label(rleft, text="ЧАСТНЫЙ ДОСТУП ЧЕРЕЗ TAILSCALE", bg=PANEL, fg=MUTED,
                 font=("Segoe UI Semibold", 8)).pack(anchor="w")
        tk.Label(rleft, textvariable=self.remote_url_var, bg=PANEL, fg=TEXT,
                 font=("Consolas", 9), wraplength=420, justify="left").pack(anchor="w", pady=(5, 2))
        tk.Label(rleft, textvariable=self.ts_state_var, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8), wraplength=420, justify="left").pack(anchor="w")
        remote_buttons = tk.Frame(remote, bg=PANEL)
        remote_buttons.pack(side="right", padx=15, pady=15)
        self._button(remote_buttons, "Открыть удалённый адрес", self.open_remote).pack(fill="x", pady=(0, 7))
        self._button(remote_buttons, "Включить Tailscale HTTPS", self.enable_tailscale, primary=True).pack(fill="x")

        footer = tk.Frame(self.root, bg=BG)
        footer.pack(fill="x", padx=26, pady=(0, 13))
        tk.Label(footer, text="Сервер доступен только на этом ПК и через частный Tailscale Serve.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        self.root.after(1000, self.refresh_tailscale)

    def start_server(self):
        ok, message = runtime.start()
        if ok:
            self.server_state_var.set("ONLINE")
            self.status_pill.configure(bg="#14251B", fg=GREEN)
            self.status_var.set("Веб-сервер запущен. Веб-интерфейс открыт на локальном адресе.")
            self.local_url_var.set(message)
        else:
            self.server_state_var.set("OFFLINE")
            self.status_pill.configure(bg="#301819", fg=RED)
            self.status_var.set(message)
            # The packaged --windowed EXE has no console; surface the exact startup
            # reason here and persist it to AppData\MyCloudServer\logs\server.log.
            if not self._closing:
                messagebox.showerror("My Cloud Server не запустился", message)
        return ok

    def stop_server(self):
        runtime.stop()
        self.server_state_var.set("OFFLINE")
        self.status_pill.configure(bg="#301819", fg=RED)
        self.status_var.set("Веб-сервер остановлен. Удалённое подключение сейчас недоступно.")

    def _open_dashboard_if_online(self):
        """Auto-open only after the startup attempt succeeded (avoid a second popup)."""
        if not self._closing and runtime.running:
            webbrowser.open(f"http://127.0.0.1:{PORT}/")

    def open_dashboard(self):
        if not runtime.running and not self.start_server():
            return
        webbrowser.open(f"http://127.0.0.1:{PORT}/")

    def open_account_management(self):
        if not runtime.running and not self.start_server():
            return
        webbrowser.open(f"http://127.0.0.1:{PORT}/?page=users")

    def refresh_storage_list(self, force: bool = False):
        roots = tuple(str(root) for root in store.roots())
        if not force and roots == self._storage_roots_snapshot:
            return
        self._storage_roots_snapshot = roots
        self.storage_list.delete(0, tk.END)
        for i, root in enumerate(roots):
            self.storage_list.insert(tk.END, f"{i + 1}. {root}")

    def add_storage(self):
        selected = filedialog.askdirectory(title="Выбери папку для облачного хранилища", mustexist=True)
        if not selected:
            return
        ok, message = store.add_root(selected)
        if not ok:
            messagebox.showwarning("My Cloud Server", message)
        else:
            self.refresh_storage_list()
            self.status_var.set(f"Папка добавлена в пул хранилища: {message}")

    def remove_storage(self):
        selection = self.storage_list.curselection()
        if not selection:
            messagebox.showinfo("My Cloud Server", "Сначала выбери папку в списке.")
            return
        index = selection[0]
        if not messagebox.askyesno("Убрать хранилище", "Убрать папку из пула? Сами файлы останутся на диске."):
            return
        ok, message = store.remove_root(index)
        if not ok:
            messagebox.showwarning("My Cloud Server", message)
        else:
            self.refresh_storage_list()
            self.status_var.set(f"Папка убрана из пула. Файлы не удалены: {message}")

    def enable_tailscale(self):
        if not store.admin_configured():
            messagebox.showwarning("Сначала создай пароль", "Сначала нажми «Открыть веб-интерфейс» и создай пароль администратора. Затем включай удалённый доступ.")
            self.open_dashboard()
            return
        exe = tailscale_exe()
        if not exe:
            if messagebox.askyesno("Tailscale не найден", "Установить Tailscale? После установки войди в ту же учётную запись на ПК и телефоне."):
                webbrowser.open("https://tailscale.com/download/windows")
            return
        if not runtime.running and not self.start_server():
            return
        with self._ts_lock:
            if self._ts_enable_running:
                return
            self._ts_enable_running = True
        self.ts_state_var.set("Настраиваю частный HTTPS-доступ в фоне…")
        threading.Thread(target=self._enable_tailscale_worker, args=(exe,),
                         name="MyCloudTailscaleSetup", daemon=True).start()

    def _enable_tailscale_worker(self, exe: str) -> None:
        output = ""
        returncode = -1
        error = ""
        url = ""
        try:
            result = subprocess.run([str(Path(exe)), "serve", "--bg", str(PORT)], shell=False,
                                    capture_output=True, text=True, timeout=60,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            returncode = result.returncode
            output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
            if returncode == 0:
                url = tailscale_remote_url()
        except subprocess.TimeoutExpired:
            error = "Команда не завершилась за 60 секунд. Проверь Tailscale и попробуй снова."
        except OSError as exc:
            error = (f"Путь к программе: {exe}\n\nWindows не смог запустить tailscale.exe.\n{exc}\n\n"
                     "Проверь, что файл существует в C:\\Program Files\\Tailscale\\tailscale.exe, "
                     "или выполни в CMD команду: where tailscale")
        try:
            self.root.after(0, lambda: self._finish_tailscale_enable(returncode, output, error, url))
        except tk.TclError:
            with self._ts_lock:
                self._ts_enable_running = False

    def _finish_tailscale_enable(self, returncode: int, output: str, error: str, url: str) -> None:
        with self._ts_lock:
            self._ts_enable_running = False
        if self._closing:
            return
        if error:
            messagebox.showerror("Не удалось запустить Tailscale", error)
            self.refresh_tailscale()
            return
        if returncode == 0:
            if url:
                self._remote_url_cache = url
                self.remote_url_var.set(url)
                self.ts_state_var.set("Tailscale Serve активен · HTTPS · доступ только внутри твоей частной сети")
                messagebox.showinfo("Tailscale HTTPS включён", "Частный адрес облака:\n\n" + url + "\n\nУстанови Tailscale на телефон и войди в ту же учётную запись.")
            else:
                self.ts_state_var.set("Команда Tailscale выполнена. Проверяю адрес…")
                messagebox.showinfo("Команда Tailscale выполнена", output or "Tailscale Serve настроен. Нажми «Обновить статус» или проверь tailscale serve status.")
                self.refresh_tailscale()
        else:
            self.ts_state_var.set("Tailscale не смог включить HTTPS-доступ.")
            messagebox.showwarning("Tailscale вернул сообщение", output or "Команда завершилась с ошибкой. Проверь, что Tailscale запущен и вошёл в аккаунт.")

    def open_remote(self):
        url = self._remote_url_cache or self.remote_url_var.get()
        if url.startswith("https://"):
            webbrowser.open(url)
        else:
            self.refresh_tailscale()
            messagebox.showinfo("Удалённый доступ", "Сначала включи Tailscale HTTPS и проверь, что tailscale serve status показывает адрес.")

    def refresh_tailscale(self):
        # tailscale.exe can take several seconds to respond. Never run it on the
        # Tk event thread: doing so used to freeze the Manager during status polls.
        if self._closing:
            return
        with self._ts_lock:
            if self._ts_checking:
                return
            self._ts_checking = True
        threading.Thread(target=self._tailscale_status_worker,
                         name="MyCloudTailscaleStatus", daemon=True).start()

    def _tailscale_status_worker(self) -> None:
        exe = tailscale_exe()
        if not exe:
            status = ("Tailscale не установлен. Установи его на ПК и телефон.",
                      "Удалённый адрес пока не настроен", "")
        else:
            url = tailscale_remote_url()
            if url:
                status = ("Tailscale Serve активен · HTTPS · доступ только внутри твоей частной сети", url, url)
            else:
                status = ("Tailscale найден. Нажми «Включить Tailscale HTTPS».",
                          "Удалённый адрес пока не настроен", "")
        try:
            self.root.after(0, lambda: self._apply_tailscale_status(status))
        except tk.TclError:
            with self._ts_lock:
                self._ts_checking = False

    def _apply_tailscale_status(self, status: tuple[str, str, str]) -> None:
        with self._ts_lock:
            self._ts_checking = False
        if self._closing:
            return
        self.ts_state_var.set(status[0])
        self.remote_url_var.set(status[1])
        self._remote_url_cache = status[2]

    def refresh_status(self):
        if self._closing:
            return
        if runtime.running:
            self.server_state_var.set("ONLINE")
            self.status_pill.configure(bg="#14251B", fg=GREEN)
        else:
            self.server_state_var.set("OFFLINE")
            self.status_pill.configure(bg="#301819", fg=RED)
        latest_accent = store.get_accent()
        if latest_accent != self.accent:
            self.apply_accent(latest_accent, save=False)
        self.refresh_storage_list()
        self.refresh_tailscale()
        self.root.after(20000, self.refresh_status)

    def on_close(self):
        if messagebox.askyesno("Закрыть My Cloud Server", "При закрытии окна веб-сервер остановится. Продолжить?"):
            self._closing = True
            runtime.stop()
            self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    MyCloudDesktop().run()
