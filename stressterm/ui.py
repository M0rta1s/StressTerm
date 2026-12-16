"""Minimalist Apple & AI-inspired Tkinter GUI for StressTerm."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import json
import os
import queue
import re
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional
import webbrowser

from stressterm import __version__
from stressterm.engine import (
    DEFAULT_MAX_LOG_BYTES,
    DEFAULT_MAX_LOG_MB,
    AnomalyDetector,
    AnomalyRule,
    DiskLogStore,
    FilterConfig,
    LogEntry,
    ProcessRunner,
    WatchRule,
    default_anomaly_rules,
    format_duration,
    now_timestamp,
    parse_progress,
    strip_ansi,
)
from stressterm.themes import (
    DEFAULT_THEME,
    THEME_LABELS,
    THEME_ORDER,
    THEMES,
    build_button_palettes,
    hex_to_colorref,
    is_dark_theme,
    resolve_theme_name,
)
from stressterm.serial_utils import (
    COMMON_BAUDRATES,
    CommandScheduler,
    ScheduledCommand,
    SerialConfig,
    SerialRunner,
    SerialTransport,
    encode_serial_payload,
    extract_port_device,
    format_hex_bytes,
    list_serial_ports,
)


# Active theme palette (switchable at runtime: raycast / linear / voltagent / cyberpunk)
_CURRENT_THEME: str = DEFAULT_THEME
COLORS: dict[str, str] = dict(THEMES[DEFAULT_THEME])
_BUTTON_PALETTES: dict[str, tuple[str, str, str, str, str]] = build_button_palettes(COLORS)


def apply_theme_palette(theme_name: str) -> tuple[str, dict[str, str], dict[str, str]]:
    """Switch module-level COLORS and _BUTTON_PALETTES in-place."""
    global _CURRENT_THEME
    resolved = resolve_theme_name(theme_name)
    old_colors = dict(COLORS)
    new_colors = dict(THEMES[resolved])
    COLORS.clear()
    COLORS.update(new_colors)
    _BUTTON_PALETTES.clear()
    _BUTTON_PALETTES.update(build_button_palettes(COLORS))
    _CURRENT_THEME = resolved
    return resolved, old_colors, new_colors


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"

def _app_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(".")


def _resource_path(rel_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel_path)


DEFAULT_CONFIG_FILE = os.path.join(_app_base_dir(), "stressterm_config.json")
DEFAULT_SESSION_FILE = os.path.join(_app_base_dir(), "stressterm_session.json")
DEFAULT_SESSION_DIR = os.path.join(_app_base_dir(), ".stressterm_session")
DEFAULT_SERIAL_LOG_DIR = os.path.join(_app_base_dir(), "serial_logs")
DEFAULT_GITHUB_URL = "https://github.com/sekior11"


def _enable_hidpi() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def _apply_cyberpunk_titlebar(window: tk.Misc) -> None:
    """Apply dark obsidian caption bar and neon-cyan title text on Windows 10/11."""
    if sys.platform != "win32":
        return

    def _apply() -> None:
        try:
            if not window.winfo_exists():
                return
            window.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
            if not hwnd:
                hwnd = window.winfo_id()
            dwm = ctypes.windll.dwmapi
            dark = ctypes.c_int(1 if is_dark_theme(_CURRENT_THEME) else 0)
            # DWMWA_USE_IMMERSIVE_DARK_MODE: 20 (Win10 20H1+/Win11) and 19 (older Win10)
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
            # DWMWA_CAPTION_COLOR = 35 (COLORREF 0x00BBGGRR)
            caption = ctypes.c_int(hex_to_colorref(COLORS["ground"]))
            dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), ctypes.sizeof(caption))
            # DWMWA_TEXT_COLOR = 36 (COLORREF 0x00BBGGRR)
            text_col = ctypes.c_int(hex_to_colorref(COLORS["text"]))
            dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_col), ctypes.sizeof(text_col))
            # DWMWA_BORDER_COLOR = 34 (COLORREF 0x00BBGGRR)
            border_col = ctypes.c_int(hex_to_colorref(COLORS["border"]))
            dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_col), ctypes.sizeof(border_col))
        except Exception:
            pass

    _apply()
    try:
        window.bind("<Map>", lambda _e: _apply(), add="+")
    except Exception:
        pass


def _make_input(
    parent: tk.Misc,
    textvariable: tk.StringVar,
    font: tuple,
    width: Optional[int] = None,
    fg: Optional[str] = None,
    bg: Optional[str] = None,
    placeholder: str = "",
) -> tuple[tk.Frame, tk.Entry]:
    """Create a padded 1px-bordered input with focus ring highlight and optional overlay placeholder."""
    field_bg = bg or COLORS["input_bg"]
    wrap = tk.Frame(
        parent,
        bg=field_bg,
        highlightbackground=COLORS["border"],
        highlightcolor=COLORS["accent"],
        highlightthickness=1,
    )
    kwargs: dict = {
        "textvariable": textvariable,
        "bg": field_bg,
        "fg": fg or COLORS["text"],
        "insertbackground": COLORS["accent"],
        "selectbackground": COLORS["select_bg"],
        "selectforeground": COLORS["text"],
        "relief": "flat",
        "bd": 0,
        "font": font,
    }
    if width is not None:
        kwargs["width"] = width
    entry = tk.Entry(wrap, **kwargs)
    entry.pack(fill="both", expand=True, padx=7, pady=4)

    ph_label: Optional[tk.Label] = None
    if placeholder:
        ph_label = tk.Label(
            wrap,
            text=placeholder,
            bg=field_bg,
            fg=COLORS["placeholder"],
            font=font,
            anchor="w",
            cursor="xterm",
        )
        ph_label.bind("<Button-1>", lambda _e: entry.focus_set())

    def _sync_placeholder(*_args) -> None:
        if ph_label is None:
            return
        try:
            focused = entry.focus_get() is entry
        except Exception:
            focused = False
        if not textvariable.get() and not focused:
            ph_label.place(x=7, y=2, relheight=0.84)
        else:
            ph_label.place_forget()

    def _on_focus_in(_e) -> None:
        wrap.configure(highlightbackground=COLORS["accent"])
        _sync_placeholder()

    def _on_focus_out(_e) -> None:
        wrap.configure(highlightbackground=COLORS["border"])
        _sync_placeholder()

    entry.bind("<FocusIn>", _on_focus_in)
    entry.bind("<FocusOut>", _on_focus_out)
    if ph_label is not None:
        textvariable.trace_add("write", _sync_placeholder)
        _sync_placeholder()

    return wrap, entry


def _make_button(
    parent: tk.Misc,
    text: str,
    command: Callable[[], None],
    font: tuple,
    variant: str = "secondary",
    padx: int = 10,
    pady: int = 4,
    state: str = "normal",
) -> tk.Button:
    """Create a crisp flat developer-tool button with hover/press micro-interaction."""
    bg, fg, hover_bg, press_bg, border_c = _BUTTON_PALETTES.get(variant, _BUTTON_PALETTES["secondary"])

    btn = tk.Button(
        parent,
        text=text,
        command=command,
        bg=bg if state == "normal" else COLORS["surface_alt"],
        fg=fg,
        activebackground=press_bg,
        activeforeground=fg,
        disabledforeground=COLORS["text_muted"],
        font=font,
        relief="flat",
        bd=0,
        highlightbackground=border_c,
        highlightthickness=0,
        padx=padx,
        pady=pady,
        state=state,
        cursor="hand2" if state == "normal" else "arrow",
    )
    btn._st_colors = [bg, hover_bg, press_bg, border_c]  # type: ignore[attr-defined]
    btn._st_variant = variant  # type: ignore[attr-defined]

    def _on_enter(_e) -> None:
        if str(btn["state"]) == "normal":
            hover_border = COLORS["border_strong"] if btn._st_colors[3] == COLORS["border"] else btn._st_colors[3]  # type: ignore[attr-defined]
            btn.configure(bg=btn._st_colors[1], highlightbackground=hover_border)  # type: ignore[attr-defined]

    def _on_leave(_e) -> None:
        if str(btn["state"]) == "normal":
            btn.configure(bg=btn._st_colors[0], highlightbackground=btn._st_colors[3])  # type: ignore[attr-defined]

    btn.bind("<Enter>", _on_enter)
    btn.bind("<Leave>", _on_leave)
    return btn


def _set_button_variant(btn: tk.Button, variant: str, text: Optional[str] = None) -> None:
    bg, fg, hover_bg, press_bg, border_c = _BUTTON_PALETTES.get(variant, _BUTTON_PALETTES["secondary"])
    btn._st_colors = [bg, hover_bg, press_bg, border_c]  # type: ignore[attr-defined]
    btn._st_variant = variant  # type: ignore[attr-defined]
    kwargs: dict = {
        "fg": fg,
        "activebackground": press_bg,
        "activeforeground": fg,
        "highlightbackground": border_c,
    }
    if str(btn["state"]) == "normal":
        kwargs["bg"] = bg
    if text is not None:
        kwargs["text"] = text
    btn.configure(**kwargs)


def _set_button_state(btn: tk.Button, state: str, text: Optional[str] = None) -> None:
    kwargs: dict = {"state": state, "cursor": "hand2" if state == "normal" else "arrow"}
    if text is not None:
        kwargs["text"] = text
    colors = getattr(btn, "_st_colors", None)
    if colors:
        base_bg = colors[0] if state == "normal" else COLORS["surface_alt"]
        kwargs["bg"] = base_bg
    btn.configure(**kwargs)


class AnomalyRulesDialog(tk.Toplevel):
    """Modal dialog for managing anomaly detection rules."""

    def __init__(self, parent: tk.Misc, rules: list[AnomalyRule], on_save, mode_label: str = "") -> None:
        super().__init__(parent)
        suffix = f" · {mode_label}" if mode_label else ""
        self.title(f"异常自动捕获规则设置{suffix}")
        self.geometry("700x460")
        self.configure(bg=COLORS["ground"])
        self.transient(parent)
        self.grab_set()

        self._rules = [AnomalyRule.from_dict(r.to_dict()) for r in rules]
        self._on_save = on_save
        self._build_ui()
        self._refresh_list()
        _apply_cyberpunk_titlebar(self)

    def _build_ui(self) -> None:
        ui_font = ("Microsoft YaHei UI", 9)
        ui_bold = ("Microsoft YaHei UI", 9, "bold")

        header = tk.Label(
            self,
            text="日志行命中以下启用规则时，将自动保留至右侧「异常自动保留」面板",
            bg=COLORS["ground"],
            fg=COLORS["text_secondary"],
            font=ui_font,
            anchor="w",
        )
        header.pack(fill="x", padx=14, pady=(12, 8))

        list_frame = tk.Frame(self, bg=COLORS["surface"], highlightbackground=COLORS["border"], highlightthickness=1)
        list_frame.pack(fill="both", expand=True, padx=14, pady=4)

        cols = ("enabled", "name", "mode", "pattern")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", height=10)
        self.tree.heading("enabled", text="状态")
        self.tree.heading("name", text="标签名")
        self.tree.heading("mode", text="模式")
        self.tree.heading("pattern", text="关键字 / 正则表达式")
        self.tree.column("enabled", width=58, anchor="center")
        self.tree.column("name", width=110, anchor="w")
        self.tree.column("mode", width=80, anchor="center")
        self.tree.column("pattern", width=400, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)

        sb = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview, style="Dark.Vertical.TScrollbar")
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", lambda _e: self._toggle_selected())

        # Add rule row
        add_frame = tk.Frame(self, bg=COLORS["surface"], highlightbackground=COLORS["border"], highlightthickness=1)
        add_frame.pack(fill="x", padx=14, pady=8)

        tk.Label(add_frame, text="标签", bg=COLORS["surface"], fg=COLORS["text_muted"], font=ui_font).pack(side="left", padx=(10, 6), pady=8)
        self.name_var = tk.StringVar(value="CUSTOM")
        name_wrap, _ = _make_input(add_frame, self.name_var, font=("Consolas", 9), width=10)
        name_wrap.pack(side="left", padx=(0, 8), pady=6)

        tk.Label(add_frame, text="匹配规则", bg=COLORS["surface"], fg=COLORS["text_muted"], font=ui_font).pack(side="left", padx=(4, 6), pady=8)
        self.pat_var = tk.StringVar()
        pat_wrap, pat_entry = _make_input(add_frame, self.pat_var, font=("Consolas", 9), width=26)
        pat_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=6)
        pat_entry.bind("<Return>", lambda _e: self._add_rule())

        self.regex_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            add_frame,
            text="正则",
            variable=self.regex_var,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=ui_font,
        ).pack(side="left", padx=4)

        _make_button(add_frame, "+ 添加规则", self._add_rule, font=ui_bold, variant="primary", padx=10, pady=3).pack(side="left", padx=(6, 10), pady=6)

        # Bottom buttons
        btn_row = tk.Frame(self, bg=COLORS["ground"])
        btn_row.pack(fill="x", padx=14, pady=(2, 14))

        _make_button(btn_row, "启用 / 禁用", self._toggle_selected, font=ui_font, variant="secondary").pack(side="left", padx=(0, 6))
        _make_button(btn_row, "删除选中", self._delete_selected, font=ui_font, variant="danger").pack(side="left", padx=6)
        _make_button(btn_row, "恢复默认", self._reset_defaults, font=ui_font, variant="ghost").pack(side="left", padx=6)

        _make_button(btn_row, "保存生效", self._save, font=ui_bold, variant="primary", padx=14).pack(side="right", padx=(6, 0))
        _make_button(btn_row, "取消", self.destroy, font=ui_font, variant="secondary", padx=12).pack(side="right", padx=6)

    def _refresh_list(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for idx, r in enumerate(self._rules):
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    "启用" if r.enabled else "停用",
                    r.name,
                    "正则" if r.is_regex else "文本",
                    r.pattern,
                ),
            )

    def _add_rule(self) -> None:
        name = self.name_var.get().strip() or "CUSTOM"
        pat = self.pat_var.get().strip()
        if not pat:
            return
        rule = AnomalyRule(name=name, pattern=pat, is_regex=self.regex_var.get(), ignore_case=True, enabled=True)
        try:
            rule.compile()
        except Exception as exc:
            messagebox.showerror("规则无效", f"正则表达式编译失败:\n{exc}", parent=self)
            return
        self._rules.append(rule)
        self.pat_var.set("")
        self._refresh_list()

    def _toggle_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        self._rules[idx].enabled = not self._rules[idx].enabled
        self._refresh_list()

    def _delete_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        del self._rules[idx]
        self._refresh_list()

    def _reset_defaults(self) -> None:
        self._rules = default_anomaly_rules()
        self._refresh_list()

    def _save(self) -> None:
        self._on_save(self._rules)
        self.destroy()


def _load_github_icon(height: int = 34) -> Optional[tk.PhotoImage]:
    """Load the bundled GitHub icon (SVG on Tk 9.0+, PNG fallback on Tk 8.6)."""
    svg_path = _resource_path(os.path.join("assets", "github-icon.svg"))
    if os.path.exists(svg_path):
        try:
            with open(svg_path, "r", encoding="utf-8") as f:
                svg_data = f.read().replace("#161614", COLORS["text"])
            return tk.PhotoImage(data=svg_data, format=f"svg -scaletoheight {height}")
        except Exception:
            pass

    png_path = _resource_path(os.path.join("assets", "github-icon.png"))
    if os.path.exists(png_path):
        try:
            return tk.PhotoImage(file=png_path)
        except Exception:
            pass
    return None


class SettingsDialog(tk.Toplevel):
    """Settings modal with terminal preferences, GitHub icon, and profile link."""

    def __init__(
        self,
        parent: tk.Misc,
        auto_pause_on_exit: bool,
        max_log_entries: int,
        github_url: str,
        on_open_anomaly_rules: Callable[[], None],
        on_save: Callable[[bool, int, str], None],
        auto_save_serial_log: bool = True,
        serial_log_dir: str = "",
        on_save_serial: Optional[Callable[[bool, str], None]] = None,
        max_log_size_mb: int = DEFAULT_MAX_LOG_MB,
        on_save_log_limit: Optional[Callable[[int], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.title(f"设置 · StressTerm V{__version__}")
        self.geometry("640x548")
        self.resizable(False, False)
        self.configure(bg=COLORS["ground"])
        self.transient(parent)
        self.grab_set()

        ico_path = _resource_path(os.path.join("assets", "stressterm.ico"))
        if os.path.exists(ico_path):
            try:
                self.iconbitmap(ico_path)
            except Exception:
                pass

        self._on_open_anomaly_rules = on_open_anomaly_rules
        self._on_save = on_save
        self._on_save_serial = on_save_serial
        self._on_save_log_limit = on_save_log_limit
        self._github_icon_img: Optional[tk.PhotoImage] = _load_github_icon(34)

        self.auto_pause_var = tk.BooleanVar(value=auto_pause_on_exit)
        self.auto_save_serial_var = tk.BooleanVar(value=auto_save_serial_log)
        self.serial_log_dir_var = tk.StringVar(value=serial_log_dir or DEFAULT_SERIAL_LOG_DIR)
        self.max_logs_var = tk.StringVar(value=str(max_log_entries))
        self.max_log_mb_var = tk.StringVar(value=str(max_log_size_mb))
        self.github_url_var = tk.StringVar(value=github_url or DEFAULT_GITHUB_URL)

        self._build_ui()
        _apply_cyberpunk_titlebar(self)

    def _build_ui(self) -> None:
        ui_font = ("Microsoft YaHei UI", 9)
        ui_bold = ("Microsoft YaHei UI", 9, "bold")
        mono_small = ("Consolas", 9)
        micro_font = ("Consolas", 8, "bold")

        # --- Section 1: General Preferences ---
        gen_card = tk.Frame(self, bg=COLORS["surface"], highlightbackground=COLORS["border"], highlightthickness=1)
        gen_card.pack(fill="x", padx=14, pady=(14, 10))

        gen_hdr = tk.Frame(gen_card, bg=COLORS["surface_alt"])
        gen_hdr.pack(fill="x")
        tk.Label(gen_hdr, text="GENERAL", bg=COLORS["accent_bg"], fg=COLORS["accent"], font=micro_font, padx=6, pady=2).pack(side="left", padx=(10, 8), pady=7)
        tk.Label(gen_hdr, text="常规与运行行为", bg=COLORS["surface_alt"], fg=COLORS["text"], font=ui_bold).pack(side="left")

        tk.Frame(gen_card, height=1, bg=COLORS["border"]).pack(fill="x")

        gen_body = tk.Frame(gen_card, bg=COLORS["surface"])
        gen_body.pack(fill="x", padx=12, pady=10)

        tk.Checkbutton(
            gen_body,
            text="退出应用时自动暂停后台进程，并在下次进入时继续上次进度",
            variable=self.auto_pause_var,
            bg=COLORS["surface"],
            fg=COLORS["text"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=ui_font,
        ).pack(anchor="w", pady=(0, 8))

        tk.Checkbutton(
            gen_body,
            text="关闭串口时自动保存串口日志到本地目录",
            variable=self.auto_save_serial_var,
            bg=COLORS["surface"],
            fg=COLORS["text"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=ui_font,
        ).pack(anchor="w", pady=(0, 8))

        row_slog = tk.Frame(gen_body, bg=COLORS["surface"])
        row_slog.pack(fill="x", pady=(0, 8))
        tk.Label(row_slog, text="串口日志目录", bg=COLORS["surface"], fg=COLORS["text_secondary"], font=ui_font).pack(side="left", padx=(0, 8))
        slog_wrap, _ = _make_input(row_slog, self.serial_log_dir_var, font=mono_small)
        slog_wrap.pack(side="left", fill="x", expand=True)
        _make_button(
            row_slog,
            "浏览...",
            self._browse_serial_log_dir,
            font=ui_font,
            variant="secondary",
            padx=8,
            pady=2,
        ).pack(side="left", padx=(6, 0))

        row_buf = tk.Frame(gen_body, bg=COLORS["surface"])
        row_buf.pack(fill="x", pady=(0, 8))
        tk.Label(row_buf, text="最大内存日志保留行数", bg=COLORS["surface"], fg=COLORS["text_secondary"], font=ui_font).pack(side="left", padx=(0, 8))
        buf_wrap, _ = _make_input(row_buf, self.max_logs_var, font=mono_small, width=10)
        buf_wrap.pack(side="left")
        tk.Label(
            row_buf,
            text="0 = 不限行数（按大小上限自动淘汰）",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=ui_font,
        ).pack(side="left", padx=(8, 0))

        _make_button(
            row_buf,
            "异常规则设置...",
            self._open_rules,
            font=ui_font,
            variant="secondary",
            padx=10,
            pady=3,
        ).pack(side="right")

        row_disk = tk.Frame(gen_body, bg=COLORS["surface"])
        row_disk.pack(fill="x")
        tk.Label(row_disk, text="单模式日志储存上限 (MB)", bg=COLORS["surface"], fg=COLORS["text_secondary"], font=ui_font).pack(side="left", padx=(0, 8))
        disk_wrap, _ = _make_input(row_disk, self.max_log_mb_var, font=mono_small, width=10)
        disk_wrap.pack(side="left")
        tk.Label(
            row_disk,
            text="默认 1024 MB (1 GB)，脚本压测 / 串口终端各自独立",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=ui_font,
        ).pack(side="left", padx=(8, 0))

        # --- Section 2: GitHub Profile Card ---
        gh_card = tk.Frame(self, bg=COLORS["surface"], highlightbackground=COLORS["border"], highlightthickness=1)
        gh_card.pack(fill="x", padx=14, pady=(0, 12))

        gh_hdr = tk.Frame(gh_card, bg=COLORS["surface_alt"])
        gh_hdr.pack(fill="x")
        tk.Label(gh_hdr, text="GITHUB", bg=COLORS["surface"], fg=COLORS["text_secondary"], font=micro_font, padx=6, pady=2).pack(side="left", padx=(10, 8), pady=7)
        tk.Label(gh_hdr, text="作者与 GitHub 主页", bg=COLORS["surface_alt"], fg=COLORS["text"], font=ui_bold).pack(side="left")

        tk.Frame(gh_card, height=1, bg=COLORS["border"]).pack(fill="x")

        gh_body = tk.Frame(gh_card, bg=COLORS["surface"])
        gh_body.pack(fill="x", padx=12, pady=12)

        # Icon + Info Row
        profile_row = tk.Frame(gh_body, bg=COLORS["surface"])
        profile_row.pack(fill="x", pady=(0, 10))

        icon_box = tk.Frame(profile_row, bg=COLORS["bg"], highlightbackground=COLORS["border"], highlightthickness=1, width=52, height=52)
        icon_box.pack(side="left", padx=(0, 12))
        icon_box.pack_propagate(False)

        if self._github_icon_img is not None:
            icon_lbl = tk.Label(icon_box, image=self._github_icon_img, bg=COLORS["bg"], cursor="hand2")
        else:
            icon_lbl = tk.Label(icon_box, text="GH", bg=COLORS["bg"], fg=COLORS["text"], font=("Consolas", 13, "bold"), cursor="hand2")
        icon_lbl.pack(expand=True, fill="both")
        icon_lbl.bind("<Button-1>", lambda _e: self._open_github())

        info_col = tk.Frame(profile_row, bg=COLORS["surface"])
        info_col.pack(side="left", fill="both", expand=True)

        title_line = tk.Frame(info_col, bg=COLORS["surface"])
        title_line.pack(fill="x")
        tk.Label(title_line, text="sekior11", bg=COLORS["surface"], fg=COLORS["text"], font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        tk.Label(title_line, text=f"·  StressTerm V{__version__}  ·  GitHub", bg=COLORS["surface"], fg=COLORS["text_muted"], font=ui_font).pack(side="left", padx=(6, 0))

        self.link_lbl = tk.Label(
            info_col,
            text=self.github_url_var.get(),
            bg=COLORS["surface"],
            fg=COLORS["accent"],
            font=("Consolas", 9, "underline"),
            cursor="hand2",
            anchor="w",
        )
        self.link_lbl.pack(fill="x", pady=(3, 0))
        self.link_lbl.bind("<Button-1>", lambda _e: self._open_github())
        self.link_lbl.bind("<Enter>", lambda _e: self.link_lbl.configure(fg=COLORS["accent_hover"]))
        self.link_lbl.bind("<Leave>", lambda _e: self.link_lbl.configure(fg=COLORS["accent"]))

        actions_col = tk.Frame(profile_row, bg=COLORS["surface"])
        actions_col.pack(side="right", padx=(8, 0))
        _make_button(actions_col, "访问主页", self._open_github, font=ui_bold, variant="primary", padx=10, pady=4).pack(side="top", fill="x", pady=(0, 5))
        self.copy_btn = _make_button(actions_col, "复制链接", self._copy_github, font=ui_font, variant="secondary", padx=10, pady=3)
        self.copy_btn.pack(side="top", fill="x")

        # Editable GitHub URL input
        url_row = tk.Frame(gh_body, bg=COLORS["surface"])
        url_row.pack(fill="x")
        tk.Label(url_row, text="GitHub 链接", bg=COLORS["surface"], fg=COLORS["text_muted"], font=ui_font).pack(side="left", padx=(0, 8))
        url_wrap, _ = _make_input(url_row, self.github_url_var, font=mono_small)
        url_wrap.pack(side="left", fill="x", expand=True)
        self.github_url_var.trace_add("write", lambda *_: self._sync_link_preview())

        # Bottom Save / Cancel Row
        btn_row = tk.Frame(self, bg=COLORS["ground"])
        btn_row.pack(fill="x", padx=14, pady=(2, 14))
        _make_button(btn_row, "保存设置", self._save, font=ui_bold, variant="primary", padx=14, pady=5).pack(side="right", padx=(6, 0))
        _make_button(btn_row, "取消", self.destroy, font=ui_font, variant="secondary", padx=12, pady=5).pack(side="right")

    def _sync_link_preview(self) -> None:
        self.link_lbl.configure(text=self.github_url_var.get().strip() or DEFAULT_GITHUB_URL)

    def _open_github(self) -> None:
        url = self.github_url_var.get().strip() or DEFAULT_GITHUB_URL
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        webbrowser.open(url)

    def _copy_github(self) -> None:
        url = self.github_url_var.get().strip() or DEFAULT_GITHUB_URL
        self.clipboard_clear()
        self.clipboard_append(url)
        self.copy_btn.configure(text="已复制")
        self.after(1500, lambda: self.copy_btn.winfo_exists() and self.copy_btn.configure(text="复制链接"))

    def _browse_serial_log_dir(self) -> None:
        chosen = filedialog.askdirectory(
            title="选择串口日志自动保存目录",
            initialdir=self.serial_log_dir_var.get().strip() or _app_base_dir(),
            parent=self,
        )
        if chosen:
            self.serial_log_dir_var.set(chosen)

    def _open_rules(self) -> None:
        self._on_open_anomaly_rules()

    def _save(self) -> None:
        try:
            raw_max_logs = int(self.max_logs_var.get().strip())
            if raw_max_logs < 0:
                raise ValueError
            max_logs = 0 if raw_max_logs == 0 else max(1000, raw_max_logs)
        except ValueError:
            messagebox.showerror("参数无效", "最大内存日志保留行数必须是 0（不限）或大于等于 1000 的整数。", parent=self)
            return
        try:
            max_log_mb = max(1, int(self.max_log_mb_var.get().strip()))
        except ValueError:
            messagebox.showerror("参数无效", "单模式日志储存上限 (MB) 必须是大于等于 1 的整数。", parent=self)
            return
        url = self.github_url_var.get().strip() or DEFAULT_GITHUB_URL
        self._on_save(self.auto_pause_var.get(), max_logs, url)
        if self._on_save_serial is not None:
            log_dir = self.serial_log_dir_var.get().strip() or DEFAULT_SERIAL_LOG_DIR
            self._on_save_serial(self.auto_save_serial_var.get(), log_dir)
        if self._on_save_log_limit is not None:
            self._on_save_log_limit(max_log_mb)
        self.destroy()


@dataclass
class ModeWorkspace:
    """Isolated runtime state and widget references for one terminal mode ('script' or 'serial')."""

    mode: str
    anomaly_detector: AnomalyDetector
    filter_config: FilterConfig
    watch_rules: list[WatchRule] = field(default_factory=list)
    log_entries: list[LogEntry] = field(default_factory=list)
    log_store: Optional[DiskLogStore] = None
    anomaly_entries: list[LogEntry] = field(default_factory=list)
    line_to_text_row: dict[int, int] = field(default_factory=dict)
    anomaly_line_map: dict[int, int] = field(default_factory=dict)
    next_line_no: int = 1
    visible_count: int = 0
    current_run_pct: float = 0.0
    overall_pct: float = 0.0
    progress_detail: str = ""
    autoscroll: bool = True
    pending_scroll_end: bool = False
    pending_trim_by_size: bool = False

    term_frame: Optional[tk.Frame] = None
    term_text: Optional[tk.Text] = None
    anom_frame: Optional[tk.Frame] = None
    anom_text: Optional[tk.Text] = None
    watch_frame: Optional[tk.Frame] = None
    watch_tree: Optional[ttk.Treeview] = None


class StressTerminalApp:
    """Main desktop stress-testing terminal application."""

    MAX_LOG_ENTRIES = 0  # 0 = 不限行数，按单模式储存大小上限（默认 1 GB）自动淘汰
    DEFAULT_MAX_LOG_MB = DEFAULT_MAX_LOG_MB

    def __init__(
        self,
        root: tk.Tk,
        initial_cmd: str = "",
        initial_cwd: str = "",
        autorun: bool = False,
        config_path: Optional[str] = DEFAULT_CONFIG_FILE,
        session_path: Optional[str] = DEFAULT_SESSION_FILE,
        session_dir: str = DEFAULT_SESSION_DIR,
        initial_mode: str = "",
        initial_port: str = "",
        serial_transport_factory: Optional[Callable[[], SerialTransport]] = None,
        serial_log_dir: Optional[str] = None,
        initial_theme: str = "",
    ) -> None:
        self.root = root
        self.config_path = config_path
        self.session_path = session_path
        startup_theme = self._resolve_startup_theme(initial_theme, config_path)
        apply_theme_palette(startup_theme)
        self.current_theme: str = startup_theme
        self.root.title(f"StressTerm V{__version__} · 自动化脚本与串口压测终端")
        self.root.geometry("1420x860")
        self.root.minsize(1040, 640)
        self.root.configure(bg=COLORS["ground"])
        _apply_cyberpunk_titlebar(self.root)

        ico_path = _resource_path(os.path.join("assets", "stressterm.ico"))
        if os.path.exists(ico_path):
            try:
                self.root.iconbitmap(ico_path)
            except Exception:
                pass

        self.mono_font = (self._pick_mono_font(), 10)
        self.mono_small = (self.mono_font[0], 9)
        self.ui_font = ("Microsoft YaHei UI", 9)
        self.ui_bold = ("Microsoft YaHei UI", 9, "bold")
        self.micro_font = ("Microsoft YaHei UI", 8, "bold")

        # Core state
        self.event_queue: queue.Queue[dict] = queue.Queue()
        self.active_mode: str = "script"  # "script" or "serial"
        self.max_log_size_mb: int = self.DEFAULT_MAX_LOG_MB
        logstore_root = os.path.abspath(session_dir)
        instance_tag = f"{os.getpid()}_{id(self)}"
        self._workspaces: dict[str, ModeWorkspace] = {
            "script": ModeWorkspace(
                mode="script",
                anomaly_detector=AnomalyDetector(),
                filter_config=FilterConfig(),
                log_store=DiskLogStore(
                    storage_dir=os.path.join(logstore_root, f"logstore_script_{instance_tag}"),
                    max_bytes=self.max_log_bytes,
                ),
                progress_detail="等待启动脚本",
            ),
            "serial": ModeWorkspace(
                mode="serial",
                anomaly_detector=AnomalyDetector(),
                filter_config=FilterConfig(),
                log_store=DiskLogStore(
                    storage_dir=os.path.join(logstore_root, f"logstore_serial_{instance_tag}"),
                    max_bytes=self.max_log_bytes,
                ),
                progress_detail="等待打开串口",
            ),
        }
        self._suppress_filter_trace = False

        self.runner = ProcessRunner(
            on_event=lambda ev: self._enqueue_mode_event("script", ev),
            session_dir=session_dir,
            max_stream_bytes=self.max_log_bytes,
        )
        self.serial_runner = SerialRunner(
            on_event=lambda ev: self._enqueue_mode_event("serial", ev),
            transport_factory=serial_transport_factory,
        )
        self.command_scheduler = CommandScheduler(
            send_callback=self._scheduler_send_payload,
            on_event=lambda ev: self._enqueue_mode_event("serial", ev),
            encoding_getter=lambda: self.serial_enc_var.get().lower(),
        )
        self.scheduled_commands: list[ScheduledCommand] = []

        # Script & Serial timing state
        self.run_start_monotonic: Optional[float] = None
        self.base_elapsed: float = 0.0
        self.last_elapsed: float = 0.0
        self.repeat_count: int = 1
        self.current_run_idx: int = 1
        self.run_status: str = "idle"  # idle, running, paused, done, error, stopped
        self.serial_connected_since: Optional[float] = None
        self.serial_last_elapsed: float = 0.0
        self._active_sched_source: str = ""  # "", "single", "multi"
        self._sched_target_total: int = 0
        self._sched_drawer_visible: bool = False
        self.serial_tx_history: list[str] = []
        self._tx_hist_idx: int = -1
        self._paused_runner_snapshot: Optional[dict] = None
        self._session_restored: bool = False
        self._drain_after_id: Optional[str] = None
        self._clock_after_id: Optional[str] = None
        self._restore_after_id: Optional[str] = None
        self._filter_after_id: Optional[str] = None
        self._pulse_phase: int = 0
        self._last_clock_state: Optional[tuple] = None
        self._last_prog_bar_state: Optional[tuple] = None
        self.cmd_history: list[str] = []
        self.auto_pause_on_exit: bool = True
        self.auto_save_serial_log: bool = True
        if serial_log_dir is not None:
            self.serial_log_dir: str = serial_log_dir
        elif config_path:
            self.serial_log_dir = os.path.join(os.path.dirname(os.path.abspath(config_path)), "serial_logs")
        else:
            self.serial_log_dir = ""
        self._serial_unsaved: bool = False
        self._serial_active_port: str = ""
        self._serial_active_baud: str = ""
        self.max_log_entries: int = self.MAX_LOG_ENTRIES
        self.github_url: str = DEFAULT_GITHUB_URL

        self._setup_ttk_style()
        self._build_ui()
        self._bind_shortcuts()

        # Load config if present, else add starter watches
        self._load_config_silent()
        self._refresh_serial_ports(keep_current=True)
        if initial_cmd:
            self.cmd_var.set(initial_cmd)
        if initial_cwd:
            self.cwd_var.set(initial_cwd)
        if initial_port:
            self.serial_port_var.set(initial_port)
        if initial_mode in ("script", "serial"):
            self._switch_mode(initial_mode)
        else:
            self._switch_mode(self.active_mode)

        # Start UI event loops
        self._drain_after_id = self.root.after(40, self._drain_events)
        self._clock_after_id = self.root.after(100, self._tick_status_clock)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")

        if autorun and self.active_mode == "script" and self.cmd_var.get().strip():
            self.root.after(200, self.start_run)
        elif self.session_path:
            self._restore_after_id = self.root.after(120, self._restore_session_on_startup)

    @staticmethod
    def _resolve_startup_theme(initial_theme: str, config_path: Optional[str]) -> str:
        if initial_theme:
            return resolve_theme_name(initial_theme)
        if config_path and os.path.exists(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("theme"):
                    return resolve_theme_name(str(data["theme"]))
            except Exception:
                pass
        return DEFAULT_THEME

    def _sync_theme_buttons(self) -> None:
        for tid, rb in getattr(self, "_theme_buttons", {}).items():
            if tid == self.current_theme:
                rb.configure(
                    bg=COLORS["surface"],
                    fg=COLORS["text"],
                    selectcolor=COLORS["surface"],
                    activebackground=COLORS["surface"],
                    activeforeground=COLORS["text"],
                )
            else:
                rb.configure(
                    bg=COLORS["seg_bg"],
                    fg=COLORS["text_muted"],
                    selectcolor=COLORS["surface"],
                    activebackground=COLORS["surface_hover"],
                    activeforeground=COLORS["text"],
                )

    def _reconfigure_workspace_tags(self) -> None:
        for ws in self._workspaces.values():
            if ws.term_text is not None:
                ws.term_text.tag_configure("ts", foreground=COLORS["term_muted"])
                ws.term_text.tag_configure("stdout", foreground=COLORS["term_fg"])
                ws.term_text.tag_configure("stderr", foreground=COLORS["term_stderr"])
                ws.term_text.tag_configure("system", foreground=COLORS["term_accent"])
                ws.term_text.tag_configure("tx", foreground=COLORS["term_tx"])
                ws.term_text.tag_configure("anomaly", foreground=COLORS["term_anom_fg"], background=COLORS["term_anom_bg"])
                ws.term_text.tag_configure("watch", foreground=COLORS["term_watch"])
                ws.term_text.tag_configure("flash_line", background=COLORS["term_flash"])
            if ws.anom_text is not None:
                ws.anom_text.tag_configure("anom_meta", foreground=COLORS["text_muted"])
                ws.anom_text.tag_configure("anom_rule", foreground=COLORS["red"], background=COLORS["red_bg"])
                ws.anom_text.tag_configure("anom_line", foreground=COLORS["anom_line"], lmargin2=14)
            if ws.watch_tree is not None:
                ws.watch_tree.tag_configure("alert", foreground=COLORS["red"], background=COLORS["red_bg"])
                ws.watch_tree.tag_configure("active", foreground=COLORS["green"])
        if hasattr(self, "sched_tree") and self.sched_tree is not None:
            self.sched_tree.tag_configure("disabled", foreground=COLORS["text_muted"])
            self.sched_tree.tag_configure("enabled", foreground=COLORS["text"])

    def switch_theme(self, theme_name: str, persist: bool = True) -> None:
        """Live-switch visual theme across all widgets without interrupting running tasks."""
        resolved = resolve_theme_name(theme_name)
        if resolved == self.current_theme:
            self.theme_var.set(resolved)
            self._sync_theme_buttons()
            return

        _, old_colors, new_colors = apply_theme_palette(resolved)
        self.current_theme = resolved
        self.theme_var.set(resolved)

        color_map: dict[str, str] = {}
        for key, old_hex in old_colors.items():
            if key in new_colors:
                color_map[old_hex.lower()] = new_colors[key]

        self._setup_ttk_style()
        self.root.configure(bg=COLORS["ground"])
        _apply_cyberpunk_titlebar(self.root)

        color_opts = (
            "bg",
            "fg",
            "activebackground",
            "activeforeground",
            "highlightbackground",
            "highlightcolor",
            "insertbackground",
            "selectbackground",
            "selectforeground",
            "selectcolor",
            "disabledforeground",
            "troughcolor",
        )

        def _retheme_widget(w: tk.Misc) -> None:
            variant = getattr(w, "_st_variant", None)
            if isinstance(w, tk.Button) and variant:
                bg, fg, hover_bg, press_bg, border_c = _BUTTON_PALETTES.get(variant, _BUTTON_PALETTES["secondary"])
                w._st_colors = [bg, hover_bg, press_bg, border_c]  # type: ignore[attr-defined]
                btn_state = str(w["state"])
                w.configure(
                    bg=bg if btn_state == "normal" else COLORS["surface_alt"],
                    fg=fg,
                    activebackground=press_bg,
                    activeforeground=fg,
                    disabledforeground=COLORS["text_muted"],
                    highlightbackground=border_c,
                )
            else:
                updates: dict[str, str] = {}
                for opt in color_opts:
                    try:
                        val = str(w.cget(opt)).lower()
                    except Exception:
                        continue
                    if val in color_map:
                        updates[opt] = color_map[val]
                if updates:
                    try:
                        w.configure(**updates)
                    except Exception:
                        pass
            for child in w.winfo_children():
                _retheme_widget(child)

        for child in self.root.winfo_children():
            _retheme_widget(child)
        self._reconfigure_workspace_tags()
        self._sync_theme_buttons()
        self._switch_mode(self.active_mode)
        self._redraw_progress_bar(force=True)

        if persist and self.config_path:
            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump(self._build_config_dict(), f, ensure_ascii=False, indent=2)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Per-Mode Workspace Accessors (Isolates Script vs Serial State)
    # ------------------------------------------------------------------ #
    def _ws(self, mode: Optional[str] = None) -> ModeWorkspace:
        return self._workspaces[mode or self.active_mode]

    def _enqueue_mode_event(self, mode: str, ev: dict) -> None:
        tagged = dict(ev)
        tagged.setdefault("mode", mode)
        self.event_queue.put(tagged)

    @property
    def anomaly_detector(self) -> AnomalyDetector:
        return self._ws().anomaly_detector

    @property
    def watch_rules(self) -> list[WatchRule]:
        return self._ws().watch_rules

    @watch_rules.setter
    def watch_rules(self, value: list[WatchRule]) -> None:
        self._ws().watch_rules = value

    @property
    def filter_config(self) -> FilterConfig:
        return self._ws().filter_config

    @property
    def max_log_bytes(self) -> int:
        return self.max_log_size_mb * 1024 * 1024

    @property
    def log_entries(self) -> list[LogEntry]:
        return self._ws().log_entries

    @log_entries.setter
    def log_entries(self, value: list[LogEntry]) -> None:
        self._ws().log_entries = value

    @property
    def anomaly_entries(self) -> list[LogEntry]:
        return self._ws().anomaly_entries

    @anomaly_entries.setter
    def anomaly_entries(self, value: list[LogEntry]) -> None:
        self._ws().anomaly_entries = value

    @property
    def line_to_text_row(self) -> dict[int, int]:
        return self._ws().line_to_text_row

    @property
    def anomaly_line_map(self) -> dict[int, int]:
        return self._ws().anomaly_line_map

    @property
    def next_line_no(self) -> int:
        return self._ws().next_line_no

    @next_line_no.setter
    def next_line_no(self, value: int) -> None:
        self._ws().next_line_no = value

    @property
    def visible_count(self) -> int:
        return self._ws().visible_count

    @visible_count.setter
    def visible_count(self, value: int) -> None:
        self._ws().visible_count = value

    @property
    def current_run_pct(self) -> float:
        return self._ws().current_run_pct

    @current_run_pct.setter
    def current_run_pct(self, value: float) -> None:
        self._ws().current_run_pct = value

    @property
    def overall_pct(self) -> float:
        return self._ws().overall_pct

    @overall_pct.setter
    def overall_pct(self, value: float) -> None:
        self._ws().overall_pct = value

    @property
    def progress_detail(self) -> str:
        return self._ws().progress_detail

    @progress_detail.setter
    def progress_detail(self, value: str) -> None:
        self._ws().progress_detail = value

    @property
    def serial_status_detail(self) -> str:
        return self._workspaces["serial"].progress_detail

    @serial_status_detail.setter
    def serial_status_detail(self, value: str) -> None:
        self._workspaces["serial"].progress_detail = value

    @property
    def term_text(self) -> tk.Text:
        assert self._ws().term_text is not None
        return self._ws().term_text

    @property
    def anom_text(self) -> tk.Text:
        assert self._ws().anom_text is not None
        return self._ws().anom_text

    @property
    def watch_tree(self) -> ttk.Treeview:
        assert self._ws().watch_tree is not None
        return self._ws().watch_tree

    def _pick_mono_font(self) -> str:
        try:
            import tkinter.font as tkfont
            fams = set(tkfont.families())
            for candidate in ("JetBrains Mono", "Cascadia Mono", "Consolas"):
                if candidate in fams:
                    return candidate
        except Exception:
            pass
        return "Consolas"

    def _setup_ttk_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        # Dark dropdown listbox for Combobox
        self.root.option_add("*TCombobox*Listbox.background", COLORS["surface"])
        self.root.option_add("*TCombobox*Listbox.foreground", COLORS["text"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", COLORS["accent"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", COLORS["accent_fg"])

        style.configure(
            "Dark.TCombobox",
            fieldbackground=COLORS["input_bg"],
            background=COLORS["surface_alt"],
            foreground=COLORS["text"],
            arrowcolor=COLORS["text_secondary"],
            bordercolor=COLORS["border_strong"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
            padding=(8, 4),
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", COLORS["input_bg"]), ("focus", COLORS["surface"])],
            bordercolor=[("focus", COLORS["accent"])],
        )

        style.configure(
            "Treeview",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            fieldbackground=COLORS["surface"],
            borderwidth=0,
            relief="flat",
            rowheight=28,
            font=self.mono_small,
        )
        style.configure(
            "Treeview.Heading",
            background=COLORS["surface_alt"],
            foreground=COLORS["text_secondary"],
            relief="flat",
            borderwidth=0,
            font=self.ui_bold,
        )
        style.map(
            "Treeview.Heading",
            background=[("active", COLORS["surface_hover"])],
        )
        style.map(
            "Treeview",
            background=[("selected", COLORS["select_bg"])],
            foreground=[("selected", COLORS["text"])],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=COLORS["border_strong"],
            troughcolor=COLORS["surface_alt"],
            bordercolor=COLORS["surface_alt"],
            arrowcolor=COLORS["text_muted"],
            relief="flat",
            width=9,
        )
        style.map(
            "Dark.Vertical.TScrollbar",
            background=[("active", COLORS["text_muted"])],
        )
        style.configure(
            "Dark.Horizontal.TScrollbar",
            background=COLORS["border_strong"],
            troughcolor=COLORS["surface_alt"],
            bordercolor=COLORS["surface_alt"],
            arrowcolor=COLORS["text_muted"],
            relief="flat",
            width=9,
        )
        style.map(
            "Dark.Horizontal.TScrollbar",
            background=[("active", COLORS["text_muted"])],
        )
        style.configure(
            "Term.Vertical.TScrollbar",
            background=COLORS["term_chrome"],
            troughcolor=COLORS["term_bg"],
            bordercolor=COLORS["term_bg"],
            arrowcolor=COLORS["term_muted"],
            relief="flat",
            width=9,
        )
        style.map(
            "Term.Vertical.TScrollbar",
            background=[("active", COLORS["term_muted"])],
        )
        style.configure(
            "Term.Horizontal.TScrollbar",
            background=COLORS["term_chrome"],
            troughcolor=COLORS["term_bg"],
            bordercolor=COLORS["term_bg"],
            arrowcolor=COLORS["term_muted"],
            relief="flat",
            width=9,
        )
        style.map(
            "Term.Horizontal.TScrollbar",
            background=[("active", COLORS["term_muted"])],
        )

    def _build_ui(self) -> None:
        # 1. Unified Command & Serial Header Card (Surfaces over Borders: floating white plane)
        header_card = tk.Frame(
            self.root,
            bg=COLORS["surface"],
            highlightthickness=0,
        )
        header_card.pack(fill="x", padx=14, pady=(12, 10))

        # Top Mode Bar (Clean Apple Studio Toolbar)
        mode_bar = tk.Frame(header_card, bg=COLORS["surface"])
        mode_bar.pack(fill="x", pady=(4, 2))

        tk.Label(
            mode_bar,
            text="StressTerm",
            bg=COLORS["surface"],
            fg=COLORS["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left", padx=(14, 4), pady=6)

        tk.Label(
            mode_bar,
            text=f"v{__version__}",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(0, 14), pady=6)

        self.mode_var = tk.StringVar(value="script")
        self._mode_buttons: dict[str, tk.Radiobutton] = {}
        mode_seg = tk.Frame(mode_bar, bg=COLORS["seg_bg"], padx=2, pady=2)
        mode_seg.pack(side="left", padx=(0, 10), pady=5)

        for label, val in [("脚本压测", "script"), ("串口终端", "serial")]:
            rb = tk.Radiobutton(
                mode_seg,
                text=label,
                variable=self.mode_var,
                value=val,
                command=lambda v=val: self._switch_mode(v),
                bg=COLORS["seg_bg"],
                fg=COLORS["text_muted"],
                selectcolor=COLORS["surface"],
                activebackground=COLORS["surface_hover"],
                activeforeground=COLORS["text"],
                indicatoron=False,
                relief="flat",
                bd=0,
                padx=14,
                pady=3,
                font=self.ui_bold,
                cursor="hand2",
            )
            rb.pack(side="left", padx=1)
            self._mode_buttons[val] = rb

        self.bg_mode_badge_lbl = tk.Label(
            mode_bar,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["green"],
            font=self.ui_font,
        )
        self.bg_mode_badge_lbl.pack(side="left", padx=6)

        _make_button(mode_bar, "设置", self._open_settings, font=self.ui_font, variant="secondary", padx=11, pady=3).pack(side="right", padx=(6, 14), pady=5)
        _make_button(mode_bar, "导出报告", self._export_report, font=self.ui_font, variant="ghost", padx=10, pady=3).pack(side="right", padx=(4, 0), pady=5)
        _make_button(mode_bar, "保存配置", self._save_config_dialog, font=self.ui_font, variant="ghost", padx=10, pady=3).pack(side="right", pady=5)

        # Live Theme Switcher (Apple / Claude / Obsidian)
        self.theme_var = tk.StringVar(value=self.current_theme)
        self._theme_buttons: dict[str, tk.Radiobutton] = {}
        theme_seg = tk.Frame(mode_bar, bg=COLORS["seg_bg"], padx=2, pady=2)
        theme_seg.pack(side="right", padx=(6, 12), pady=5)
        for tid in THEME_ORDER:
            trb = tk.Radiobutton(
                theme_seg,
                text=THEME_LABELS[tid],
                variable=self.theme_var,
                value=tid,
                command=lambda t=tid: self.switch_theme(t),
                bg=COLORS["seg_bg"],
                fg=COLORS["text_muted"],
                selectcolor=COLORS["surface"],
                activebackground=COLORS["surface_hover"],
                activeforeground=COLORS["text"],
                indicatoron=False,
                relief="flat",
                bd=0,
                padx=9,
                pady=2,
                font=("Microsoft YaHei UI", 8, "bold"),
                cursor="hand2",
            )
            trb.pack(side="left", padx=1)
            self._theme_buttons[tid] = trb
        self._sync_theme_buttons()

        tk.Frame(header_card, height=1, bg=COLORS["border"]).pack(fill="x")

        self.header_body = tk.Frame(header_card, bg=COLORS["surface"])
        self.header_body.pack(fill="x")

        # --- Header Mode A: Script Stress-Testing ---
        self.script_header_frame = tk.Frame(self.header_body, bg=COLORS["surface"])

        row1 = tk.Frame(self.script_header_frame, bg=COLORS["surface"])
        row1.pack(fill="x", padx=12, pady=(8, 6))

        tk.Label(
            row1,
            text="命令",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.ui_bold,
            width=4,
            anchor="w",
        ).pack(side="left", padx=(2, 6))

        self.cmd_var = tk.StringVar(value="python demo_stress_test.py")
        self.cmd_combo = ttk.Combobox(
            row1,
            textvariable=self.cmd_var,
            font=self.mono_font,
            style="Dark.TCombobox",
        )
        self.cmd_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.cmd_combo.bind("<Return>", lambda _e: self._on_run_or_resume_clicked())

        _make_button(row1, "浏览脚本", self._browse_script, font=self.ui_font, variant="secondary").pack(side="left", padx=(0, 10))

        tk.Label(row1, text="循环轮次", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 5))
        self.repeat_var = tk.StringVar(value="1")
        spin_wrap = tk.Frame(row1, bg=COLORS["input_bg"], highlightbackground=COLORS["border"], highlightthickness=1)
        spin_wrap.pack(side="left", padx=(0, 12))
        rep_spin = tk.Spinbox(
            spin_wrap,
            from_=1,
            to=99999,
            textvariable=self.repeat_var,
            width=5,
            bg=COLORS["input_bg"],
            fg=COLORS["text"],
            buttonbackground=COLORS["surface_alt"],
            insertbackground=COLORS["accent"],
            relief="flat",
            bd=0,
            font=self.mono_small,
        )
        rep_spin.pack(padx=4, pady=3)
        rep_spin.bind("<FocusIn>", lambda _e: spin_wrap.configure(highlightbackground=COLORS["accent"]))
        rep_spin.bind("<FocusOut>", lambda _e: spin_wrap.configure(highlightbackground=COLORS["border"]))

        self.btn_run = _make_button(
            row1,
            "▶ 运行 (F5)",
            self._on_run_or_resume_clicked,
            font=self.ui_bold,
            variant="primary",
            padx=14,
            pady=5,
        )
        self.btn_run.pack(side="left", padx=(0, 6))

        self.btn_pause = _make_button(
            row1,
            "⏸ 暂停",
            self.pause_run,
            font=self.ui_bold,
            variant="warning",
            padx=12,
            pady=5,
            state="disabled",
        )
        self.btn_pause.pack(side="left", padx=(0, 6))

        self.btn_stop = _make_button(
            row1,
            "⏹ 停止",
            self.stop_run,
            font=self.ui_bold,
            variant="danger",
            padx=12,
            pady=5,
            state="disabled",
        )
        self.btn_stop.pack(side="left")

        tk.Frame(self.script_header_frame, height=1, bg=COLORS["border"]).pack(fill="x", padx=12)

        row2 = tk.Frame(self.script_header_frame, bg=COLORS["surface"])
        row2.pack(fill="x", padx=12, pady=(6, 9))

        tk.Label(
            row2,
            text="目录",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.ui_bold,
            width=4,
            anchor="w",
        ).pack(side="left", padx=(2, 6))

        self.cwd_var = tk.StringVar(value=os.getcwd())
        cwd_wrap, _ = _make_input(row2, self.cwd_var, font=self.mono_small)
        cwd_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6))

        _make_button(row2, "选择目录", self._browse_cwd, font=self.ui_font, variant="secondary", padx=10, pady=3).pack(side="left")

        # --- Header Mode B: Serial Port Terminal ---
        self.serial_header_frame = tk.Frame(self.header_body, bg=COLORS["surface"])

        s_row1 = tk.Frame(self.serial_header_frame, bg=COLORS["surface"])
        s_row1.pack(fill="x", padx=12, pady=(8, 6))

        tk.Label(
            s_row1,
            text="串口",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.ui_bold,
            width=4,
            anchor="w",
        ).pack(side="left", padx=(2, 6))

        self.serial_port_var = tk.StringVar()
        self.serial_port_combo = ttk.Combobox(
            s_row1,
            textvariable=self.serial_port_var,
            font=self.mono_small,
            style="Dark.TCombobox",
            width=36,
        )
        self.serial_port_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))

        _make_button(
            s_row1,
            "刷新串口",
            lambda: self._refresh_serial_ports(keep_current=True),
            font=self.ui_font,
            variant="secondary",
            padx=9,
            pady=3,
        ).pack(side="left", padx=(0, 12))

        tk.Label(s_row1, text="波特率", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 6))
        self.serial_baud_var = tk.StringVar(value="115200")
        self.serial_baud_combo = ttk.Combobox(
            s_row1,
            textvariable=self.serial_baud_var,
            values=COMMON_BAUDRATES,
            font=self.mono_small,
            style="Dark.TCombobox",
            width=10,
        )
        self.serial_baud_combo.pack(side="left", padx=(0, 12))

        self.btn_serial_connect = _make_button(
            s_row1,
            "▶ 打开串口 (F5)",
            self.toggle_serial_connection,
            font=self.ui_bold,
            variant="primary",
            padx=14,
            pady=5,
        )
        self.btn_serial_connect.pack(side="left", padx=(0, 6))

        self.btn_serial_pause = _make_button(
            s_row1,
            "⏸ 暂停显示",
            self._toggle_serial_display_pause,
            font=self.ui_bold,
            variant="warning",
            padx=12,
            pady=5,
            state="disabled",
        )
        self.btn_serial_pause.pack(side="left")

        tk.Frame(self.serial_header_frame, height=1, bg=COLORS["border"]).pack(fill="x", padx=12)

        s_row2 = tk.Frame(self.serial_header_frame, bg=COLORS["surface"])
        s_row2.pack(fill="x", padx=12, pady=(6, 9))

        tk.Label(
            s_row2,
            text="PARAM",
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            font=self.micro_font,
            padx=6,
            pady=2,
        ).pack(side="left", padx=(0, 8))

        tk.Label(s_row2, text="数据位", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_bytesize_var = tk.StringVar(value="8")
        ttk.Combobox(
            s_row2,
            textvariable=self.serial_bytesize_var,
            values=["8", "7", "6", "5"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=3,
        ).pack(side="left", padx=(0, 8))

        tk.Label(s_row2, text="校验", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_parity_var = tk.StringVar(value="None")
        ttk.Combobox(
            s_row2,
            textvariable=self.serial_parity_var,
            values=["None", "Odd", "Even", "Mark", "Space"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=6,
        ).pack(side="left", padx=(0, 8))

        tk.Label(s_row2, text="停止位", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_stopbits_var = tk.StringVar(value="1")
        ttk.Combobox(
            s_row2,
            textvariable=self.serial_stopbits_var,
            values=["1", "1.5", "2"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=4,
        ).pack(side="left", padx=(0, 8))

        tk.Label(s_row2, text="流控", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_flow_var = tk.StringVar(value="None")
        ttk.Combobox(
            s_row2,
            textvariable=self.serial_flow_var,
            values=["None", "RTS/CTS", "XON/XOFF"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=8,
        ).pack(side="left", padx=(0, 10))

        tk.Frame(s_row2, width=1, height=18, bg=COLORS["border"]).pack(side="left", padx=(0, 10))

        tk.Label(s_row2, text="编码", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_enc_var = tk.StringVar(value="UTF-8")
        enc_cb = ttk.Combobox(
            s_row2,
            textvariable=self.serial_enc_var,
            values=["UTF-8", "GBK", "ASCII"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=6,
        )
        enc_cb.pack(side="left", padx=(0, 8))
        enc_cb.bind("<<ComboboxSelected>>", lambda _e: self._sync_serial_live_options())

        self.serial_hex_display_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            s_row2,
            text="HEX显示",
            variable=self.serial_hex_display_var,
            command=self._sync_serial_live_options,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=3)

        self.serial_show_tx_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            s_row2,
            text="显示发送",
            variable=self.serial_show_tx_var,
            command=self._sync_serial_live_options,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=(3, 8))

        tk.Frame(s_row2, width=1, height=18, bg=COLORS["border"]).pack(side="left", padx=(0, 8))

        self.serial_dtr_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            s_row2,
            text="DTR",
            variable=self.serial_dtr_var,
            command=self._on_serial_dtr_changed,
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=2)

        self.serial_rts_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            s_row2,
            text="RTS",
            variable=self.serial_rts_var,
            command=self._on_serial_rts_changed,
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=2)

        # 2. Main Split Workspace (equal 10px outer edges)
        main_pane = tk.PanedWindow(
            self.root,
            orient="horizontal",
            bg=COLORS["ground"],
            sashwidth=10,
            sashrelief="flat",
            bd=0,
        )
        main_pane.pack(fill="both", expand=True, padx=14, pady=(0, 14))

        left_container = tk.Frame(main_pane, bg=COLORS["surface"], highlightthickness=0)
        right_container = tk.Frame(main_pane, bg=COLORS["ground"])
        main_pane.add(left_container, stretch="always", minsize=520)
        main_pane.add(right_container, stretch="never", minsize=450, width=500)

        self._build_left_terminal(left_container)
        self._build_right_panel(right_container)

    def _build_left_terminal(self, parent: tk.Frame) -> None:
        # Filter Bar Row 1: Include / Exclude / Regex / Case
        filter_bar = tk.Frame(parent, bg=COLORS["surface_alt"])
        filter_bar.pack(fill="x")

        tk.Label(filter_bar, text="包含", bg=COLORS["surface_alt"], fg=COLORS["text_secondary"], font=self.ui_bold).pack(side="left", padx=(10, 6), pady=7)
        self.filter_inc_var = tk.StringVar()
        self.filter_inc_var.trace_add("write", lambda *_: self._schedule_refilter())
        inc_wrap, self.filter_inc_entry = _make_input(
            filter_bar,
            self.filter_inc_var,
            font=self.mono_small,
            width=18,
            placeholder="包含词条 / 正则...",
        )
        inc_wrap.pack(side="left", fill="x", expand=True, padx=(0, 10), pady=6)

        tk.Label(filter_bar, text="排除", bg=COLORS["surface_alt"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 6), pady=7)
        self.filter_exc_var = tk.StringVar()
        self.filter_exc_var.trace_add("write", lambda *_: self._schedule_refilter())
        exc_wrap, _ = _make_input(
            filter_bar,
            self.filter_exc_var,
            font=self.mono_small,
            width=15,
            placeholder="排除如 DEBUG / 心跳...",
        )
        exc_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=6)

        self.filter_regex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            filter_bar,
            text="正则",
            variable=self.filter_regex_var,
            command=self._apply_filter_now,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface_alt"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=4)

        self.filter_icase_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            filter_bar,
            text="忽略大小写",
            variable=self.filter_icase_var,
            command=self._apply_filter_now,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_muted"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface_alt"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
            cursor="hand2",
        ).pack(side="left", padx=(2, 10))

        tk.Frame(parent, height=1, bg=COLORS["border"]).pack(fill="x")

        # Filter Bar Row 2: View Segments + Line Counter + Auto-scroll + Clear
        filter_bar2 = tk.Frame(parent, bg=COLORS["surface"])
        filter_bar2.pack(fill="x", pady=(0, 0))

        self.quick_mode_var = tk.StringVar(value="all")
        self._quick_mode_buttons: dict[str, tk.Radiobutton] = {}
        seg_wrap = tk.Frame(filter_bar2, bg=COLORS["seg_bg"], padx=2, pady=2)
        seg_wrap.pack(side="left", padx=(12, 6), pady=6)

        for label, val in [("全部日志", "all"), ("仅看异常", "anomaly"), ("仅看监控", "watch")]:
            rb = tk.Radiobutton(
                seg_wrap,
                text=label,
                variable=self.quick_mode_var,
                value=val,
                command=self._on_quick_mode_changed,
                bg=COLORS["seg_bg"],
                fg=COLORS["text_muted"],
                selectcolor=COLORS["surface"],
                activebackground=COLORS["surface_hover"],
                activeforeground=COLORS["text"],
                indicatoron=False,
                relief="flat",
                bd=0,
                padx=10,
                pady=2,
                font=self.ui_font,
                cursor="hand2",
            )
            rb.pack(side="left", padx=1)
            self._quick_mode_buttons[val] = rb
        self._sync_quick_mode_styles()

        self.filter_err_lbl = tk.Label(filter_bar2, text="", bg=COLORS["surface"], fg=COLORS["red"], font=self.ui_font)
        self.filter_err_lbl.pack(side="left", padx=6)

        _make_button(filter_bar2, "清空", self.clear_logs, font=self.ui_font, variant="ghost", padx=9, pady=2).pack(side="right", padx=(4, 10), pady=5)

        self.autoscroll_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            filter_bar2,
            text="自动滚屏",
            variable=self.autoscroll_var,
            command=self._on_autoscroll_toggled,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
        ).pack(side="right", padx=6)

        self.line_count_lbl = tk.Label(
            filter_bar2,
            text="0 / 0 行",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.mono_small,
        )
        self.line_count_lbl.pack(side="right", padx=(2, 6))

        self.log_size_lbl = tk.Label(
            filter_bar2,
            text=f"0 B / {_format_bytes(self.max_log_bytes)}",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.mono_small,
        )
        self.log_size_lbl.pack(side="right", padx=(4, 6))

        tk.Frame(parent, height=1, bg=COLORS["border"]).pack(fill="x")

        # Interactive Bottom Dock (swaps between STDIN and Serial TX + Timed Sender)
        self.bottom_dock = tk.Frame(parent, bg=COLORS["surface_alt"])
        self.bottom_dock.pack(fill="x", side="bottom")
        tk.Frame(parent, height=1, bg=COLORS["border"]).pack(fill="x", side="bottom")

        # Dock A: Script STDIN bar
        self.stdin_dock = tk.Frame(self.bottom_dock, bg=COLORS["surface_alt"])
        tk.Label(self.stdin_dock, text="STDIN ›", bg=COLORS["surface_alt"], fg=COLORS["accent"], font=self.micro_font).pack(side="left", padx=(10, 6), pady=7)
        self.stdin_var = tk.StringVar()
        stdin_wrap, stdin_entry = _make_input(
            self.stdin_dock,
            self.stdin_var,
            font=self.mono_small,
            placeholder="向运行中的脚本发送标准输入（回车发送）...",
        )
        stdin_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6), pady=6)
        stdin_entry.bind("<Return>", lambda _e: self._send_stdin())
        _make_button(self.stdin_dock, "发送", self._send_stdin, font=self.ui_font, variant="secondary", padx=12, pady=3).pack(side="left", padx=(0, 10), pady=6)

        # Dock B: Serial TX & Scheduled Command Sender
        self.serial_dock = tk.Frame(self.bottom_dock, bg=COLORS["surface_alt"])

        # Collapsible Multi-Command Scheduler Drawer (packed above TX row when expanded)
        self.sched_drawer = tk.Frame(self.serial_dock, bg=COLORS["surface"])
        self._build_sched_drawer(self.sched_drawer)

        tx_row1 = tk.Frame(self.serial_dock, bg=COLORS["surface_alt"])
        tx_row1.pack(fill="x")

        tk.Label(tx_row1, text="TX ›", bg=COLORS["surface_alt"], fg=COLORS["tx"], font=self.micro_font).pack(side="left", padx=(10, 6), pady=7)
        self.serial_tx_var = tk.StringVar()
        tx_wrap, self.serial_tx_entry = _make_input(
            tx_row1,
            self.serial_tx_var,
            font=self.mono_small,
            placeholder="输入串口指令 (ASCII 或 HEX 如 AA 55 01，↑↓ 切换历史)...",
        )
        tx_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6), pady=6)
        self.serial_tx_entry.bind("<Return>", lambda _e: self._send_serial_manual())
        self.serial_tx_entry.bind("<Up>", lambda _e: self._cycle_tx_history(-1))
        self.serial_tx_entry.bind("<Down>", lambda _e: self._cycle_tx_history(1))

        self.serial_tx_hex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            tx_row1,
            text="HEX发送",
            variable=self.serial_tx_hex_var,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface_alt"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
        ).pack(side="left", padx=(0, 4))

        self.serial_ending_var = tk.StringVar(value="\\r\\n")
        ttk.Combobox(
            tx_row1,
            textvariable=self.serial_ending_var,
            values=["\\r\\n", "\\n", "\\r", "无"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=5,
        ).pack(side="left", padx=(0, 6))

        self.btn_serial_send = _make_button(
            tx_row1,
            "发送",
            self._send_serial_manual,
            font=self.ui_bold,
            variant="primary",
            padx=12,
            pady=3,
        )
        self.btn_serial_send.pack(side="left", padx=(0, 10), pady=6)

        # Quick Single-Command Periodic Send Controls
        tx_row2 = tk.Frame(self.serial_dock, bg=COLORS["surface"])
        tx_row2.pack(fill="x")
        tk.Frame(tx_row2, height=1, bg=COLORS["border"]).pack(fill="x")

        tx_row2_inner = tk.Frame(tx_row2, bg=COLORS["surface"])
        tx_row2_inner.pack(fill="x", padx=10, pady=5)

        self.btn_single_timer = _make_button(
            tx_row2_inner,
            "⏱ 定时发送",
            self._toggle_single_timer,
            font=self.ui_bold,
            variant="secondary",
            padx=9,
            pady=2,
        )
        self.btn_single_timer.pack(side="left", padx=(0, 8))

        tk.Label(tx_row2_inner, text="间隔(ms)", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_timer_ms_var = tk.StringVar(value="1000")
        ms_wrap, _ = _make_input(tx_row2_inner, self.serial_timer_ms_var, font=self.mono_small, width=7)
        ms_wrap.pack(side="left", padx=(0, 8))

        tk.Label(tx_row2_inner, text="次数(0=无限)", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.serial_timer_count_var = tk.StringVar(value="0")
        cnt_wrap, _ = _make_input(tx_row2_inner, self.serial_timer_count_var, font=self.mono_small, width=5)
        cnt_wrap.pack(side="left", padx=(0, 10))

        self.btn_toggle_sched_drawer = _make_button(
            tx_row2_inner,
            "▴ 多指令定时 (0)",
            self._toggle_sched_drawer,
            font=self.ui_font,
            variant="ghost",
            padx=9,
            pady=2,
        )
        self.btn_toggle_sched_drawer.pack(side="left")

        self.serial_stats_lbl = tk.Label(
            tx_row2_inner,
            text="RX: 0 B | TX: 0 B | 定时: 待机",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=self.mono_small,
            anchor="e",
        )
        self.serial_stats_lbl.pack(side="right")

        # Right-click context menu on terminal
        self.term_menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=COLORS["surface_alt"],
            fg=COLORS["text"],
            activebackground=COLORS["accent"],
            activeforeground=COLORS["accent_fg"],
            bd=0,
        )
        self.term_menu.add_command(label="复制选中文本", command=self._copy_terminal_selection)
        self.term_menu.add_separator()
        self.term_menu.add_command(label="以此词条过滤 (包含)", command=lambda: self._use_selection_as_filter(exclude=False))
        self.term_menu.add_command(label="以此词条过滤 (排除)", command=lambda: self._use_selection_as_filter(exclude=True))
        self.term_menu.add_command(label="添加到词条监控", command=self._use_selection_as_watch)

        # Isolated Terminal Output Widgets per Mode ('script' and 'serial') — Obsidian Console Stage
        self._term_host = tk.Frame(parent, bg=COLORS["term_bg"])
        self._term_host.pack(fill="both", expand=True)

        for mode_key in ("script", "serial"):
            ws = self._workspaces[mode_key]
            t_frame = tk.Frame(self._term_host, bg=COLORS["term_bg"])
            t_widget = tk.Text(
                t_frame,
                bg=COLORS["term_bg"],
                fg=COLORS["term_fg"],
                insertbackground=COLORS["term_accent"],
                selectbackground=COLORS["term_select"],
                selectforeground=COLORS["term_fg"],
                font=self.mono_font,
                wrap="none",
                undo=False,
                bd=0,
                padx=16,
                pady=14,
                spacing1=2,
                spacing3=3,
                state="disabled",
            )
            v_scroll = ttk.Scrollbar(t_frame, orient="vertical", command=t_widget.yview, style="Term.Vertical.TScrollbar")
            h_scroll = ttk.Scrollbar(t_frame, orient="horizontal", command=t_widget.xview, style="Term.Horizontal.TScrollbar")
            t_widget.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)

            v_scroll.pack(side="right", fill="y")
            h_scroll.pack(side="bottom", fill="x")
            t_widget.pack(side="left", fill="both", expand=True)

            t_widget.tag_configure("ts", foreground=COLORS["term_muted"])
            t_widget.tag_configure("stdout", foreground=COLORS["term_fg"])
            t_widget.tag_configure("stderr", foreground=COLORS["term_stderr"])
            t_widget.tag_configure("system", foreground=COLORS["term_accent"])
            t_widget.tag_configure("tx", foreground=COLORS["term_tx"])
            t_widget.tag_configure("anomaly", foreground=COLORS["term_anom_fg"], background=COLORS["term_anom_bg"])
            t_widget.tag_configure("watch", foreground=COLORS["term_watch"])
            t_widget.tag_configure("flash_line", background=COLORS["term_flash"])
            t_widget.bind("<Button-3>", self._show_term_menu)

            ws.term_frame = t_frame
            ws.term_text = t_widget

    def _build_right_panel(self, parent: tk.Frame) -> None:
        # --- Panel C: Bottom-Right Real-time Runtime & Progress Card (pack FIRST with side=bottom so always visible!) ---
        status_card = tk.Frame(parent, bg=COLORS["surface"], highlightthickness=0)
        status_card.pack(fill="x", side="bottom", pady=(10, 0))

        top_status_row = tk.Frame(status_card, bg=COLORS["surface"])
        top_status_row.pack(fill="x", padx=16, pady=(14, 8))

        left_stat = tk.Frame(top_status_row, bg=COLORS["surface"])
        left_stat.pack(side="left", fill="y")
        tk.Label(left_stat, text="运行时长", bg=COLORS["surface"], fg=COLORS["text_muted"], font=("Microsoft YaHei UI", 8), anchor="w").pack(anchor="w")
        self.status_badge_lbl = tk.Label(
            left_stat,
            text="● 空闲就绪",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self.ui_bold,
            anchor="w",
        )
        self.status_badge_lbl.pack(anchor="w", pady=(3, 0))

        self.timer_lbl = tk.Label(
            top_status_row,
            text="00:00:00.0",
            bg=COLORS["surface"],
            fg=COLORS["text"],
            font=(self.mono_font[0], 22, "bold"),
        )
        self.timer_lbl.pack(side="right")

        prog_row = tk.Frame(status_card, bg=COLORS["surface"])
        prog_row.pack(fill="x", padx=16, pady=(2, 8))

        self.prog_pct_lbl = tk.Label(
            prog_row,
            text="0.0%",
            width=6,
            anchor="e",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=(self.mono_font[0], 10, "bold"),
        )
        self.prog_pct_lbl.pack(side="right", padx=(10, 0))

        self.prog_canvas = tk.Canvas(
            prog_row,
            height=8,
            bg=COLORS["surface"],
            highlightthickness=0,
            bd=0,
        )
        self.prog_canvas.pack(side="left", fill="x", expand=True)
        self.prog_canvas.bind("<Configure>", lambda _e: self._redraw_progress_bar())

        bottom_meta = tk.Frame(status_card, bg=COLORS["surface"])
        bottom_meta.pack(fill="x", padx=14, pady=(0, 12))

        self.prog_detail_lbl = tk.Label(
            bottom_meta,
            text="等待启动脚本",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        self.prog_detail_lbl.pack(side="left", fill="x", expand=True)

        self.eta_lbl = tk.Label(
            bottom_meta,
            text="ETA --:--:--",
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            font=self.mono_small,
            anchor="e",
        )
        self.eta_lbl.pack(side="right")

        # Vertical split above status_card for Anomalies + Watch Monitors
        right_split = tk.PanedWindow(
            parent,
            orient="vertical",
            bg=COLORS["ground"],
            sashwidth=10,
            sashrelief="flat",
            bd=0,
        )
        right_split.pack(fill="both", expand=True)

        # --- Panel A: Anomaly Pin Area ---
        anomaly_card = tk.Frame(right_split, bg=COLORS["surface"], highlightthickness=0)
        right_split.add(anomaly_card, stretch="always", minsize=140, height=230)

        anom_hdr = tk.Frame(anomaly_card, bg=COLORS["surface"])
        anom_hdr.pack(fill="x", pady=(4, 2))
        tk.Label(anom_hdr, text="●", bg=COLORS["surface"], fg=COLORS["red"], font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(14, 6), pady=6)
        self.anom_title_lbl = tk.Label(
            anom_hdr,
            text="异常自动保留 (0)",
            bg=COLORS["surface"],
            fg=COLORS["text"],
            font=self.ui_bold,
        )
        self.anom_title_lbl.pack(side="left")

        _make_button(anom_hdr, "清空", self._clear_anomalies, font=self.ui_font, variant="ghost", padx=8, pady=2).pack(side="right", padx=(4, 10), pady=5)
        _make_button(anom_hdr, "规则设置", self._open_anomaly_rules, font=self.ui_font, variant="secondary", padx=9, pady=2).pack(side="right", pady=5)

        tk.Frame(anomaly_card, height=1, bg=COLORS["border"]).pack(fill="x")

        anom_body = tk.Frame(anomaly_card, bg=COLORS["bg"])
        anom_body.pack(fill="both", expand=True)

        for mode_key in ("script", "serial"):
            ws = self._workspaces[mode_key]
            a_frame = tk.Frame(anom_body, bg=COLORS["bg"])
            a_text = tk.Text(
                a_frame,
                bg=COLORS["bg"],
                fg=COLORS["text"],
                selectbackground=COLORS["select_bg"],
                selectforeground=COLORS["text"],
                font=self.mono_small,
                wrap="word",
                height=6,
                bd=0,
                padx=14,
                pady=8,
                spacing1=3,
                spacing3=4,
                state="disabled",
                cursor="hand2",
            )
            a_scroll = ttk.Scrollbar(a_frame, orient="vertical", command=a_text.yview, style="Dark.Vertical.TScrollbar")
            a_text.configure(yscrollcommand=a_scroll.set)
            a_scroll.pack(side="right", fill="y")
            a_text.pack(side="left", fill="both", expand=True)

            a_text.tag_configure("anom_meta", foreground=COLORS["text_muted"])
            a_text.tag_configure("anom_rule", foreground=COLORS["red"], background=COLORS["red_bg"])
            a_text.tag_configure("anom_line", foreground=COLORS["anom_line"], lmargin2=14)
            a_text.bind("<Double-1>", self._on_anomaly_click)

            ws.anom_frame = a_frame
            ws.anom_text = a_text

        tk.Frame(anomaly_card, height=1, bg=COLORS["border"]).pack(fill="x")
        tk.Label(
            anomaly_card,
            text="双击异常条目可快速定位并高亮左侧终端对应行",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(fill="x", padx=10, pady=4)

        # --- Panel B: Custom Watch Monitors ---
        watch_card = tk.Frame(right_split, bg=COLORS["surface"], highlightthickness=0)
        right_split.add(watch_card, stretch="always", minsize=210)

        watch_hdr = tk.Frame(watch_card, bg=COLORS["surface"])
        watch_hdr.pack(fill="x", pady=(4, 2))
        tk.Label(watch_hdr, text="●", bg=COLORS["surface"], fg=COLORS["amber"], font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(14, 6), pady=6)
        tk.Label(
            watch_hdr,
            text="自定义词条监控",
            bg=COLORS["surface"],
            fg=COLORS["text"],
            font=self.ui_bold,
        ).pack(side="left")

        _make_button(watch_hdr, "删除", self._delete_watch_selected, font=self.ui_font, variant="danger", padx=8, pady=2).pack(side="right", padx=(4, 10), pady=5)
        _make_button(watch_hdr, "重置计数", self._reset_watch_stats, font=self.ui_font, variant="ghost", padx=8, pady=2).pack(side="right", pady=5)

        tk.Frame(watch_card, height=1, bg=COLORS["border"]).pack(fill="x")

        # Inline Add Watch Row (pack fixed right-side controls first so button never clips)
        add_watch = tk.Frame(watch_card, bg=COLORS["surface"])
        add_watch.pack(fill="x", padx=10, pady=(8, 4))

        _make_button(add_watch, "+ 添加", self._add_watch_from_inputs, font=self.ui_bold, variant="secondary", padx=11, pady=3).pack(side="right")

        self.watch_regex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            add_watch,
            text="正则",
            variable=self.watch_regex_var,
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right", padx=(2, 4))

        self.watch_thresh_var = tk.StringVar()
        thr_wrap, _ = _make_input(
            add_watch,
            self.watch_thresh_var,
            font=self.mono_small,
            width=7,
            fg=COLORS["amber"],
            placeholder=">150",
        )
        thr_wrap.pack(side="right", padx=(0, 4))

        self.watch_name_var = tk.StringVar()
        name_wrap, _ = _make_input(
            add_watch,
            self.watch_name_var,
            font=self.ui_font,
            width=8,
            placeholder="别名",
        )
        name_wrap.pack(side="right", padx=(0, 5))

        self.watch_pat_var = tk.StringVar()
        pat_wrap, e_pat = _make_input(
            add_watch,
            self.watch_pat_var,
            font=self.mono_small,
            width=12,
            placeholder="监控词条 / 正则",
        )
        pat_wrap.pack(side="left", fill="x", expand=True, padx=(0, 5))
        e_pat.bind("<Return>", lambda _e: self._add_watch_from_inputs())

        tk.Label(
            watch_card,
            text="提示：自动提取词条后置数值 · 双击表格行可快速过滤日志",
            bg=COLORS["surface"],
            fg=COLORS["text_muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(fill="x", padx=10, pady=(0, 6))

        # Watch table host (one isolated Treeview per mode)
        watch_tbl_frame = tk.Frame(watch_card, bg=COLORS["bg"], highlightbackground=COLORS["border"], highlightthickness=1)
        watch_tbl_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        w_cols = ("name", "latest", "hits", "stats", "status")
        for mode_key in ("script", "serial"):
            ws = self._workspaces[mode_key]
            w_frame = tk.Frame(watch_tbl_frame, bg=COLORS["bg"])
            w_tree = ttk.Treeview(w_frame, columns=w_cols, show="headings", height=4)
            w_tree.heading("name", text="监控词条")
            w_tree.heading("latest", text="当前值")
            w_tree.heading("hits", text="次数")
            w_tree.heading("stats", text="最小 / 最大 / 均值")
            w_tree.heading("status", text="状态")

            w_tree.column("name", width=88, minwidth=70, anchor="w")
            w_tree.column("latest", width=62, minwidth=50, anchor="e")
            w_tree.column("hits", width=44, minwidth=36, anchor="e")
            w_tree.column("stats", width=152, minwidth=110, anchor="center")
            w_tree.column("status", width=68, minwidth=56, anchor="center")

            w_scroll = ttk.Scrollbar(w_frame, orient="vertical", command=w_tree.yview, style="Dark.Vertical.TScrollbar")
            w_tree.configure(yscrollcommand=w_scroll.set)
            w_scroll.pack(side="right", fill="y")
            w_tree.pack(side="left", fill="both", expand=True)

            w_tree.tag_configure("alert", foreground=COLORS["red"], background=COLORS["red_bg"])
            w_tree.tag_configure("active", foreground=COLORS["green"])
            w_tree.bind("<Double-1>", self._on_watch_double_click)

            ws.watch_frame = w_frame
            ws.watch_tree = w_tree

    def _sync_quick_mode_styles(self) -> None:
        current = self.quick_mode_var.get()
        for val, rb in self._quick_mode_buttons.items():
            if val == current:
                rb.configure(bg=COLORS["surface"], fg=COLORS["text"], selectcolor=COLORS["surface"])
            else:
                rb.configure(bg=COLORS["seg_bg"], fg=COLORS["text_muted"], selectcolor=COLORS["surface"])

    def _on_quick_mode_changed(self) -> None:
        self._sync_quick_mode_styles()
        self._apply_filter_now()

    def _bind_shortcuts(self) -> None:
        self.root.bind("<F5>", lambda _e: self._on_f5_pressed())
        self.root.bind("<Shift-F5>", lambda _e: self._on_shift_f5_pressed())
        self.root.bind("<Control-f>", lambda _e: self.filter_inc_entry.focus_set())
        self.root.bind("<Control-comma>", lambda _e: self._open_settings())

    def _on_f5_pressed(self) -> None:
        if self.active_mode == "serial":
            self.toggle_serial_connection()
        else:
            self._on_run_or_resume_clicked()

    def _on_shift_f5_pressed(self) -> None:
        if self.active_mode == "serial":
            self.close_serial()
        else:
            self.stop_run()

    def _switch_mode(self, mode: str) -> None:
        if mode not in ("script", "serial"):
            mode = "script"
        if self._filter_after_id is not None:
            try:
                self.root.after_cancel(self._filter_after_id)
            except Exception:
                pass
            self._filter_after_id = None

        # Save outgoing workspace filter & autoscroll state (only after widgets are initialized)
        prev_ws = self._ws(self.active_mode)
        if hasattr(self, "filter_inc_var"):
            prev_ws.filter_config.include_text = self.filter_inc_var.get().strip()
            prev_ws.filter_config.exclude_text = self.filter_exc_var.get().strip()
            prev_ws.filter_config.is_regex = self.filter_regex_var.get()
            prev_ws.filter_config.ignore_case = self.filter_icase_var.get()
            prev_ws.filter_config.quick_mode = self.quick_mode_var.get()
            prev_ws.autoscroll = self.autoscroll_var.get()

        self.active_mode = mode
        self.mode_var.set(mode)
        self._sync_mode_styles()

        # Swap header & bottom send dock
        self.script_header_frame.pack_forget()
        self.serial_header_frame.pack_forget()
        self.stdin_dock.pack_forget()
        self.serial_dock.pack_forget()

        if mode == "serial":
            self.serial_header_frame.pack(fill="x")
            self.serial_dock.pack(fill="x")
        else:
            self.script_header_frame.pack(fill="x")
            self.stdin_dock.pack(fill="x")

        # Swap isolated Terminal, Anomaly, and Watch widgets
        for key, ws in self._workspaces.items():
            if ws.term_frame is not None:
                ws.term_frame.pack_forget()
            if ws.anom_frame is not None:
                ws.anom_frame.pack_forget()
            if ws.watch_frame is not None:
                ws.watch_frame.pack_forget()

        cur_ws = self._ws(mode)
        if cur_ws.term_frame is not None:
            cur_ws.term_frame.pack(fill="both", expand=True)
        if cur_ws.anom_frame is not None:
            cur_ws.anom_frame.pack(fill="both", expand=True)
        if cur_ws.watch_frame is not None:
            cur_ws.watch_frame.pack(fill="both", expand=True)

        # Restore incoming workspace filter bar & counters
        self._suppress_filter_trace = True
        try:
            self.filter_inc_var.set(cur_ws.filter_config.include_text)
            self.filter_exc_var.set(cur_ws.filter_config.exclude_text)
            self.filter_regex_var.set(cur_ws.filter_config.is_regex)
            self.filter_icase_var.set(cur_ws.filter_config.ignore_case)
            self.quick_mode_var.set(cur_ws.filter_config.quick_mode)
            self.autoscroll_var.set(cur_ws.autoscroll)
        finally:
            self._suppress_filter_trace = False

        err = cur_ws.filter_config.compile()
        self.filter_err_lbl.configure(text=err)
        self._sync_quick_mode_styles()
        self.line_count_lbl.configure(text=f"{cur_ws.visible_count} / {len(cur_ws.log_entries)} 行")
        self._update_log_size_label(mode)
        self.anom_title_lbl.configure(
            text=f"异常自动保留 ({len(cur_ws.anomaly_entries)})",
            fg=COLORS["red"] if len(cur_ws.anomaly_entries) > 0 else COLORS["text"],
        )
        self._refresh_watch_table(mode=mode)
        self._update_bg_mode_badge()
        self._last_clock_state = None
        self._last_prog_bar_state = None
        if cur_ws.pending_scroll_end:
            cur_ws.pending_scroll_end = False
            if cur_ws.autoscroll:
                if cur_ws.term_text is not None:
                    cur_ws.term_text.see("end")
                if cur_ws.anom_text is not None:
                    cur_ws.anom_text.see("end")

    def _on_autoscroll_toggled(self) -> None:
        self._ws().autoscroll = self.autoscroll_var.get()

    def _sync_mode_styles(self) -> None:
        current = self.mode_var.get()
        for val, rb in self._mode_buttons.items():
            if val == current:
                rb.configure(bg=COLORS["surface"], fg=COLORS["text"], selectcolor=COLORS["surface"])
            else:
                rb.configure(bg=COLORS["seg_bg"], fg=COLORS["text_muted"], selectcolor=COLORS["surface"])

    def _update_bg_mode_badge(self) -> None:
        if self.active_mode == "script" and self.serial_runner.is_connected:
            port_dev = extract_port_device(self.serial_runner.config.port)
            sched_txt = " · 定时发送中" if self.command_scheduler.is_running else ""
            self.bg_mode_badge_lbl.configure(text=f"● 串口后台在线: {port_dev}{sched_txt}", fg=COLORS["green"])
        elif self.active_mode == "serial" and self.runner.is_running:
            self.bg_mode_badge_lbl.configure(text="● 脚本后台运行中", fg=COLORS["amber"])
        else:
            self.bg_mode_badge_lbl.configure(text="")

    # ------------------------------------------------------------------ #
    # Actions & Process Execution
    # ------------------------------------------------------------------ #
    def _browse_script(self) -> None:
        path = filedialog.askopenfilename(
            title="选择自动化压测脚本或可执行程序",
            filetypes=[
                ("所有支持脚本", "*.py *.bat *.cmd *.ps1 *.exe *.sh"),
                ("Python 脚本", "*.py"),
                ("批处理/PowerShell", "*.bat *.cmd *.ps1"),
                ("所有文件", "*.*"),
            ],
        )
        if not path:
            return
        folder = os.path.dirname(path)
        fname = os.path.basename(path)
        if folder:
            self.cwd_var.set(folder)
        ext = os.path.splitext(path)[1].lower()
        rel = f".\\{fname}" if " " not in fname else f'".\\{fname}"'
        if ext == ".py":
            self.cmd_var.set(f"python {rel}")
        elif ext == ".ps1":
            self.cmd_var.set(f"powershell -ExecutionPolicy Bypass -File {rel}")
        else:
            self.cmd_var.set(rel)

    def _browse_cwd(self) -> None:
        initial = self.cwd_var.get().strip() or os.getcwd()
        folder = filedialog.askdirectory(
            title="选择脚本执行工作目录",
            initialdir=initial if os.path.isdir(initial) else os.getcwd(),
        )
        if folder:
            self.cwd_var.set(folder)

    def _on_run_or_resume_clicked(self) -> None:
        if self.run_status == "paused" and self._paused_runner_snapshot is not None:
            self.resume_run()
        else:
            self.start_run()

    def start_run(self) -> None:
        if self.runner.is_running:
            return
        cmd = self.cmd_var.get().strip()
        if not cmd:
            messagebox.showwarning("提示", "请输入要执行的压测命令或脚本路径。")
            return

        cwd = self.cwd_var.get().strip()
        if cwd and not os.path.isdir(cwd):
            messagebox.showerror("工作目录不存在", f"找不到工作目录:\n{cwd}")
            return

        try:
            repeat = int(self.repeat_var.get())
            if repeat < 1:
                repeat = 1
        except ValueError:
            repeat = 1
            self.repeat_var.set("1")

        if cmd not in self.cmd_history:
            self.cmd_history.insert(0, cmd)
            self.cmd_history = self.cmd_history[:15]
            self.cmd_combo["values"] = self.cmd_history

        ws_script = self._ws("script")
        self._paused_runner_snapshot = None
        self._clear_session_checkpoint()
        self.repeat_count = repeat
        self.current_run_idx = 1
        ws_script.current_run_pct = 0.0
        ws_script.overall_pct = 0.0
        self.base_elapsed = 0.0
        self.last_elapsed = 0.0
        self.run_start_monotonic = time.monotonic()
        self.run_status = "running"
        ws_script.progress_detail = f"启动中... (循环 1/{self.repeat_count})" if self.repeat_count > 1 else "正在运行..."
        ws_script.anomaly_detector.reset_state()

        _set_button_state(self.btn_run, "disabled", text="▶ 运行 (F5)")
        _set_button_state(self.btn_pause, "normal")
        _set_button_state(self.btn_stop, "normal")
        self._append_system_line(f"工作目录: {cwd or os.getcwd()}", mode="script")
        self._append_system_line(f"开始执行: {cmd} (循环次数: {self.repeat_count})", mode="script")

        self.runner.start(command=cmd, repeat_count=self.repeat_count, cwd=cwd or None)

    def pause_run(self) -> None:
        if not self.runner.is_running:
            return
        ws_script = self._ws("script")
        snap = self.runner.pause(detach=False)
        self._drain_pending_events_sync()
        if self.run_start_monotonic is not None:
            self.base_elapsed += time.monotonic() - self.run_start_monotonic
            self.run_start_monotonic = None
        self.last_elapsed = self.base_elapsed
        self._paused_runner_snapshot = snap
        self.run_status = "paused"
        ws_script.progress_detail = f"已暂停 ({ws_script.overall_pct:.1f}%)"
        _set_button_state(self.btn_run, "normal", text="▶ 继续 (F5)")
        _set_button_state(self.btn_pause, "disabled")
        _set_button_state(self.btn_stop, "normal")
        self._append_system_line("进程已暂停，退出应用也可保留当前进度，点击「▶ 继续 (F5)」恢复执行。", mode="script")
        self._drain_pending_events_sync()
        self._save_session_checkpoint()

    def resume_run(self) -> None:
        if self.runner.is_running or not self._paused_runner_snapshot:
            return
        ws_script = self._ws("script")
        snap = self._paused_runner_snapshot
        ok = self.runner.resume_from_snapshot(snap)
        self._drain_pending_events_sync()
        if ok:
            self._paused_runner_snapshot = None
            self.run_start_monotonic = time.monotonic()
            self.run_status = "running"
            ws_script.progress_detail = (
                f"已恢复运行 (轮次 {self.current_run_idx}/{self.repeat_count})"
                if self.repeat_count > 1
                else "已恢复运行..."
            )
            _set_button_state(self.btn_run, "disabled", text="▶ 运行 (F5)")
            _set_button_state(self.btn_pause, "normal")
            _set_button_state(self.btn_stop, "normal")
            self._append_system_line("已恢复进程，继续上次进度运行...", mode="script")
            self._clear_session_checkpoint()
        else:
            self._paused_runner_snapshot = None
            self.run_status = "idle"
            _set_button_state(self.btn_run, "normal", text="▶ 运行 (F5)")
            _set_button_state(self.btn_pause, "disabled")
            _set_button_state(self.btn_stop, "disabled")
            self._append_system_line("原暂停进程已不在运行，已保留历史日志与进度，点击「▶ 运行 (F5)」可重新启动。", mode="script")
            self._clear_session_checkpoint()

    def stop_run(self) -> None:
        if not self.runner.is_running and self.run_status != "paused":
            return
        ws_script = self._ws("script")
        was_paused = self.run_status == "paused"
        self._append_system_line("正在停止进程...", mode="script")
        self.runner.stop()
        if was_paused:
            self._paused_runner_snapshot = None
            self.run_start_monotonic = None
            self.run_status = "stopped"
            ws_script.progress_detail = "已手动停止"
            _set_button_state(self.btn_run, "normal", text="▶ 运行 (F5)")
            _set_button_state(self.btn_pause, "disabled")
            _set_button_state(self.btn_stop, "disabled")
            self._clear_session_checkpoint()

    def _send_stdin(self) -> None:
        text = self.stdin_var.get()
        if not self.runner.is_running:
            return
        if self.runner.send_stdin(text):
            self._append_system_line(f"STDIN << {text}", mode="script")
            self.stdin_var.set("")

    def _append_system_line(self, message: str, mode: Optional[str] = None) -> None:
        self.event_queue.put({
            "type": "line",
            "mode": mode or self.active_mode,
            "stream": "system",
            "text": f"[StressTerm] {message}",
        })

    # ------------------------------------------------------------------ #
    # Serial Port & Scheduled Command Sender
    # ------------------------------------------------------------------ #
    def _build_sched_drawer(self, parent: tk.Frame) -> None:
        tk.Frame(parent, height=1, bg=COLORS["border"]).pack(fill="x")

        hdr = tk.Frame(parent, bg=COLORS["surface_alt"])
        hdr.pack(fill="x", padx=10, pady=(6, 4))

        tk.Label(hdr, text="SCHEDULE", bg=COLORS["accent_bg"], fg=COLORS["accent"], font=self.micro_font, padx=6, pady=2).pack(side="left", padx=(0, 8))
        tk.Label(hdr, text="多指令定时队列", bg=COLORS["surface_alt"], fg=COLORS["text"], font=self.ui_bold).pack(side="left", padx=(0, 10))

        self.sched_mode_var = tk.StringVar(value="independent")
        for lbl, val in [("独立周期", "independent"), ("顺序轮询", "sequential")]:
            tk.Radiobutton(
                hdr,
                text=lbl,
                variable=self.sched_mode_var,
                value=val,
                bg=COLORS["surface_alt"],
                fg=COLORS["text_secondary"],
                selectcolor=COLORS["input_bg"],
                activebackground=COLORS["surface_alt"],
                activeforeground=COLORS["text"],
                font=self.ui_font,
            ).pack(side="left", padx=3)

        tk.Label(hdr, text="轮次(0=无限)", bg=COLORS["surface_alt"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(8, 4))
        self.sched_rounds_var = tk.StringVar(value="0")
        rnd_wrap, _ = _make_input(hdr, self.sched_rounds_var, font=self.mono_small, width=4)
        rnd_wrap.pack(side="left", padx=(0, 8))

        self.sched_immediate_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            hdr,
            text="立即首帧",
            variable=self.sched_immediate_var,
            bg=COLORS["surface_alt"],
            fg=COLORS["text_muted"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface_alt"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
        ).pack(side="left", padx=(0, 8))

        _make_button(hdr, "删除", self._delete_sched_selected, font=self.ui_font, variant="danger", padx=8, pady=2).pack(side="right")
        _make_button(hdr, "启用/停用", self._toggle_sched_selected, font=self.ui_font, variant="secondary", padx=8, pady=2).pack(side="right", padx=(0, 5))
        _make_button(hdr, "单发选中", self._send_sched_selected_once, font=self.ui_font, variant="ghost", padx=8, pady=2).pack(side="right", padx=(0, 5))
        self.btn_multi_timer = _make_button(hdr, "▶ 启动队列", self._toggle_multi_timer, font=self.ui_bold, variant="primary", padx=10, pady=2)
        self.btn_multi_timer.pack(side="right", padx=(0, 6))

        # Inline Add Row
        add_row = tk.Frame(parent, bg=COLORS["surface"])
        add_row.pack(fill="x", padx=10, pady=(2, 6))

        tk.Label(add_row, text="名称", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.sched_add_name_var = tk.StringVar()
        sn_wrap, _ = _make_input(add_row, self.sched_add_name_var, font=self.ui_font, width=10, placeholder="名称")
        sn_wrap.pack(side="left", padx=(0, 6))

        tk.Label(add_row, text="指令", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.sched_add_cmd_var = tk.StringVar()
        sc_wrap, sc_entry = _make_input(add_row, self.sched_add_cmd_var, font=self.mono_small, width=18, placeholder="ASCII 或 HEX 指令...")
        sc_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6))
        sc_entry.bind("<Return>", lambda _e: self._add_sched_from_inputs())

        tk.Label(add_row, text="间隔ms", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.sched_add_ms_var = tk.StringVar(value="1000")
        sm_wrap, _ = _make_input(add_row, self.sched_add_ms_var, font=self.mono_small, width=6)
        sm_wrap.pack(side="left", padx=(0, 6))

        tk.Label(add_row, text="次数", bg=COLORS["surface"], fg=COLORS["text_muted"], font=self.ui_font).pack(side="left", padx=(0, 4))
        self.sched_add_limit_var = tk.StringVar(value="0")
        sl_wrap, _ = _make_input(add_row, self.sched_add_limit_var, font=self.mono_small, width=4)
        sl_wrap.pack(side="left", padx=(0, 6))

        self.sched_add_hex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            add_row,
            text="HEX",
            variable=self.sched_add_hex_var,
            bg=COLORS["surface"],
            fg=COLORS["text_secondary"],
            selectcolor=COLORS["input_bg"],
            activebackground=COLORS["surface"],
            activeforeground=COLORS["text"],
            font=self.ui_font,
        ).pack(side="left", padx=(0, 4))

        self.sched_add_ending_var = tk.StringVar(value="\\r\\n")
        ttk.Combobox(
            add_row,
            textvariable=self.sched_add_ending_var,
            values=["\\r\\n", "\\n", "\\r", "无"],
            state="readonly",
            font=self.mono_small,
            style="Dark.TCombobox",
            width=5,
        ).pack(side="left", padx=(0, 6))

        _make_button(add_row, "+ 添加", self._add_sched_from_inputs, font=self.ui_bold, variant="primary", padx=10, pady=2).pack(side="left")

        tbl_wrap = tk.Frame(parent, bg=COLORS["bg"], highlightbackground=COLORS["border"], highlightthickness=1)
        tbl_wrap.pack(fill="x", padx=10, pady=(0, 8))

        cols = ("enabled", "name", "command", "fmt", "interval", "limit", "sent")
        self.sched_tree = ttk.Treeview(tbl_wrap, columns=cols, show="headings", height=4)
        self.sched_tree.heading("enabled", text="启用")
        self.sched_tree.heading("name", text="名称")
        self.sched_tree.heading("command", text="指令内容")
        self.sched_tree.heading("fmt", text="格式")
        self.sched_tree.heading("interval", text="间隔(ms)")
        self.sched_tree.heading("limit", text="次数")
        self.sched_tree.heading("sent", text="已发")

        self.sched_tree.column("enabled", width=42, anchor="center")
        self.sched_tree.column("name", width=90, anchor="w")
        self.sched_tree.column("command", width=210, anchor="w")
        self.sched_tree.column("fmt", width=72, anchor="center")
        self.sched_tree.column("interval", width=68, anchor="e")
        self.sched_tree.column("limit", width=52, anchor="e")
        self.sched_tree.column("sent", width=52, anchor="e")

        s_scroll = ttk.Scrollbar(tbl_wrap, orient="vertical", command=self.sched_tree.yview, style="Dark.Vertical.TScrollbar")
        self.sched_tree.configure(yscrollcommand=s_scroll.set)
        s_scroll.pack(side="right", fill="y")
        self.sched_tree.pack(side="left", fill="both", expand=True)

        self.sched_tree.tag_configure("disabled", foreground=COLORS["text_muted"])
        self.sched_tree.tag_configure("enabled", foreground=COLORS["text"])
        self.sched_tree.bind("<Double-1>", lambda _e: self._toggle_sched_selected())

    def _toggle_sched_drawer(self) -> None:
        self._sched_drawer_visible = not self._sched_drawer_visible
        if self._sched_drawer_visible:
            # Pack drawer above tx_row1 inside serial_dock
            children = self.serial_dock.winfo_children()
            anchor = children[1] if len(children) > 1 else None
            if anchor is not None:
                self.sched_drawer.pack(fill="x", before=anchor)
            else:
                self.sched_drawer.pack(fill="x")
        else:
            self.sched_drawer.pack_forget()
        self._refresh_sched_toggle_label()

    def _refresh_sched_toggle_label(self) -> None:
        arrow = "▾" if self._sched_drawer_visible else "▴"
        enabled_cnt = sum(1 for item in self.scheduled_commands if item.enabled)
        self.btn_toggle_sched_drawer.configure(text=f"{arrow} 多指令定时 ({enabled_cnt}/{len(self.scheduled_commands)})")

    def _refresh_sched_tree(self) -> None:
        selected = set(self.sched_tree.selection())
        self.sched_tree.delete(*self.sched_tree.get_children())
        for idx, item in enumerate(self.scheduled_commands):
            fmt = "HEX" if item.is_hex else f"TXT {item.line_ending}"
            limit_s = "无限" if item.repeat_limit <= 0 else str(item.repeat_limit)
            iid = str(idx)
            self.sched_tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    "✓" if item.enabled else "✕",
                    item.name or f"指令{idx + 1}",
                    item.command,
                    fmt,
                    item.interval_ms,
                    limit_s,
                    item.sent_count,
                ),
                tags=("enabled" if item.enabled else "disabled",),
            )
            if iid in selected:
                self.sched_tree.selection_add(iid)
        self._refresh_sched_toggle_label()

    def _add_sched_from_inputs(self) -> None:
        cmd = self.sched_add_cmd_var.get()
        is_hex = self.sched_add_hex_var.get()
        ending = self.sched_add_ending_var.get()
        try:
            encode_serial_payload(cmd, is_hex=is_hex, line_ending=ending, encoding=self.serial_enc_var.get().lower())
        except ValueError as exc:
            messagebox.showerror("指令格式错误", str(exc))
            return

        try:
            interval_ms = max(10, int(self.sched_add_ms_var.get().strip()))
        except ValueError:
            messagebox.showerror("参数无效", "发送间隔必须为大于等于 10 的整数（毫秒）。")
            return

        try:
            limit = max(0, int(self.sched_add_limit_var.get().strip()))
        except ValueError:
            limit = 0

        name = self.sched_add_name_var.get().strip() or cmd.strip()[:16] or f"指令{len(self.scheduled_commands) + 1}"
        item = ScheduledCommand(
            name=name,
            command=cmd,
            is_hex=is_hex,
            line_ending=ending,
            interval_ms=interval_ms,
            repeat_limit=limit,
            enabled=True,
        )
        self.scheduled_commands.append(item)
        self.sched_add_name_var.set("")
        self.sched_add_cmd_var.set("")
        self._refresh_sched_tree()

    def _toggle_sched_selected(self) -> None:
        sel = self.sched_tree.selection()
        if not sel:
            return
        for iid in sel:
            idx = int(iid)
            if 0 <= idx < len(self.scheduled_commands):
                self.scheduled_commands[idx].enabled = not self.scheduled_commands[idx].enabled
        self._refresh_sched_tree()

    def _delete_sched_selected(self) -> None:
        sel = self.sched_tree.selection()
        if not sel:
            return
        for idx in sorted((int(x) for x in sel), reverse=True):
            if 0 <= idx < len(self.scheduled_commands):
                del self.scheduled_commands[idx]
        self._refresh_sched_tree()

    def _send_sched_selected_once(self) -> None:
        sel = self.sched_tree.selection()
        if not sel:
            return
        if not self.serial_runner.is_connected:
            messagebox.showwarning("提示", "请先打开串口再发送指令。")
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.scheduled_commands):
            item = self.scheduled_commands[idx]
            try:
                payload = encode_serial_payload(
                    item.command,
                    is_hex=item.is_hex,
                    line_ending=item.line_ending,
                    encoding=self.serial_enc_var.get().lower(),
                )
            except ValueError as exc:
                messagebox.showerror("指令格式错误", str(exc))
                return
            label = f"[HEX] {format_hex_bytes(payload)}" if item.is_hex else item.command
            if self.serial_runner.send_bytes(payload, display_label=label):
                item.sent_count += 1
                self._refresh_sched_tree()
                self._update_serial_stats_label()

    def _refresh_serial_ports(self, keep_current: bool = True) -> None:
        current_raw = self.serial_port_var.get().strip()
        current_dev = extract_port_device(current_raw)
        ports = list_serial_ports()
        labels = [p.label for p in ports]
        self.serial_port_combo["values"] = labels

        if keep_current and current_raw:
            matched = next((p.label for p in ports if p.device == current_dev), None)
            if matched:
                self.serial_port_var.set(matched)
            elif not labels:
                self.serial_port_var.set(current_raw)
        elif labels:
            self.serial_port_var.set(labels[0])

    def _build_serial_config_from_ui(self) -> SerialConfig:
        try:
            baud = max(110, int(self.serial_baud_var.get().strip()))
        except ValueError as exc:
            raise ValueError("波特率必须是正整数（例如 115200）") from exc
        return SerialConfig(
            port=extract_port_device(self.serial_port_var.get()),
            baudrate=baud,
            bytesize=int(self.serial_bytesize_var.get()),
            parity=self.serial_parity_var.get(),
            stopbits=self.serial_stopbits_var.get(),
            flow_control=self.serial_flow_var.get(),
            encoding=self.serial_enc_var.get().lower(),
            dtr=self.serial_dtr_var.get(),
            rts=self.serial_rts_var.get(),
        )

    def toggle_serial_connection(self) -> None:
        if self.serial_runner.is_connected:
            self.close_serial()
        else:
            self.open_serial()

    def open_serial(self) -> None:
        if self.serial_runner.is_connected:
            return
        ws_serial = self._ws("serial")
        try:
            cfg = self._build_serial_config_from_ui()
            if not cfg.port:
                messagebox.showwarning("提示", "请选择或输入要连接的串口设备（如 COM11）。")
                return
            ws_serial.anomaly_detector.reset_state()
            self.serial_runner.open(
                cfg,
                hex_display=self.serial_hex_display_var.get(),
                show_tx=self.serial_show_tx_var.get(),
            )
        except Exception as exc:
            messagebox.showerror("打开串口失败", str(exc))
            return

        self.serial_connected_since = time.monotonic()
        self.serial_last_elapsed = 0.0
        self._serial_unsaved = True
        self._serial_active_port = cfg.port
        self._serial_active_baud = str(cfg.baudrate)
        ws_serial.current_run_pct = 0.0
        ws_serial.overall_pct = 0.0
        ws_serial.progress_detail = f"{cfg.port} · {cfg.baudrate} {cfg.bytesize}{cfg.parity[0]}{cfg.stopbits}"
        _set_button_variant(self.btn_serial_connect, "danger", text="⏹ 关闭串口 (F5)")
        _set_button_state(self.btn_serial_connect, "normal")
        _set_button_state(self.btn_serial_pause, "normal", text="⏸ 暂停显示")
        self._append_system_line(
            f"串口已打开: {cfg.port} ({cfg.baudrate}, {cfg.bytesize}{cfg.parity[0]}{cfg.stopbits}, 流控={cfg.flow_control})",
            mode="serial",
        )
        self._update_serial_stats_label()
        self._update_bg_mode_badge()

    def close_serial(self) -> None:
        if self.command_scheduler.is_running:
            self.command_scheduler.stop()
            self._sync_timer_button_states()
        if not self.serial_runner.is_connected:
            return
        if self.serial_connected_since is not None:
            self.serial_last_elapsed = time.monotonic() - self.serial_connected_since
            self.serial_connected_since = None
        self.serial_runner.close()
        self._set_serial_disconnected_ui("串口已关闭")
        self._drain_pending_events_sync()

    def _set_serial_disconnected_ui(self, detail: str) -> None:
        self.serial_status_detail = detail
        _set_button_variant(self.btn_serial_connect, "primary", text="▶ 打开串口 (F5)")
        _set_button_state(self.btn_serial_connect, "normal")
        _set_button_state(self.btn_serial_pause, "disabled", text="⏸ 暂停显示")
        self._sync_timer_button_states()
        self._update_serial_stats_label()
        self._update_bg_mode_badge()

    def _toggle_serial_display_pause(self) -> None:
        if not self.serial_runner.is_connected:
            return
        paused = not self.serial_runner.display_paused
        self.serial_runner.display_paused = paused
        _set_button_state(
            self.btn_serial_pause,
            "normal",
            text="▶ 恢复显示" if paused else "⏸ 暂停显示",
        )
        self._append_system_line(
            "串口接收显示已暂停（连接保持）" if paused else "串口接收显示已恢复",
            mode="serial",
        )

    def _sync_serial_live_options(self) -> None:
        self.serial_runner.hex_display = self.serial_hex_display_var.get()
        self.serial_runner.show_tx = self.serial_show_tx_var.get()
        self.serial_runner.config.encoding = self.serial_enc_var.get().lower()

    def _on_serial_dtr_changed(self) -> None:
        self.serial_runner.set_dtr(self.serial_dtr_var.get())

    def _on_serial_rts_changed(self) -> None:
        self.serial_runner.set_rts(self.serial_rts_var.get())

    def _send_serial_manual(self) -> None:
        if not self.serial_runner.is_connected:
            messagebox.showwarning("提示", "请先打开串口后再发送指令。")
            return
        cmd = self.serial_tx_var.get()
        is_hex = self.serial_tx_hex_var.get()
        ending = self.serial_ending_var.get()
        try:
            payload = encode_serial_payload(
                cmd,
                is_hex=is_hex,
                line_ending=ending,
                encoding=self.serial_enc_var.get().lower(),
            )
        except ValueError as exc:
            messagebox.showerror("发送失败", str(exc))
            return

        label = f"[HEX] {format_hex_bytes(payload)}" if is_hex else cmd
        if self.serial_runner.send_bytes(payload, display_label=label):
            if cmd and (not self.serial_tx_history or self.serial_tx_history[0] != cmd):
                self.serial_tx_history.insert(0, cmd)
                self.serial_tx_history = self.serial_tx_history[:30]
            self._tx_hist_idx = -1
            self._update_serial_stats_label()

    def _cycle_tx_history(self, delta: int) -> str:
        if not self.serial_tx_history:
            return "break"
        new_idx = self._tx_hist_idx - delta
        if new_idx < 0:
            self._tx_hist_idx = -1
            self.serial_tx_var.set("")
            return "break"
        new_idx = min(len(self.serial_tx_history) - 1, new_idx)
        self._tx_hist_idx = new_idx
        self.serial_tx_var.set(self.serial_tx_history[new_idx])
        self.serial_tx_entry.icursor("end")
        return "break"

    def _scheduler_send_payload(self, payload: bytes, label: str) -> bool:
        if not self.serial_runner.is_connected:
            return False
        return self.serial_runner.send_bytes(payload, display_label=label)

    def _toggle_single_timer(self) -> None:
        if self.command_scheduler.is_running and self._active_sched_source == "single":
            self.command_scheduler.stop()
            self._active_sched_source = ""
            self._sync_timer_button_states()
            self._update_serial_stats_label()
            return

        if not self.serial_runner.is_connected:
            messagebox.showwarning("提示", "请先打开串口再启动定时发送。")
            return

        cmd = self.serial_tx_var.get()
        is_hex = self.serial_tx_hex_var.get()
        ending = self.serial_ending_var.get()
        try:
            encode_serial_payload(cmd, is_hex=is_hex, line_ending=ending, encoding=self.serial_enc_var.get().lower())
            interval_ms = max(10, int(self.serial_timer_ms_var.get().strip()))
            repeat_limit = max(0, int(self.serial_timer_count_var.get().strip() or "0"))
        except ValueError as exc:
            messagebox.showerror("定时参数有误", str(exc))
            return

        self._active_sched_source = "single"
        self._sched_target_total = repeat_limit
        self.command_scheduler.start_single(
            command=cmd,
            is_hex=is_hex,
            line_ending=ending,
            interval_ms=interval_ms,
            repeat_limit=repeat_limit,
            send_immediately=True,
        )
        self._sync_timer_button_states()
        self._update_serial_stats_label()
        self._update_bg_mode_badge()
        self._append_system_line(
            f"已启动定时发送: 每 {interval_ms} ms 发送一次 ({'无限循环' if repeat_limit == 0 else f'共 {repeat_limit} 次'})",
            mode="serial",
        )

    def _toggle_multi_timer(self) -> None:
        if self.command_scheduler.is_running and self._active_sched_source == "multi":
            self.command_scheduler.stop()
            self._active_sched_source = ""
            self._sync_timer_button_states()
            self._update_serial_stats_label()
            return

        if not self.serial_runner.is_connected:
            messagebox.showwarning("提示", "请先打开串口再启动多指令定时。")
            return

        try:
            seq_rounds = max(0, int(self.sched_rounds_var.get().strip() or "0"))
        except ValueError:
            seq_rounds = 0

        enabled_items = [t for t in self.scheduled_commands if t.enabled]
        if not enabled_items:
            messagebox.showwarning("提示", "请先在列表中至少添加并启用一条指令。")
            return

        mode = self.sched_mode_var.get()
        if mode == "sequential" and seq_rounds > 0:
            self._sched_target_total = len(enabled_items) * seq_rounds
        elif mode == "independent" and all(t.repeat_limit > 0 for t in enabled_items):
            self._sched_target_total = sum(t.repeat_limit for t in enabled_items)
        else:
            self._sched_target_total = 0

        try:
            self.command_scheduler.start_tasks(
                tasks=self.scheduled_commands,
                mode=mode,
                seq_rounds=seq_rounds,
                send_immediately=self.sched_immediate_var.get(),
                source="multi",
            )
        except Exception as exc:
            messagebox.showerror("启动队列失败", str(exc))
            return

        self._active_sched_source = "multi"
        self._refresh_sched_tree()
        self._sync_timer_button_states()
        self._update_serial_stats_label()
        self._update_bg_mode_badge()
        mode_desc = "顺序轮询" if mode == "sequential" else "独立周期"
        self._append_system_line(f"已启动多指令定时 ({mode_desc}, 启用 {len(enabled_items)} 条)", mode="serial")

    def _sync_timer_button_states(self) -> None:
        running = self.command_scheduler.is_running
        if running and self._active_sched_source == "single":
            _set_button_variant(self.btn_single_timer, "warning", text="⏹ 停止定时")
        else:
            _set_button_variant(self.btn_single_timer, "secondary", text="⏱ 定时发送")

        if running and self._active_sched_source == "multi":
            _set_button_variant(self.btn_multi_timer, "warning", text="⏹ 停止队列")
        else:
            _set_button_variant(self.btn_multi_timer, "primary", text="▶ 启动队列")

    def _update_serial_stats_label(self) -> None:
        if self.command_scheduler.is_running:
            timer_s = f"定时中 ({self.command_scheduler.total_sent} 次)"
            fg_color = COLORS["green"]
        else:
            timer_s = "定时: 待机"
            fg_color = COLORS["text_secondary"] if self.serial_runner.is_connected else COLORS["text_muted"]
        rx_s = _format_bytes(self.serial_runner.rx_bytes)
        tx_s = _format_bytes(self.serial_runner.tx_bytes)
        self.serial_stats_lbl.configure(
            text=f"RX {rx_s} · TX {tx_s} · {timer_s}",
            fg=fg_color,
        )

    # ------------------------------------------------------------------ #
    # Event Processing & Rendering
    # ------------------------------------------------------------------ #
    def _drain_pending_events_sync(self, max_batch: int = 5000, max_duration_sec: float = 0.0) -> None:
        processed = 0
        watch_dirty_modes: set[str] = set()
        line_dirty_modes: set[str] = set()
        term_batches: dict[str, list[tuple[LogEntry, str]]] = {"script": [], "serial": []}
        anom_batches: dict[str, list[LogEntry]] = {"script": [], "serial": []}
        ws_script = self._ws("script")
        ws_serial = self._ws("serial")
        start_ts = time.monotonic()

        while processed < max_batch:
            if max_duration_sec > 0.0 and processed >= 32 and (time.monotonic() - start_ts) >= max_duration_sec:
                break
            try:
                ev = self.event_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            etype = ev.get("type")

            if etype == "line":
                ev_mode = ev.get("mode") or self.active_mode
                line_dirty_modes.add(ev_mode)
                w_hit = self._handle_log_line(
                    ev["stream"],
                    ev["text"],
                    mode=ev_mode,
                    term_batch=term_batches[ev_mode],
                    anom_batch=anom_batches[ev_mode],
                )
                if w_hit:
                    watch_dirty_modes.add(ev_mode)
            elif etype == "run_start":
                self.current_run_idx = ev["run_idx"]
                ws_script.current_run_pct = 0.0
                if self.repeat_count > 1:
                    self._append_system_line(
                        f"--- 开始第 {self.current_run_idx}/{self.repeat_count} 轮压测 ---",
                        mode="script",
                    )
                    self._recompute_overall_progress(mode="script")
            elif etype == "run_end":
                rc = ev["returncode"]
                if rc != 0:
                    line_dirty_modes.add("script")
                    self._handle_log_line(
                        "stderr",
                        f"[EXIT_CODE] 第 {ev['run_idx']} 轮退出码非零: {rc}",
                        force_anomaly="EXIT_CODE",
                        mode="script",
                        term_batch=term_batches["script"],
                        anom_batch=anom_batches["script"],
                    )
                ws_script.current_run_pct = 100.0
                self._recompute_overall_progress(mode="script")
            elif etype == "finished":
                if self.run_start_monotonic is not None:
                    self.last_elapsed = self.base_elapsed + (time.monotonic() - self.run_start_monotonic)
                self.base_elapsed = self.last_elapsed
                self.run_start_monotonic = None
                self._paused_runner_snapshot = None
                stopped = ev["stopped"]
                rc = ev["returncode"]
                _set_button_state(self.btn_run, "normal", text="▶ 运行 (F5)")
                _set_button_state(self.btn_pause, "disabled")
                _set_button_state(self.btn_stop, "disabled")
                self._clear_session_checkpoint()
                if stopped:
                    self.run_status = "stopped"
                    ws_script.progress_detail = "已手动停止"
                elif rc != 0 or len(ws_script.anomaly_entries) > 0:
                    self.run_status = "error" if rc != 0 else "done"
                    if rc == 0:
                        ws_script.overall_pct = 100.0
                    ws_script.progress_detail = f"执行结束 (退出码 {rc}, 异常 {len(ws_script.anomaly_entries)} 条)"
                else:
                    self.run_status = "done"
                    ws_script.overall_pct = 100.0
                    ws_script.progress_detail = "全部完成 (退出码 0)"
                self._append_system_line(ws_script.progress_detail, mode="script")
                self._update_bg_mode_badge()
            elif etype == "serial_error":
                line_dirty_modes.add("serial")
                self._handle_log_line(
                    "stderr",
                    f"[SERIAL] {ev.get('message', '')}",
                    mode="serial",
                    term_batch=term_batches["serial"],
                    anom_batch=anom_batches["serial"],
                )
            elif etype == "serial_closed":
                if self.command_scheduler.is_running:
                    self.command_scheduler.stop()
                    self._active_sched_source = ""
                if self.serial_connected_since is not None:
                    self.serial_last_elapsed = time.monotonic() - self.serial_connected_since
                    self.serial_connected_since = None
                if ev.get("unexpected"):
                    self._set_serial_disconnected_ui("串口异常断开")
                else:
                    self._set_serial_disconnected_ui("串口已关闭")
                    self._append_system_line("串口已关闭", mode="serial")
                self._auto_save_serial_log()
            elif etype == "schedule_tick":
                if ev.get("source") == "multi" and self._sched_drawer_visible:
                    self._refresh_sched_tree()
                self._update_serial_stats_label()
                if self._sched_target_total > 0:
                    pct = min(100.0, (ev.get("total_sent", 0) / self._sched_target_total) * 100.0)
                    ws_serial.current_run_pct = pct
                    ws_serial.overall_pct = pct
            elif etype == "schedule_stopped":
                self._active_sched_source = ""
                self._sync_timer_button_states()
                self._update_serial_stats_label()
                self._update_bg_mode_badge()
            elif etype == "schedule_done":
                self._active_sched_source = ""
                self._sync_timer_button_states()
                self._update_serial_stats_label()
                self._update_bg_mode_badge()
                if self._sched_drawer_visible:
                    self._refresh_sched_tree()
                self._append_system_line(f"定时发送任务已完成，共发送 {ev.get('total_sent', 0)} 次", mode="serial")

        for mode_key in ("script", "serial"):
            if anom_batches[mode_key]:
                self._flush_anomaly_batch(mode_key, anom_batches[mode_key])
            if term_batches[mode_key]:
                self._flush_terminal_batch(mode_key, term_batches[mode_key])

        if self.active_mode in line_dirty_modes:
            cur_ws = self._ws(self.active_mode)
            self.line_count_lbl.configure(text=f"{cur_ws.visible_count} / {len(cur_ws.log_entries)} 行")
            self._update_log_size_label(self.active_mode)

        for dirty_mode in watch_dirty_modes:
            self._refresh_watch_table(mode=dirty_mode)

    def _drain_events(self) -> None:
        self._drain_pending_events_sync(max_batch=800, max_duration_sec=0.022)
        delay_ms = 15 if not self.event_queue.empty() else 40
        self._drain_after_id = self.root.after(delay_ms, self._drain_events)

    def _entry_text_tag(self, entry: LogEntry) -> str:
        if entry.is_anomaly:
            return "anomaly"
        if entry.stream == "system":
            return "system"
        if entry.stream == "tx":
            return "tx"
        if entry.matched_watches:
            return "watch"
        if entry.stream == "stderr":
            return "stderr"
        return "stdout"

    def _handle_log_line(
        self,
        stream: str,
        raw_text: str,
        force_anomaly: str = "",
        mode: Optional[str] = None,
        term_batch: Optional[list[tuple[LogEntry, str]]] = None,
        anom_batch: Optional[list[LogEntry]] = None,
    ) -> bool:
        target_mode = mode or self.active_mode
        ws = self._ws(target_mode)
        clean_text = strip_ansi(raw_text)
        ts = now_timestamp()
        line_no = ws.next_line_no
        ws.next_line_no += 1

        if force_anomaly:
            is_anom, anom_rule = True, force_anomaly
        elif stream in ("system", "tx"):
            is_anom, anom_rule = False, ""
        else:
            is_anom, anom_rule = ws.anomaly_detector.check(clean_text, stream)

        matched_watches: list[str] = []
        if stream not in ("system", "tx"):
            for w in ws.watch_rules:
                if w.process_line(clean_text, line_no):
                    matched_watches.append(w.name)

            prog = parse_progress(clean_text)
            if prog is not None:
                cur, total, pct = prog
                ws.current_run_pct = pct
                if target_mode == "script":
                    if cur is not None and total is not None:
                        if self.repeat_count > 1:
                            ws.progress_detail = f"轮次 {self.current_run_idx}/{self.repeat_count} · 进度 {cur}/{total}"
                        else:
                            ws.progress_detail = f"执行进度 {cur} / {total}"
                    else:
                        ws.progress_detail = f"轮次 {self.current_run_idx}/{self.repeat_count} · {pct:.1f}%"
                    self._recompute_overall_progress(mode="script")
                else:
                    ws.overall_pct = max(0.0, min(100.0, pct))
                    if cur is not None and total is not None:
                        ws.progress_detail = f"串口进度 {cur} / {total}"
                    else:
                        ws.progress_detail = f"串口进度 {pct:.1f}%"

        entry = LogEntry(
            line_no=line_no,
            timestamp=ts,
            stream=stream,
            text=clean_text,
            is_anomaly=is_anom,
            anomaly_rule=anom_rule,
            matched_watches=matched_watches,
        )

        ws.log_entries.append(entry)
        evicted_by_size = 0
        if ws.log_store is not None:
            evicted_by_size = ws.log_store.append(f"[{entry.timestamp}] #{entry.line_no} {entry.text}")
        if evicted_by_size > 0 and ws.log_entries:
            drop = min(evicted_by_size, len(ws.log_entries))
            del ws.log_entries[:drop]
            ws.pending_trim_by_size = True
        if self.max_log_entries > 0 and len(ws.log_entries) > self.max_log_entries:
            drop = len(ws.log_entries) - self.max_log_entries
            del ws.log_entries[:drop]

        if is_anom:
            ws.anomaly_entries.append(entry)
            if anom_batch is not None:
                anom_batch.append(entry)
            else:
                self._append_anomaly_widget(entry, mode=target_mode)

        if ws.filter_config.matches(entry):
            tag = self._entry_text_tag(entry)
            ws.visible_count += 1
            if term_batch is not None:
                term_batch.append((entry, tag))
            else:
                self._append_terminal_widget(entry, mode=target_mode)

        if term_batch is None and target_mode == self.active_mode:
            self.line_count_lbl.configure(text=f"{ws.visible_count} / {len(ws.log_entries)} 行")
            self._update_log_size_label(target_mode)
        return bool(matched_watches)

    def _trim_terminal_widget_by_entries(self, ws: ModeWorkspace, t_widget: tk.Text) -> None:
        if not ws.log_entries:
            t_widget.delete("1.0", "end")
            ws.line_to_text_row.clear()
            ws.visible_count = 0
            return
        min_ln = ws.log_entries[0].line_no
        keep_rows = [r for ln, r in ws.line_to_text_row.items() if ln >= min_ln]
        if not keep_rows:
            t_widget.delete("1.0", "end")
            ws.line_to_text_row.clear()
            ws.visible_count = 0
            return
        keep_row = min(keep_rows)
        if keep_row > 1:
            excess = keep_row - 1
            t_widget.delete("1.0", f"{excess + 1}.0")
            removed = sum(1 for r in ws.line_to_text_row.values() if r <= excess)
            ws.visible_count = max(0, ws.visible_count - removed)
            ws.line_to_text_row = {
                ln: r - excess for ln, r in ws.line_to_text_row.items() if r > excess
            }

    def _flush_terminal_batch(self, mode: str, items: list[tuple[LogEntry, str]]) -> None:
        ws = self._ws(mode)
        t_widget = ws.term_text
        assert t_widget is not None
        t_widget.configure(state="normal")
        row_num = int(t_widget.index("end-1c").split(".")[0])
        for entry, tag in items:
            ws.line_to_text_row[entry.line_no] = row_num
            prefix = f"[{entry.timestamp}] #{entry.line_no:<5d} "
            t_widget.insert("end", prefix, ("ts",), entry.text + "\n", (tag,))
            row_num += 1 + entry.text.count("\n")

        if self.max_log_entries > 0 and row_num > self.max_log_entries + 1000:
            excess = row_num - self.max_log_entries
            t_widget.delete("1.0", f"{excess + 1}.0")
            ws.line_to_text_row = {
                ln: r - excess for ln, r in ws.line_to_text_row.items() if r > excess
            }

        if ws.pending_trim_by_size:
            ws.pending_trim_by_size = False
            self._trim_terminal_widget_by_entries(ws, t_widget)

        if ws.autoscroll:
            if mode == self.active_mode:
                t_widget.see("end")
            else:
                ws.pending_scroll_end = True
        t_widget.configure(state="disabled")

    def _flush_anomaly_batch(self, mode: str, items: list[LogEntry]) -> None:
        ws = self._ws(mode)
        a_widget = ws.anom_text
        assert a_widget is not None
        if mode == self.active_mode:
            self.anom_title_lbl.configure(
                text=f"异常自动保留 ({len(ws.anomaly_entries)})",
                fg=COLORS["red"] if len(ws.anomaly_entries) > 0 else COLORS["text"],
            )
        a_widget.configure(state="normal")
        anom_row = int(a_widget.index("end-1c").split(".")[0])
        for entry in items:
            ws.anomaly_line_map[anom_row] = entry.line_no
            a_widget.insert(
                "end",
                f"[{entry.timestamp}] #{entry.line_no} ",
                ("anom_meta",),
                f" {entry.anomaly_rule} ",
                ("anom_rule",),
                f" {entry.text}\n",
                ("anom_line",),
            )
            anom_row += 1 + entry.text.count("\n")
        if mode == self.active_mode:
            a_widget.see("end")
        else:
            ws.pending_scroll_end = True
        a_widget.configure(state="disabled")

    def _append_terminal_widget(self, entry: LogEntry, mode: Optional[str] = None) -> None:
        target_mode = mode or self.active_mode
        self._flush_terminal_batch(target_mode, [(entry, self._entry_text_tag(entry))])

    def _append_anomaly_widget(self, entry: LogEntry, mode: Optional[str] = None) -> None:
        target_mode = mode or self.active_mode
        self._flush_anomaly_batch(target_mode, [entry])

    def _on_anomaly_click(self, _event) -> None:
        idx = self.anom_text.index("current")
        anom_row = int(idx.split(".")[0])
        line_no = self.anomaly_line_map.get(anom_row)
        if line_no is None:
            return
        self._jump_to_log_line(line_no)

    def _jump_to_log_line(self, line_no: int) -> None:
        row = self.line_to_text_row.get(line_no)
        if row is None:
            self.quick_mode_var.set("all")
            self._sync_quick_mode_styles()
            self.filter_inc_var.set("")
            self.filter_exc_var.set("")
            self._apply_filter_now()
            row = self.line_to_text_row.get(line_no)
        if row is None:
            return
        self.autoscroll_var.set(False)
        self.term_text.configure(state="normal")
        self.term_text.tag_remove("flash_line", "1.0", "end")
        self.term_text.tag_add("flash_line", f"{row}.0", f"{row}.end")
        self.term_text.see(f"{row}.0")
        self.term_text.configure(state="disabled")

    # ------------------------------------------------------------------ #
    # Filtering
    # ------------------------------------------------------------------ #
    def _schedule_refilter(self) -> None:
        if self._suppress_filter_trace:
            return
        if self._filter_after_id is not None:
            self.root.after_cancel(self._filter_after_id)
        self._filter_after_id = self.root.after(180, self._apply_filter_now)

    def _apply_filter_now(self, mode: Optional[str] = None) -> None:
        if self._filter_after_id is not None:
            try:
                self.root.after_cancel(self._filter_after_id)
            except Exception:
                pass
            self._filter_after_id = None
        target_mode = mode or self.active_mode
        ws = self._ws(target_mode)
        if target_mode == self.active_mode:
            self._sync_quick_mode_styles()
            ws.filter_config.include_text = self.filter_inc_var.get().strip()
            ws.filter_config.exclude_text = self.filter_exc_var.get().strip()
            ws.filter_config.is_regex = self.filter_regex_var.get()
            ws.filter_config.ignore_case = self.filter_icase_var.get()
            ws.filter_config.quick_mode = self.quick_mode_var.get()
            ws.autoscroll = self.autoscroll_var.get()

        err = ws.filter_config.compile()
        if target_mode == self.active_mode:
            self.filter_err_lbl.configure(text=err)
        if err:
            return

        t_widget = ws.term_text
        assert t_widget is not None
        t_widget.configure(state="normal")
        t_widget.delete("1.0", "end")
        ws.line_to_text_row.clear()
        ws.visible_count = 0

        for entry in ws.log_entries:
            if ws.filter_config.matches(entry):
                row_num = int(t_widget.index("end-1c").split(".")[0])
                ws.line_to_text_row[entry.line_no] = row_num
                prefix = f"[{entry.timestamp}] #{entry.line_no:<5d} "
                t_widget.insert("end", prefix, ("ts",))
                if entry.is_anomaly:
                    tag = "anomaly"
                elif entry.stream == "system":
                    tag = "system"
                elif entry.stream == "tx":
                    tag = "tx"
                elif entry.matched_watches:
                    tag = "watch"
                elif entry.stream == "stderr":
                    tag = "stderr"
                else:
                    tag = "stdout"
                t_widget.insert("end", entry.text + "\n", (tag,))
                ws.visible_count += 1

        if ws.autoscroll:
            t_widget.see("end")
        t_widget.configure(state="disabled")
        if target_mode == self.active_mode:
            self.line_count_lbl.configure(text=f"{ws.visible_count} / {len(ws.log_entries)} 行")

    def _update_log_size_label(self, mode: Optional[str] = None) -> None:
        target_mode = mode or self.active_mode
        if target_mode != self.active_mode or not hasattr(self, "log_size_lbl"):
            return
        ws = self._ws(target_mode)
        used = ws.log_store.total_bytes if ws.log_store is not None else 0
        cap = ws.log_store.max_bytes if ws.log_store is not None else self.max_log_bytes
        self.log_size_lbl.configure(text=f"{_format_bytes(used)} / {_format_bytes(cap)}")

    def clear_logs(self) -> None:
        ws = self._ws()
        ws.log_entries.clear()
        if ws.log_store is not None:
            ws.log_store.clear()
        ws.line_to_text_row.clear()
        ws.visible_count = 0
        self.term_text.configure(state="normal")
        self.term_text.delete("1.0", "end")
        self.term_text.configure(state="disabled")
        self.line_count_lbl.configure(text="0 / 0 行")
        self._update_log_size_label()

    def _clear_anomalies(self) -> None:
        self.anomaly_entries.clear()
        self.anomaly_line_map.clear()
        self.anom_title_lbl.configure(text="异常自动保留 (0)", fg=COLORS["text"])
        self.anom_text.configure(state="normal")
        self.anom_text.delete("1.0", "end")
        self.anom_text.configure(state="disabled")

    # ------------------------------------------------------------------ #
    # Custom Watch Entries
    # ------------------------------------------------------------------ #
    def _add_watch_from_inputs(self) -> None:
        pat = self.watch_pat_var.get().strip()
        if not pat:
            return
        name = self.watch_name_var.get().strip() or pat
        thresh = self.watch_thresh_var.get().strip()
        is_regex = self.watch_regex_var.get()

        rule = WatchRule(name=name, pattern=pat, is_regex=is_regex, ignore_case=True, threshold=thresh)
        try:
            rule.compile()
        except Exception as exc:
            messagebox.showerror("监控词条无效", f"正则表达式有误:\n{exc}")
            return

        for entry in self.log_entries:
            if entry.stream not in ("system", "tx") and rule.process_line(entry.text, entry.line_no):
                if rule.name not in entry.matched_watches:
                    entry.matched_watches.append(rule.name)

        self.watch_rules.append(rule)
        self.watch_pat_var.set("")
        self.watch_name_var.set("")
        self.watch_thresh_var.set("")
        self._refresh_watch_table()

    def _refresh_watch_table(self, mode: Optional[str] = None) -> None:
        ws = self._ws(mode)
        tree = ws.watch_tree
        assert tree is not None
        selected = set(tree.selection())
        tree.delete(*tree.get_children())
        for idx, w in enumerate(ws.watch_rules):
            if w.min_val is not None and w.max_val is not None and w.avg_val is not None:
                stats_str = f"{w.min_val:g} / {w.max_val:g} / {w.avg_val:.1f}"
            else:
                stats_str = "-"

            if w.alert_active:
                status_str = f"告警 {w.threshold}"
                tags = ("alert",)
            elif w.hits > 0:
                status_str = "监控中"
                tags = ("active",)
            else:
                status_str = "等待"
                tags = ()

            iid = str(idx)
            tree.insert(
                "",
                "end",
                iid=iid,
                values=(w.name, w.latest_raw, w.hits, stats_str, status_str),
                tags=tags,
            )
            if iid in selected:
                tree.selection_add(iid)

    def _delete_watch_selected(self) -> None:
        sel = self.watch_tree.selection()
        if not sel:
            return
        for iid in sorted((int(x) for x in sel), reverse=True):
            if 0 <= iid < len(self.watch_rules):
                del self.watch_rules[iid]
        self._refresh_watch_table()

    def _reset_watch_stats(self) -> None:
        for w in self.watch_rules:
            w.reset_stats()
        self._refresh_watch_table()

    def _on_watch_double_click(self, _event) -> None:
        sel = self.watch_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.watch_rules):
            rule = self.watch_rules[idx]
            self.filter_regex_var.set(rule.is_regex)
            self.filter_inc_var.set(rule.pattern)
            self._apply_filter_now()

    # ------------------------------------------------------------------ #
    # Context Menu Helpers
    # ------------------------------------------------------------------ #
    def _show_term_menu(self, event) -> None:
        try:
            self.term_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.term_menu.grab_release()

    def _get_selected_text(self) -> str:
        try:
            return self.term_text.get("sel.first", "sel.last").strip()
        except tk.TclError:
            return ""

    def _copy_terminal_selection(self) -> None:
        txt = self._get_selected_text()
        if txt:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)

    def _use_selection_as_filter(self, exclude: bool) -> None:
        txt = self._get_selected_text()
        if not txt:
            return
        if exclude:
            self.filter_exc_var.set(txt)
        else:
            self.filter_inc_var.set(txt)
        self._apply_filter_now()

    def _use_selection_as_watch(self) -> None:
        txt = self._get_selected_text()
        if not txt:
            return
        self.watch_pat_var.set(txt)
        self.watch_name_var.set(txt[:16])
        self.watch_regex_var.set(False)
        self._add_watch_from_inputs()

    # ------------------------------------------------------------------ #
    # Progress & Timer (Bottom-Right Corner)
    # ------------------------------------------------------------------ #
    def _recompute_overall_progress(self, mode: Optional[str] = None) -> None:
        ws = self._ws(mode or "script")
        if ws.mode != "script" or self.repeat_count <= 1:
            ws.overall_pct = max(0.0, min(100.0, ws.current_run_pct))
        else:
            completed_runs = max(0, self.current_run_idx - 1)
            ws.overall_pct = max(
                0.0,
                min(100.0, ((completed_runs + ws.current_run_pct / 100.0) / self.repeat_count) * 100.0),
            )

    def _tick_status_clock(self) -> None:
        if self.active_mode == "serial":
            elapsed = (
                time.monotonic() - self.serial_connected_since
                if self.serial_connected_since is not None
                else self.serial_last_elapsed
            )
            timer_txt = format_duration(elapsed)
            if self.serial_runner.is_connected:
                if self.serial_runner.display_paused:
                    badge_txt, badge_fg = "⏸ 串口显示已暂停", COLORS["amber"]
                elif self.command_scheduler.is_running:
                    badge_txt = f"● 串口定时发送中 ({self.command_scheduler.total_sent})"
                    badge_fg = COLORS["amber"] if len(self.anomaly_entries) > 0 else COLORS["green"]
                elif len(self.anomaly_entries) > 0:
                    badge_txt, badge_fg = f"● 串口已连接 · 异常 {len(self.anomaly_entries)}", COLORS["amber"]
                else:
                    badge_txt, badge_fg = "● 串口已连接", COLORS["green"]
                rx_s = _format_bytes(self.serial_runner.rx_bytes)
                tx_s = _format_bytes(self.serial_runner.tx_bytes)
                detail_txt = f"{self.serial_status_detail} · RX {rx_s} / TX {tx_s}"
            else:
                badge_txt, badge_fg = "● 串口未连接", COLORS["text_secondary"]
                detail_txt = self.serial_status_detail

            pct = self.overall_pct
            pct_txt = f"{pct:.1f}%"
            pct_fg = COLORS["green"] if pct >= 100.0 else COLORS["accent"]
            if self.serial_runner.is_connected and 0.5 < pct < 100.0 and elapsed > 0.5:
                eta_sec = elapsed * (100.0 - pct) / pct
                eta_txt = f"ETA ~{format_duration(eta_sec)[:-2]}"
            elif pct >= 100.0:
                eta_txt = "ETA 00:00:00"
            else:
                eta_txt = "ETA --:--:--"
            is_active = self.serial_runner.is_connected
        else:
            elapsed = (
                self.base_elapsed + (time.monotonic() - self.run_start_monotonic)
                if self.run_start_monotonic is not None
                else self.last_elapsed
            )
            timer_txt = format_duration(elapsed)
            if self.run_status == "running":
                if len(self.anomaly_entries) > 0:
                    badge_txt, badge_fg = f"● 运行中 · 异常 {len(self.anomaly_entries)}", COLORS["amber"]
                else:
                    badge_txt, badge_fg = "● 运行中", COLORS["green"]
            elif self.run_status == "paused":
                badge_txt, badge_fg = "⏸ 已暂停 · 进度已保留", COLORS["amber"]
            elif self.run_status == "error":
                badge_txt, badge_fg = "● 异常结束", COLORS["red"]
            elif self.run_status == "stopped":
                badge_txt, badge_fg = "● 已停止", COLORS["amber"]
            elif self.run_status == "done":
                badge_txt, badge_fg = "● 执行完成", COLORS["green"]
            else:
                badge_txt, badge_fg = "● 空闲就绪", COLORS["text_secondary"]

            pct = self.overall_pct
            pct_txt = f"{pct:.1f}%"
            pct_fg = COLORS["green"] if pct >= 100.0 and self.run_status == "done" else COLORS["accent"]
            detail_txt = self.progress_detail
            if self.run_status == "running" and 0.5 < pct < 100.0 and elapsed > 0.5:
                eta_sec = elapsed * (100.0 - pct) / pct
                eta_txt = f"ETA ~{format_duration(eta_sec)[:-2]}"
            elif pct >= 100.0:
                eta_txt = "ETA 00:00:00"
            else:
                eta_txt = "ETA --:--:--"
            is_active = self.run_status == "running"

        clock_state = (timer_txt, badge_txt, badge_fg, pct_txt, pct_fg, detail_txt, eta_txt)
        if clock_state != self._last_clock_state:
            self._last_clock_state = clock_state
            self.timer_lbl.configure(text=timer_txt)
            self.status_badge_lbl.configure(text=badge_txt, fg=badge_fg)
            self.prog_pct_lbl.configure(text=pct_txt, fg=pct_fg)
            self.prog_detail_lbl.configure(text=detail_txt)
            self.eta_lbl.configure(text=eta_txt)
            if self.active_mode == "serial" and self.serial_runner.is_connected:
                self._update_serial_stats_label()

        if is_active and pct == 0.0:
            self._pulse_phase = (self._pulse_phase + 1) % 20
        self._redraw_progress_bar()
        self._clock_after_id = self.root.after(100, self._tick_status_clock)

    def _redraw_progress_bar(self, force: bool = False) -> None:
        c = self.prog_canvas
        w = max(10, c.winfo_width())
        h = max(10, c.winfo_height())
        pct = max(0.0, min(100.0, self.overall_pct))
        is_active = (
            self.serial_runner.is_connected
            if self.active_mode == "serial"
            else self.run_status == "running"
        )
        if self.active_mode == "script" and self.run_status == "error":
            fill_color = COLORS["red"]
        elif pct >= 100.0 and (self.active_mode == "serial" or self.run_status == "done"):
            fill_color = COLORS["green"]
        else:
            fill_color = COLORS["accent"]

        pulse_key = self._pulse_phase if (is_active and pct == 0.0) else -1
        bar_state = (w, h, round(pct, 2), is_active, fill_color, pulse_key)
        if not force and bar_state == self._last_prog_bar_state:
            return
        self._last_prog_bar_state = bar_state

        c.delete("all")
        r = h // 2
        # Smooth rounded-pill track
        c.create_oval(0, 0, h, h, fill=COLORS["seg_bg"], outline="")
        c.create_oval(max(0, w - h), 0, w, h, fill=COLORS["seg_bg"], outline="")
        if w > h:
            c.create_rectangle(r, 0, w - r, h, fill=COLORS["seg_bg"], outline="")

        def _pill(x0: int, x1: int, col: str) -> None:
            span = x1 - x0
            if span <= 0:
                return
            if span <= h:
                c.create_oval(x0, 0, x0 + h, h, fill=col, outline="")
            else:
                c.create_oval(x0, 0, x0 + h, h, fill=col, outline="")
                c.create_oval(x1 - h, 0, x1, h, fill=col, outline="")
                c.create_rectangle(x0 + r, 0, x1 - r, h, fill=col, outline="")

        if is_active and pct == 0.0:
            seg_w = max(44, int(w * 0.24))
            x0 = int((w - seg_w) * (self._pulse_phase / 19.0))
            _pill(x0, x0 + seg_w, COLORS["accent"])
        elif pct > 0:
            fill_w = max(h, int(w * (pct / 100.0)))
            _pill(0, min(w, fill_w), fill_color)

    # ------------------------------------------------------------------ #
    # Config, Session & Report Persistence
    # ------------------------------------------------------------------ #
    def _open_settings(self) -> None:
        SettingsDialog(
            self.root,
            auto_pause_on_exit=self.auto_pause_on_exit,
            max_log_entries=self.max_log_entries,
            github_url=self.github_url,
            on_open_anomaly_rules=self._open_anomaly_rules,
            on_save=self._apply_settings,
            auto_save_serial_log=self.auto_save_serial_log,
            serial_log_dir=self.serial_log_dir or DEFAULT_SERIAL_LOG_DIR,
            on_save_serial=self._apply_serial_settings,
            max_log_size_mb=self.max_log_size_mb,
            on_save_log_limit=self._apply_log_limit,
        )

    def _apply_settings(self, auto_pause: bool, max_logs: int, github_url: str) -> None:
        self.auto_pause_on_exit = auto_pause
        self.max_log_entries = max_logs
        self.github_url = github_url

    def _apply_serial_settings(self, auto_save: bool, log_dir: str) -> None:
        self.auto_save_serial_log = auto_save
        self.serial_log_dir = log_dir

    def _apply_log_limit(self, max_log_mb: int) -> None:
        self.max_log_size_mb = max(1, int(max_log_mb))
        cap_bytes = self.max_log_bytes
        for mode_key, ws in self._workspaces.items():
            if ws.log_store is not None:
                evicted = ws.log_store.set_max_bytes(cap_bytes)
                if evicted > 0 and ws.log_entries:
                    drop = min(evicted, len(ws.log_entries))
                    del ws.log_entries[:drop]
                    if ws.term_text is not None:
                        ws.term_text.configure(state="normal")
                        self._trim_terminal_widget_by_entries(ws, ws.term_text)
                        ws.term_text.configure(state="disabled")
                    if mode_key == self.active_mode:
                        self.line_count_lbl.configure(text=f"{ws.visible_count} / {len(ws.log_entries)} 行")
        self.runner.set_max_stream_bytes(cap_bytes)
        self._update_log_size_label()

    def _open_anomaly_rules(self) -> None:
        ws = self._ws()
        AnomalyRulesDialog(
            self.root,
            ws.anomaly_detector.rules,
            on_save=lambda new_rules: ws.anomaly_detector.set_rules(new_rules),
            mode_label="脚本压测" if self.active_mode == "script" else "串口终端",
        )

    def _build_config_dict(self) -> dict:
        ws_script = self._ws("script")
        ws_serial = self._ws("serial")
        # Ensure active workspace filter_config is up-to-date
        cur_ws = self._ws()
        cur_ws.filter_config.include_text = self.filter_inc_var.get().strip()
        cur_ws.filter_config.exclude_text = self.filter_exc_var.get().strip()
        cur_ws.filter_config.is_regex = self.filter_regex_var.get()
        cur_ws.filter_config.ignore_case = self.filter_icase_var.get()
        cur_ws.filter_config.quick_mode = self.quick_mode_var.get()
        return {
            "version": __version__,
            "theme": self.current_theme,
            "active_mode": self.active_mode,
            "command": self.cmd_var.get(),
            "cwd": self.cwd_var.get(),
            "repeat": self.repeat_var.get(),
            "auto_pause_on_exit": self.auto_pause_on_exit,
            "auto_save_serial_log": self.auto_save_serial_log,
            "serial_log_dir": self.serial_log_dir,
            "max_log_entries": self.max_log_entries,
            "max_log_size_mb": self.max_log_size_mb,
            "github_url": self.github_url,
            "anomaly_rules": [r.to_dict() for r in ws_script.anomaly_detector.rules],
            "watch_rules": [w.to_dict() for w in ws_script.watch_rules],
            "filter": {
                "include": ws_script.filter_config.include_text,
                "exclude": ws_script.filter_config.exclude_text,
                "is_regex": ws_script.filter_config.is_regex,
                "ignore_case": ws_script.filter_config.ignore_case,
            },
            "serial": {
                "port": extract_port_device(self.serial_port_var.get()),
                "baudrate": self.serial_baud_var.get(),
                "bytesize": self.serial_bytesize_var.get(),
                "parity": self.serial_parity_var.get(),
                "stopbits": self.serial_stopbits_var.get(),
                "flow_control": self.serial_flow_var.get(),
                "encoding": self.serial_enc_var.get(),
                "hex_display": self.serial_hex_display_var.get(),
                "show_tx": self.serial_show_tx_var.get(),
                "dtr": self.serial_dtr_var.get(),
                "rts": self.serial_rts_var.get(),
                "tx_text": self.serial_tx_var.get(),
                "tx_hex": self.serial_tx_hex_var.get(),
                "tx_ending": self.serial_ending_var.get(),
                "timer_ms": self.serial_timer_ms_var.get(),
                "timer_count": self.serial_timer_count_var.get(),
                "sched_mode": self.sched_mode_var.get(),
                "sched_rounds": self.sched_rounds_var.get(),
                "sched_immediate": self.sched_immediate_var.get(),
                "scheduled_commands": [item.to_dict() for item in self.scheduled_commands],
                "anomaly_rules": [r.to_dict() for r in ws_serial.anomaly_detector.rules],
                "watch_rules": [w.to_dict() for w in ws_serial.watch_rules],
                "filter": {
                    "include": ws_serial.filter_config.include_text,
                    "exclude": ws_serial.filter_config.exclude_text,
                    "is_regex": ws_serial.filter_config.is_regex,
                    "ignore_case": ws_serial.filter_config.ignore_case,
                },
            },
        }

    def _save_config_dialog(self) -> None:
        path = filedialog.asksaveasfilename(
            title="保存压测终端配置",
            initialfile=DEFAULT_CONFIG_FILE,
            defaultextension=".json",
            filetypes=[("JSON 配置文件", "*.json")],
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self._build_config_dict(), f, ensure_ascii=False, indent=2)
        self._append_system_line(f"配置已保存到: {path}")

    def _init_default_watches(self) -> None:
        ws_script = self._ws("script")
        ws_script.watch_rules = [
            WatchRule(name="延迟(ms)", pattern="latency", is_regex=False, threshold=">150"),
            WatchRule(name="QPS", pattern="qps", is_regex=False, threshold=""),
            WatchRule(name="温度(C)", pattern="temp", is_regex=False, threshold=">85"),
        ]
        for w in ws_script.watch_rules:
            w.compile()
        self._refresh_watch_table(mode="script")

        ws_serial = self._ws("serial")
        ws_serial.watch_rules = [
            WatchRule(name="温度(C)", pattern="temp", is_regex=False, threshold=">85"),
            WatchRule(name="电压(mV)", pattern="volt", is_regex=False, threshold=""),
            WatchRule(name="RSSI", pattern="rssi", is_regex=False, threshold=""),
        ]
        for w in ws_serial.watch_rules:
            w.compile()
        self._refresh_watch_table(mode="serial")

    def _load_config_silent(self) -> None:
        self._init_default_watches()
        if not self.config_path or not os.path.exists(self.config_path):
            return

        ws_script = self._ws("script")
        ws_serial = self._ws("serial")
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("command"):
                self.cmd_var.set(data["command"])
            if data.get("cwd"):
                self.cwd_var.set(data["cwd"])
            if data.get("repeat"):
                self.repeat_var.set(str(data["repeat"]))
            if "auto_pause_on_exit" in data:
                self.auto_pause_on_exit = bool(data["auto_pause_on_exit"])
            if "auto_save_serial_log" in data:
                self.auto_save_serial_log = bool(data["auto_save_serial_log"])
            if data.get("serial_log_dir"):
                self.serial_log_dir = str(data["serial_log_dir"])
            if "max_log_entries" in data and data["max_log_entries"] is not None:
                try:
                    raw_max = int(data["max_log_entries"])
                    self.max_log_entries = 0 if raw_max <= 0 else max(1000, raw_max)
                except (TypeError, ValueError):
                    pass
            if data.get("max_log_size_mb"):
                try:
                    self._apply_log_limit(max(1, int(data["max_log_size_mb"])))
                except (TypeError, ValueError):
                    pass
            if data.get("github_url"):
                self.github_url = str(data["github_url"])
            if isinstance(data.get("anomaly_rules"), list):
                ws_script.anomaly_detector.set_rules([AnomalyRule.from_dict(x) for x in data["anomaly_rules"]])
            if isinstance(data.get("watch_rules"), list):
                ws_script.watch_rules = [WatchRule.from_dict(x) for x in data["watch_rules"]]
                for w in ws_script.watch_rules:
                    w.compile()
                self._refresh_watch_table(mode="script")
            flt_data = data.get("filter")
            if isinstance(flt_data, dict):
                ws_script.filter_config.include_text = str(flt_data.get("include", ""))
                ws_script.filter_config.exclude_text = str(flt_data.get("exclude", ""))
                ws_script.filter_config.is_regex = bool(flt_data.get("is_regex", False))
                ws_script.filter_config.ignore_case = bool(flt_data.get("ignore_case", True))

            if data.get("active_mode") in ("script", "serial"):
                self.active_mode = str(data["active_mode"])
            serial_data = data.get("serial")
            if isinstance(serial_data, dict):
                if serial_data.get("port"):
                    self.serial_port_var.set(str(serial_data["port"]))
                if serial_data.get("baudrate"):
                    self.serial_baud_var.set(str(serial_data["baudrate"]))
                if serial_data.get("bytesize"):
                    self.serial_bytesize_var.set(str(serial_data["bytesize"]))
                if serial_data.get("parity"):
                    self.serial_parity_var.set(str(serial_data["parity"]))
                if serial_data.get("stopbits"):
                    self.serial_stopbits_var.set(str(serial_data["stopbits"]))
                if serial_data.get("flow_control"):
                    self.serial_flow_var.set(str(serial_data["flow_control"]))
                if serial_data.get("encoding"):
                    self.serial_enc_var.set(str(serial_data["encoding"]).upper())
                if "hex_display" in serial_data:
                    self.serial_hex_display_var.set(bool(serial_data["hex_display"]))
                if "show_tx" in serial_data:
                    self.serial_show_tx_var.set(bool(serial_data["show_tx"]))
                if "dtr" in serial_data:
                    self.serial_dtr_var.set(bool(serial_data["dtr"]))
                if "rts" in serial_data:
                    self.serial_rts_var.set(bool(serial_data["rts"]))
                if "tx_text" in serial_data:
                    self.serial_tx_var.set(str(serial_data["tx_text"]))
                if "tx_hex" in serial_data:
                    self.serial_tx_hex_var.set(bool(serial_data["tx_hex"]))
                if serial_data.get("tx_ending") in ("\\r\\n", "\\n", "\\r", "无"):
                    self.serial_ending_var.set(str(serial_data["tx_ending"]))
                if serial_data.get("timer_ms"):
                    self.serial_timer_ms_var.set(str(serial_data["timer_ms"]))
                if serial_data.get("timer_count") is not None:
                    self.serial_timer_count_var.set(str(serial_data["timer_count"]))
                if serial_data.get("sched_mode") in ("independent", "sequential"):
                    self.sched_mode_var.set(str(serial_data["sched_mode"]))
                if serial_data.get("sched_rounds") is not None:
                    self.sched_rounds_var.set(str(serial_data["sched_rounds"]))
                if "sched_immediate" in serial_data:
                    self.sched_immediate_var.set(bool(serial_data["sched_immediate"]))
                if isinstance(serial_data.get("scheduled_commands"), list):
                    self.scheduled_commands = [
                        ScheduledCommand.from_dict(x) for x in serial_data["scheduled_commands"]
                    ]
                    self._refresh_sched_tree()
                if isinstance(serial_data.get("anomaly_rules"), list):
                    ws_serial.anomaly_detector.set_rules([AnomalyRule.from_dict(x) for x in serial_data["anomaly_rules"]])
                if isinstance(serial_data.get("watch_rules"), list):
                    ws_serial.watch_rules = [WatchRule.from_dict(x) for x in serial_data["watch_rules"]]
                    for w in ws_serial.watch_rules:
                        w.compile()
                    self._refresh_watch_table(mode="serial")
                s_flt = serial_data.get("filter")
                if isinstance(s_flt, dict):
                    ws_serial.filter_config.include_text = str(s_flt.get("include", ""))
                    ws_serial.filter_config.exclude_text = str(s_flt.get("exclude", ""))
                    ws_serial.filter_config.is_regex = bool(s_flt.get("is_regex", False))
                    ws_serial.filter_config.ignore_case = bool(s_flt.get("ignore_case", True))
        except Exception:
            pass

    def _build_report_header_lines(self, mode: str) -> list[str]:
        ws = self._ws(mode)
        if mode == "serial":
            elapsed = (
                time.monotonic() - self.serial_connected_since
                if self.serial_connected_since is not None
                else self.serial_last_elapsed
            )
            port_info = self._serial_active_port or extract_port_device(self.serial_port_var.get()) or "UNKNOWN"
            baud_info = self._serial_active_baud or self.serial_baud_var.get()
            status_desc = self.serial_status_detail or ws.progress_detail
            mode_line = (
                f"模式: 串口终端 ({port_info} @ {baud_info} | {status_desc} | "
                f"RX={self.serial_runner.rx_bytes}B TX={self.serial_runner.tx_bytes}B)"
            )
            detail_line = status_desc
        else:
            elapsed = (
                self.base_elapsed + (time.monotonic() - self.run_start_monotonic)
                if self.run_start_monotonic is not None
                else self.last_elapsed
            )
            mode_line = f"模式: 脚本压测 | 命令: {self.cmd_var.get()}"
            detail_line = ws.progress_detail
        store = ws.log_store
        stored_lines = store.total_lines if (store is not None and store.total_lines > 0) else len(ws.log_entries)
        size_info = (
            f" | 储存大小: {_format_bytes(store.total_bytes)} / {_format_bytes(store.max_bytes)}"
            if store is not None
            else ""
        )
        lines = [
            f"================ StressTerm V{__version__} 压测报告 ================",
            mode_line,
            f"运行时间: {format_duration(elapsed)}",
            f"执行进度: {ws.overall_pct:.1f}% ({detail_line})",
            f"总日志行数: {stored_lines} | 异常数: {len(ws.anomaly_entries)}{size_info}",
            "",
            "--- 词条监控汇总 ---",
        ]
        for w in ws.watch_rules:
            avg_s = f"{w.avg_val:.2f}" if w.avg_val is not None else "-"
            min_s = f"{w.min_val:g}" if w.min_val is not None else "-"
            max_s = f"{w.max_val:g}" if w.max_val is not None else "-"
            lines.append(
                f"  [{w.name}] 最新={w.latest_raw} | 命中={w.hits} | 最小={min_s} 最大={max_s} 均值={avg_s} | 告警={w.alert_active}"
            )
        lines.extend(["", "--- 异常自动保留记录 ---"])
        for a in ws.anomaly_entries:
            lines.append(f"  [{a.timestamp}] #{a.line_no} [{a.anomaly_rule}] {a.text}")
        lines.extend(["", "--- 完整终端日志 ---"])
        if store is not None and store.dropped_lines > 0:
            lines.append(
                f"[提示] 日志超出储存上限 {_format_bytes(store.max_bytes)}，已自动滚动淘汰最早的 {store.dropped_lines} 行。"
            )
        return lines

    def _build_report_lines(self, mode: str) -> list[str]:
        ws = self._ws(mode)
        lines = self._build_report_header_lines(mode)
        for e in ws.log_entries:
            lines.append(f"[{e.timestamp}] #{e.line_no} {e.text}")
        return lines

    def _write_report_to_file(self, mode: str, path: str) -> None:
        ws = self._ws(mode)
        header_lines = self._build_report_header_lines(mode)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(header_lines) + "\n")
            if ws.log_store is not None and ws.log_store.total_bytes > 0:
                ws.log_store.write_to(f)
            else:
                for e in ws.log_entries:
                    f.write(f"[{e.timestamp}] #{e.line_no} {e.text}\n")

    def _auto_save_serial_log(self) -> Optional[str]:
        if not self._serial_unsaved:
            return None
        self._serial_unsaved = False
        if not self.auto_save_serial_log or not self.serial_log_dir:
            return None
        ws_serial = self._ws("serial")
        has_logs = bool(ws_serial.log_entries or (ws_serial.log_store and ws_serial.log_store.total_lines > 0))
        has_content = (
            self.serial_runner.rx_bytes > 0
            or self.serial_runner.tx_bytes > 0
            or any(e.stream != "system" for e in ws_serial.log_entries)
        )
        if not has_logs or not has_content:
            return None

        port_raw = self._serial_active_port or extract_port_device(self.serial_port_var.get()) or "serial"
        safe_port = re.sub(r"[^A-Za-z0-9_.-]+", "_", port_raw).strip("_") or "serial"
        stamp = time.strftime("%Y%m%d_%H%M%S")
        try:
            os.makedirs(self.serial_log_dir, exist_ok=True)
            base_name = f"serial_{safe_port}_{stamp}"
            path = os.path.join(self.serial_log_dir, f"{base_name}.log")
            idx = 1
            while os.path.exists(path):
                path = os.path.join(self.serial_log_dir, f"{base_name}_{idx}.log")
                idx += 1
            self._write_report_to_file("serial", path)
            if self.root.winfo_exists():
                self._append_system_line(f"串口日志已自动保存至: {path}", mode="serial")
            return path
        except Exception as exc:
            if self.root.winfo_exists():
                self._append_system_line(f"自动保存串口日志失败: {exc}", mode="serial")
            return None

    def _export_report(self) -> None:
        path = filedialog.asksaveasfilename(
            title="导出压测报告",
            initialfile=f"stress_report_{time.strftime('%Y%m%d_%H%M%S')}.txt",
            defaultextension=".txt",
            filetypes=[("文本报告", "*.txt"), ("日志文件", "*.log")],
        )
        if not path:
            return
        self._write_report_to_file(self.active_mode, path)
        self._append_system_line(f"压测报告已导出至: {path}")

    def _save_session_checkpoint(self) -> None:
        if not self.session_path:
            return
        ws_script = self._ws("script")
        payload = {
            "state": "paused",
            "command": self.cmd_var.get(),
            "cwd": self.cwd_var.get(),
            "repeat_count": self.repeat_count,
            "current_run_idx": self.current_run_idx,
            "current_run_pct": ws_script.current_run_pct,
            "overall_pct": ws_script.overall_pct,
            "progress_detail": ws_script.progress_detail,
            "elapsed_sec": self.last_elapsed,
            "next_line_no": ws_script.next_line_no,
            "runner_snapshot": self._paused_runner_snapshot,
            "watch_stats": [
                {"pattern": w.pattern, "name": w.name, "stats": w.stats_to_dict()}
                for w in ws_script.watch_rules
            ],
            "log_entries": [e.to_dict() for e in ws_script.log_entries[-10000:]],
            "anomaly_entries": [a.to_dict() for a in ws_script.anomaly_entries],
        }
        try:
            with open(self.session_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
        except Exception:
            pass

    def _clear_session_checkpoint(self) -> None:
        if self.session_path and os.path.exists(self.session_path):
            try:
                os.remove(self.session_path)
            except OSError:
                pass

    def _restore_session_on_startup(self) -> None:
        if self._session_restored:
            return
        self._session_restored = True
        if self._restore_after_id is not None:
            try:
                self.root.after_cancel(self._restore_after_id)
            except Exception:
                pass
            self._restore_after_id = None
        if not self.session_path or not os.path.exists(self.session_path):
            return
        try:
            with open(self.session_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        if data.get("state") != "paused":
            return

        ws_script = self._ws("script")
        if data.get("command"):
            self.cmd_var.set(str(data["command"]))
        if data.get("cwd"):
            self.cwd_var.set(str(data["cwd"]))
        self.repeat_count = max(1, int(data.get("repeat_count", 1)))
        self.repeat_var.set(str(self.repeat_count))
        self.current_run_idx = max(1, int(data.get("current_run_idx", 1)))
        ws_script.current_run_pct = float(data.get("current_run_pct", 0.0))
        ws_script.overall_pct = float(data.get("overall_pct", 0.0))
        ws_script.progress_detail = str(data.get("progress_detail", "恢复上次进度"))
        self.base_elapsed = float(data.get("elapsed_sec", 0.0))
        self.last_elapsed = self.base_elapsed
        ws_script.next_line_no = max(1, int(data.get("next_line_no", 1)))

        saved_stats = data.get("watch_stats", [])
        for w in ws_script.watch_rules:
            for s in saved_stats:
                if s.get("pattern") == w.pattern and s.get("name") == w.name:
                    w.load_stats_from_dict(s.get("stats", {}))
                    break
        self._refresh_watch_table(mode="script")

        ws_script.log_entries = [LogEntry.from_dict(x) for x in data.get("log_entries", [])]
        if ws_script.log_store is not None:
            ws_script.log_store.clear()
            for e in ws_script.log_entries:
                ws_script.log_store.append(f"[{e.timestamp}] #{e.line_no} {e.text}")
            self._update_log_size_label("script")
        ws_script.anomaly_entries = [LogEntry.from_dict(x) for x in data.get("anomaly_entries", [])]
        self._apply_filter_now(mode="script")
        for a in ws_script.anomaly_entries:
            self._append_anomaly_widget(a, mode="script")

        snap = data.get("runner_snapshot")
        if snap and self.runner.resume_from_snapshot(snap):
            self._paused_runner_snapshot = None
            self.run_start_monotonic = time.monotonic()
            self.run_status = "running"
            _set_button_state(self.btn_run, "disabled", text="▶ 运行 (F5)")
            _set_button_state(self.btn_pause, "normal")
            _set_button_state(self.btn_stop, "normal")
            self._append_system_line(
                f"已自动继续上次暂停的进程（已用时 {format_duration(self.base_elapsed)}，当前进度 {ws_script.overall_pct:.1f}%）。",
                mode="script",
            )
            self._clear_session_checkpoint()
        else:
            self._drain_pending_events_sync()
            self._paused_runner_snapshot = None
            self.run_status = "idle"
            _set_button_state(self.btn_run, "normal", text="▶ 运行 (F5)")
            _set_button_state(self.btn_pause, "disabled")
            _set_button_state(self.btn_stop, "disabled")
            self._append_system_line(
                f"已恢复上次日志与进度 ({ws_script.overall_pct:.1f}%)，原进程已结束，点击「▶ 运行 (F5)」可重新启动。",
                mode="script",
            )
            self._clear_session_checkpoint()

    def _cancel_scheduled_callbacks(self) -> None:
        for attr in ("_drain_after_id", "_clock_after_id", "_restore_after_id", "_filter_after_id"):
            cid = getattr(self, attr, None)
            if cid is not None:
                try:
                    self.root.after_cancel(cid)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _on_root_destroy(self, event: tk.Event) -> None:
        if getattr(event, "widget", None) is not self.root:
            return
        for ws in self._workspaces.values():
            if ws.log_store is not None:
                ws.log_store.close(cleanup=True)

    def _on_close(self) -> None:
        self._cancel_scheduled_callbacks()
        if self.command_scheduler.is_running:
            self.command_scheduler.stop()
        if self.serial_runner.is_connected:
            self.close_serial()
        if self.runner.is_running and self.auto_pause_on_exit:
            snap = self.runner.pause(detach=True)
            self._drain_pending_events_sync()
            if self.run_start_monotonic is not None:
                self.base_elapsed += time.monotonic() - self.run_start_monotonic
                self.run_start_monotonic = None
            self.last_elapsed = self.base_elapsed
            self._paused_runner_snapshot = snap
            self.run_status = "paused"
            self._save_session_checkpoint()
        elif self.runner.is_running:
            self.runner.stop()
            self._clear_session_checkpoint()
        elif self.run_status == "paused" and self._paused_runner_snapshot is not None:
            self._save_session_checkpoint()
        else:
            self._clear_session_checkpoint()

        if self.config_path:
            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump(self._build_config_dict(), f, ensure_ascii=False, indent=2)
            except Exception:
                pass
        for ws in self._workspaces.values():
            if ws.log_store is not None:
                ws.log_store.close(cleanup=True)
        self.root.destroy()


def run_app(
    initial_cmd: str = "",
    initial_cwd: str = "",
    autorun: bool = False,
    initial_mode: str = "",
    initial_port: str = "",
    initial_theme: str = "",
) -> None:
    _enable_hidpi()
    root = tk.Tk()
    StressTerminalApp(
        root,
        initial_cmd=initial_cmd,
        initial_cwd=initial_cwd,
        autorun=autorun,
        initial_mode=initial_mode,
        initial_port=initial_port,
        initial_theme=initial_theme,
    )
    root.mainloop()
