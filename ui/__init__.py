"""Agy WeChat Bridge 桌面客户端 UI 包。"""

from __future__ import annotations

from pathlib import Path

PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "BG": "#121419",
        "SURFACE": "#1b1e25",
        "SURFACE_ALT": "#252933",
        "INPUT_BG": "#161920",
        "LOG_BG": "#101217",
        "BORDER": "#2e3340",
        "TEXT": "#e6e8ee",
        "MUTED": "#8b93a7",
        "PRIMARY": "#07c160",
        "PRIMARY_HOVER": "#06ad56",
        "PRIMARY_TEXT": "#ffffff",
        "DANGER": "#e5484d",
        "DANGER_HOVER": "#cc3d42",
        "SELECTION": "rgba(7, 193, 96, 0.20)",
        "SCROLL": "#3a4050",
        "OK": "#3ddc84",
        "OK_BG": "rgba(7, 193, 96, 0.16)",
        "WARN": "#f5a524",
        "WARN_BG": "rgba(245, 165, 36, 0.16)",
        "ERR": "#ff6b6b",
        "ERR_BG": "rgba(229, 72, 77, 0.18)",
        "BUSY": "#60a5fa",
        "BUSY_BG": "rgba(59, 130, 246, 0.18)",
    },
    "light": {
        "BG": "#f3f5f8",
        "SURFACE": "#ffffff",
        "SURFACE_ALT": "#eef1f5",
        "INPUT_BG": "#ffffff",
        "LOG_BG": "#fafbfc",
        "BORDER": "#dde2ea",
        "TEXT": "#1f2430",
        "MUTED": "#6b7385",
        "PRIMARY": "#07c160",
        "PRIMARY_HOVER": "#06ad56",
        "PRIMARY_TEXT": "#ffffff",
        "DANGER": "#e5484d",
        "DANGER_HOVER": "#cc3d42",
        "SELECTION": "rgba(7, 193, 96, 0.14)",
        "SCROLL": "#c8ced8",
        "OK": "#058a45",
        "OK_BG": "rgba(7, 193, 96, 0.12)",
        "WARN": "#b26a00",
        "WARN_BG": "rgba(245, 165, 36, 0.16)",
        "ERR": "#c62828",
        "ERR_BG": "rgba(229, 72, 77, 0.12)",
        "BUSY": "#1d4ed8",
        "BUSY_BG": "rgba(59, 130, 246, 0.12)",
    },
}


def load_stylesheet(theme: str = "dark") -> str:
    """读取 styles.qss 并替换 {{TOKEN}} 调色板占位符。"""
    palette = PALETTES.get(theme, PALETTES["dark"])
    path = Path(__file__).resolve().parent / "styles.qss"
    try:
        qss = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for key, value in palette.items():
        qss = qss.replace("{{" + key + "}}", value)
    return qss
