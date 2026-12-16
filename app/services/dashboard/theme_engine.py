from __future__ import annotations

import re

from app.schemas.dashboard import ThemeConfig, ThemeMode

PRESET_THEMES: dict[str, ThemeConfig] = {
    "executive_dark": ThemeConfig(
        name="executive_dark",
        mode=ThemeMode.DARK,
        palette=["#38bdf8", "#818cf8", "#34d399", "#fbbf24", "#fb7185", "#a78bfa"],
        background_color="#0b1120",
        surface_color="#111827",
        border_color="#1f2937",
        text_primary="#f8fafc",
        text_secondary="#94a3b8",
        accent_color="#38bdf8",
    ),
    "corporate_light": ThemeConfig(
        name="corporate_light",
        mode=ThemeMode.LIGHT,
        palette=["#2563eb", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6"],
        background_color="#f8fafc",
        surface_color="#ffffff",
        border_color="#e2e8f0",
        text_primary="#0f172a",
        text_secondary="#64748b",
        accent_color="#2563eb",
    ),
    "emerald_gold": ThemeConfig(
        name="emerald_gold",
        mode=ThemeMode.DARK,
        palette=["#10b981", "#f59e0b", "#34d399", "#fbbf24", "#06b6d4", "#a3e635"],
        background_color="#071311",
        surface_color="#0d1f1b",
        border_color="#1b3a33",
        text_primary="#ecfdf5",
        text_secondary="#86efac",
        accent_color="#10b981",
    ),
    "editorial_minimal": ThemeConfig(
        name="editorial_minimal",
        mode=ThemeMode.EDITORIAL,
        palette=["#18181b", "#52525b", "#0d9488", "#d97706", "#e11d48", "#4f46e5"],
        background_color="#fafaf9",
        surface_color="#ffffff",
        border_color="#e7e5e4",
        text_primary="#1c1917",
        text_secondary="#78716c",
        accent_color="#0d9488",
        card_radius_px=8,
    ),
    "sunset_neon": ThemeConfig(
        name="sunset_neon",
        mode=ThemeMode.DARK,
        palette=["#f43f5e", "#fb923c", "#facc15", "#a855f7", "#22d3ee", "#ec4899"],
        background_color="#110918",
        surface_color="#1b1026",
        border_color="#2e1b42",
        text_primary="#fdf4ff",
        text_secondary="#c4b5fd",
        accent_color="#f43f5e",
    ),
}

_NAMED_COLORS: dict[str, str] = {
    "emerald": "#10b981",
    "green": "#22c55e",
    "gold": "#f59e0b",
    "amber": "#fbbf24",
    "yellow": "#eab308",
    "blue": "#3b82f6",
    "navy": "#1e3a8a",
    "cyan": "#06b6d4",
    "teal": "#14b8a6",
    "purple": "#8b5cf6",
    "violet": "#7c3aed",
    "indigo": "#6366f1",
    "pink": "#ec4899",
    "rose": "#f43f5e",
    "red": "#ef4444",
    "orange": "#f97316",
    "coral": "#fb7185",
    "slate": "#64748b",
    "monochrome": "#71717a",
}

_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b")


def resolve_theme_from_text(style_text: str | None, base: ThemeConfig | None = None) -> ThemeConfig:
    """Deterministically parse natural-language color & style hints into a ThemeConfig."""
    if not style_text or not style_text.strip():
        return (base or PRESET_THEMES["executive_dark"]).model_copy(deep=True)

    lower = style_text.lower()

    # 1. Pick base mode/preset
    theme = (base or PRESET_THEMES["executive_dark"]).model_copy(deep=True)
    if any(w in lower for w in ("light", "white", "clean", "bright", "corporate")):
        theme = PRESET_THEMES["corporate_light"].model_copy(deep=True)
    elif any(w in lower for w in ("editorial", "minimal", "paper", "print")):
        theme = PRESET_THEMES["editorial_minimal"].model_copy(deep=True)
    elif "emerald" in lower and "gold" in lower:
        theme = PRESET_THEMES["emerald_gold"].model_copy(deep=True)
    elif any(w in lower for w in ("sunset", "neon", "vibrant")):
        theme = PRESET_THEMES["sunset_neon"].model_copy(deep=True)
    elif "dark" in lower:
        theme = PRESET_THEMES["executive_dark"].model_copy(deep=True)

    # 2. Extract explicit hex codes
    custom_colors = _HEX_RE.findall(style_text)

    # 3. Extract named colors in order of appearance
    if not custom_colors:
        found: list[tuple[int, str]] = []
        for name, hex_code in _NAMED_COLORS.items():
            idx = lower.find(name)
            if idx != -1:
                found.append((idx, hex_code))
        found.sort(key=lambda item: item[0])
        custom_colors = [c for _, c in found]

    if custom_colors:
        # Prepend user-requested colors and keep remaining preset colors for multi-series fallback
        merged = list(dict.fromkeys(custom_colors + theme.palette))
        theme.palette = merged[:8]
        theme.accent_color = custom_colors[0]

    if "no grid" in lower or "hide grid" in lower or "minimalist" in lower:
        theme.show_gridlines = False
    if "sharp" in lower or "square" in lower:
        theme.card_radius_px = 4
    elif "rounded" in lower or "pill" in lower:
        theme.card_radius_px = 20
    if "top legend" in lower:
        theme.legend_position = "top"
    elif "hide legend" in lower or "no legend" in lower:
        theme.legend_position = "none"

    return theme
