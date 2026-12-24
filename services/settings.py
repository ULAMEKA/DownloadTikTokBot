"""Runtime policy, written atomically by the single polling process."""
import json
import os
from pathlib import Path

from utils.messages import DOWNLOAD_ERROR

PATH = Path("admin_settings.json")
PLATFORMS = {
    "tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube",
    "twitter": "X", "threads": "Threads",
    "vk": "VK", "pinterest": "Pinterest",
    "bluesky": "Bluesky", "soundcloud": "SoundCloud",
}
RETIRED = {"facebook": "Facebook", "reddit": "Reddit", "vimeo": "Vimeo"}
SWITCHES = {
    "maintenance": "Техработы", "inline": "Inline", "preview": "Проверка ссылок",
    "music": "Распознавание", **PLATFORMS,
}
LIMITS = {
    "size": ("Исходник, МБ", (50, 100, 250, 500, 1000, 1500, 2000), 2000),
    "note": ("Кружок, с", (10, 15, 30, 45, 60), 60),
    "delay": ("Реклама, с", (0, 1, 3, 5, 10, 15), 5),
    "jobs": ("Задач на человека", (1, 2, 3, 4, 5), 2),
}
values = {}


def get(key):
    default = LIMITS[key][2] if key in LIMITS else key != "maintenance"
    return values.get(key, default)


def valid(key, value):
    if key in SWITCHES:
        return isinstance(value, bool)
    if key in LIMITS:
        return type(value) is int and value in LIMITS[key][1]
    return key.startswith("notice_") and key[7:] in PLATFORMS and isinstance(value, str) and len(value) <= 180


def load():
    values.clear()
    if PATH.exists():
        saved = json.loads(PATH.read_text(encoding="utf-8"))
        for platform in RETIRED:
            saved.pop(platform, None)
            saved.pop("notice_" + platform, None)
        if not all(valid(key, value) for key, value in saved.items()):
            raise ValueError("Некорректные настройки бота")
        values.update(saved)


def change(key, value):
    if not valid(key, value):
        raise ValueError("Недопустимая настройка")
    temp = PATH.with_suffix(".tmp")
    temp.write_text(json.dumps({**values, key: value}, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, PATH)
    values[key] = value


def source_limit():
    return get("size") * 1_000_000


def blocked(platform="", *, inline=False, music=False):
    if get("maintenance"):
        return "Бот на техническом обслуживании. Попробуйте позже."
    if inline and platform == "youtube":
        return "YouTube и Shorts доступны только в личке с ботом."
    if inline and not get("inline"):
        return "Inline-режим временно отключён."
    if music and not get("music"):
        return "Распознавание музыки временно отключено."
    if platform in RETIRED:
        return DOWNLOAD_ERROR
    if platform in PLATFORMS and not get(platform):
        return values.get("notice_" + platform) or f"{PLATFORMS[platform]} временно недоступен."
    return ""
