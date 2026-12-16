"""Tests for StressTerm Studio & Editorial multi-theme palettes and live switching."""

from __future__ import annotations

import json
import os
import tempfile
import tkinter as tk
import unittest

from stressterm.themes import (
    DEFAULT_THEME,
    THEME_ORDER,
    THEMES,
    hex_to_colorref,
    is_dark_theme,
    resolve_theme_name,
)
from stressterm.ui import COLORS, StressTerminalApp


class TestThemes(unittest.TestCase):
    def test_all_themes_have_consistent_keys_and_unique_colors(self) -> None:
        base_keys = set(THEMES[DEFAULT_THEME].keys())
        for name in THEME_ORDER:
            palette = THEMES[name]
            self.assertEqual(set(palette.keys()), base_keys, f"Key mismatch in theme {name}")
            values = [v.lower() for v in palette.values()]
            self.assertEqual(
                len(values),
                len(set(values)),
                f"Duplicate hex colors in theme {name} would break lossless live switching",
            )

    def test_resolve_theme_name_dark_flag_and_colorref(self) -> None:
        self.assertEqual(resolve_theme_name("Apple"), "apple")
        self.assertEqual(resolve_theme_name("CLAUDE"), "claude")
        self.assertEqual(resolve_theme_name("Obsidian"), "obsidian")
        self.assertEqual(resolve_theme_name("unknown"), DEFAULT_THEME)
        self.assertFalse(is_dark_theme("apple"))
        self.assertFalse(is_dark_theme("claude"))
        self.assertTrue(is_dark_theme("obsidian"))
        self.assertEqual(hex_to_colorref("#eaedf2"), 0x00F2EDEA)

    def test_live_theme_switch_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "stressterm_config.json")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=cfg_path,
                    session_path=None,
                    session_dir=tmpdir,
                    initial_theme="apple",
                )
                self.assertEqual(app.current_theme, "apple")
                self.assertEqual(root.cget("bg").lower(), THEMES["apple"]["ground"].lower())
                self.assertEqual(app.term_text.cget("bg").lower(), THEMES["apple"]["term_bg"].lower())

                for tid in ("claude", "obsidian", "apple"):
                    app.switch_theme(tid, persist=True)
                    root.update_idletasks()
                    self.assertEqual(app.current_theme, tid)
                    self.assertEqual(COLORS["accent"], THEMES[tid]["accent"])
                    self.assertEqual(root.cget("bg").lower(), THEMES[tid]["ground"].lower())
                    self.assertEqual(app.term_text.cget("bg").lower(), THEMES[tid]["term_bg"].lower())

                app.switch_theme("claude", persist=True)
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved.get("theme"), "claude")
            finally:
                root.destroy()

            root2 = tk.Tk()
            root2.withdraw()
            try:
                app2 = StressTerminalApp(
                    root2,
                    config_path=cfg_path,
                    session_path=None,
                    session_dir=tmpdir,
                )
                self.assertEqual(app2.current_theme, "claude")
                self.assertEqual(root2.cget("bg").lower(), THEMES["claude"]["ground"].lower())
            finally:
                root2.destroy()


if __name__ == "__main__":
    unittest.main()
