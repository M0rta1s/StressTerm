"""High-contrast Studio & Editorial theme definitions for StressTerm.

Architecture (oil-ui Surfaces over Borders + Editorial Contrast):
- apple:      Apple Studio (Porcelain light shell #eaedf2/#ffffff + Obsidian console #0d1017 + Apple Blue #0071e3)
- claude:     Claude Atelier (Warm oat shell #efeae0/#faf8f4 + Warm charcoal console #141311 + Terracotta #c96a4b)
- obsidian:   Obsidian Pro (Deep studio dark #0e1015/#161922 + Pure ink console #090b0f + Ice Blue #38bdf8)
"""

from __future__ import annotations

DEFAULT_THEME = "apple"

THEME_ORDER: tuple[str, ...] = ("apple", "claude", "obsidian")

THEME_LABELS: dict[str, str] = {
    "apple": "Apple",
    "claude": "Claude",
    "obsidian": "Obsidian",
}

THEME_IS_DARK: dict[str, bool] = {
    "apple": False,
    "claude": False,
    "obsidian": True,
}

THEMES: dict[str, dict[str, str]] = {
    # 1. Apple Studio: Porcelain architectural shell + Obsidian precision terminal stage
    "apple": {
        # Shell surfaces (Surfaces over Borders)
        "ground": "#eaedf2",
        "surface": "#ffffff",
        "surface_alt": "#f5f6f8",
        "surface_hover": "#e7eaf0",
        "seg_bg": "#e4e7ec",
        "bg": "#fcfcfd",
        "input_bg": "#f2f4f7",
        "border": "#e2e5eb",
        "border_strong": "#cbd1dc",
        # Shell typography
        "text": "#0f172a",
        "text_secondary": "#475569",
        "text_muted": "#8b95a5",
        "placeholder": "#9aa3b2",
        # Single disciplined primary accent (ONLY for primary CTA & progress)
        "accent": "#0071e3",
        "accent_hover": "#0077ed",
        "accent_dark": "#005bb5",
        "accent_fg": "#fefefe",
        "accent_bg": "#e8f2ff",
        # Semantic status colors (soft refined tints)
        "green": "#15803d",
        "green_bg": "#e8f8ee",
        "green_hover": "#d4f2df",
        "green_border": "#b5e4c7",
        "red": "#dc2626",
        "red_bg": "#feeceb",
        "red_hover": "#fdd8d6",
        "red_border": "#f7bfbc",
        "amber": "#b45309",
        "amber_bg": "#fef4e6",
        "amber_hover": "#fce7cc",
        "amber_border": "#f5d0a1",
        "select_bg": "#dbeafe",
        "flash_bg": "#fef3c7",
        "tx": "#6366f1",
        "stderr": "#c92a2a",
        "anom_line": "#7f1d1d",
        # High-contrast Obsidian Terminal Stage (Visual Hero)
        "term_bg": "#0d1017",
        "term_chrome": "#141923",
        "term_fg": "#e6edf3",
        "term_muted": "#6e7681",
        "term_accent": "#60a5fa",
        "term_stderr": "#fb7185",
        "term_anom_fg": "#fda4af",
        "term_anom_bg": "#2c1219",
        "term_watch": "#fbbf24",
        "term_tx": "#a78bfa",
        "term_select": "#1e3a5f",
        "term_flash": "#3b2e13",
    },
    # 2. Claude Atelier: Warm Oat/Ivory editorial shell + Warm Charcoal console
    "claude": {
        "ground": "#ede7dc",
        "surface": "#faf8f4",
        "surface_alt": "#f3eee5",
        "surface_hover": "#e6dfd2",
        "seg_bg": "#e4dccf",
        "bg": "#fdfcfa",
        "input_bg": "#f2ede4",
        "border": "#e3dbd0",
        "border_strong": "#cfc5b6",
        "text": "#181715",
        "text_secondary": "#4a4741",
        "text_muted": "#878177",
        "placeholder": "#a19b90",
        "accent": "#c96a4b",
        "accent_hover": "#d6795b",
        "accent_dark": "#a65136",
        "accent_fg": "#fefefe",
        "accent_bg": "#f7e6df",
        "green": "#2b7a4b",
        "green_bg": "#e6f4eb",
        "green_hover": "#d3ebd9",
        "green_border": "#b2d9bf",
        "red": "#c43e3e",
        "red_bg": "#fae9e9",
        "red_hover": "#f5d5d5",
        "red_border": "#e8b4b4",
        "amber": "#a66314",
        "amber_bg": "#f9efde",
        "amber_hover": "#f2e1c4",
        "amber_border": "#e3c492",
        "select_bg": "#f0dcd3",
        "flash_bg": "#f8e4c5",
        "tx": "#2f8575",
        "stderr": "#b83535",
        "anom_line": "#7a2323",
        # Warm Charcoal Console Stage
        "term_bg": "#141311",
        "term_chrome": "#1c1a17",
        "term_fg": "#f0ece4",
        "term_muted": "#857f74",
        "term_accent": "#e08d72",
        "term_stderr": "#f27474",
        "term_anom_fg": "#f7a8a8",
        "term_anom_bg": "#2e1615",
        "term_watch": "#eab354",
        "term_tx": "#5db8a6",
        "term_select": "#3d2b24",
        "term_flash": "#3f3016",
    },
    # 3. Obsidian Pro: Calm dark studio workstation (zero neon clutter)
    "obsidian": {
        "ground": "#0d0f14",
        "surface": "#151821",
        "surface_alt": "#1b1f2b",
        "surface_hover": "#252a3a",
        "seg_bg": "#10131b",
        "bg": "#12151e",
        "input_bg": "#101219",
        "border": "#242938",
        "border_strong": "#353c52",
        "text": "#f1f5f9",
        "text_secondary": "#b4bfd0",
        "text_muted": "#727e94",
        "placeholder": "#545f75",
        "accent": "#38bdf8",
        "accent_hover": "#60ccfa",
        "accent_dark": "#0ea5e9",
        "accent_fg": "#070a0f",
        "accent_bg": "#112638",
        "green": "#34d399",
        "green_bg": "#0f2b22",
        "green_hover": "#163d30",
        "green_border": "#226b53",
        "red": "#fb7185",
        "red_bg": "#31131b",
        "red_hover": "#451b26",
        "red_border": "#8c2c42",
        "amber": "#fbbf24",
        "amber_bg": "#2e240c",
        "amber_hover": "#403212",
        "amber_border": "#85651b",
        "select_bg": "#1d3552",
        "flash_bg": "#3a2d12",
        "tx": "#a78bfa",
        "stderr": "#fca5a5",
        "anom_line": "#fecdd3",
        # Deep Ink Console Stage
        "term_bg": "#080a0f",
        "term_chrome": "#0f121a",
        "term_fg": "#eef2f6",
        "term_muted": "#647084",
        "term_accent": "#56c8fa",
        "term_stderr": "#f87171",
        "term_anom_fg": "#fda4af",
        "term_anom_bg": "#2b1017",
        "term_watch": "#fcd34d",
        "term_tx": "#c4b5fd",
        "term_select": "#1a3350",
        "term_flash": "#3b2c10",
    },
}


def resolve_theme_name(name: str | None) -> str:
    """Normalize a theme identifier, falling back to DEFAULT_THEME."""
    if not name:
        return DEFAULT_THEME
    key = str(name).strip().lower().replace(" ", "_")
    if key in THEMES:
        return key
    for tid, label in THEME_LABELS.items():
        if label.lower() == str(name).strip().lower():
            return tid
    return DEFAULT_THEME


def is_dark_theme(name: str | None) -> bool:
    return THEME_IS_DARK.get(resolve_theme_name(name), False)


def build_button_palettes(colors: dict[str, str]) -> dict[str, tuple[str, str, str, str, str]]:
    """Build flat borderless Apple/Studio button palettes (bg, fg, hover_bg, press_bg, border)."""
    return {
        "primary": (colors["accent"], colors["accent_fg"], colors["accent_hover"], colors["accent_dark"], colors["accent"]),
        "secondary": (colors["surface_alt"], colors["text"], colors["surface_hover"], colors["border"], colors["surface_alt"]),
        "ghost": (colors["surface"], colors["text_secondary"], colors["surface_alt"], colors["surface_hover"], colors["surface"]),
        "warning": (colors["amber_bg"], colors["amber"], colors["amber_hover"], colors["amber_bg"], colors["amber_bg"]),
        "danger": (colors["red_bg"], colors["red"], colors["red_hover"], colors["red_bg"], colors["red_bg"]),
        "success": (colors["green_bg"], colors["green"], colors["green_hover"], colors["green_bg"], colors["green_bg"]),
    }


def hex_to_colorref(hex_color: str) -> int:
    """Convert #RRGGBB hex string to Windows COLORREF (0x00BBGGRR)."""
    h = hex_color.lstrip("#")
    r = int(h[0:2], 16)
    g = int(h[2:4], 16)
    b = int(h[4:6], 16)
    return (b << 16) | (g << 8) | r
