"""Configuration : réglages saisis dans l'application (data/settings.json), puis .env en secours."""
from __future__ import annotations

import json
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_DIR = ROOT / "config"
CRITERIA_PATH = CONFIG_DIR / "criteria.yaml"
PROFILE_PATH = DATA_DIR / "profile.json"
SETTINGS_PATH = DATA_DIR / "settings.json"
CV_PATH = DATA_DIR / "cv.pdf"
LETTERS_DIR = DATA_DIR / "lettres"
DB_PATH = DATA_DIR / "jobpilot.db"

DATA_DIR.mkdir(exist_ok=True)
LETTERS_DIR.mkdir(exist_ok=True)
load_dotenv(ROOT / ".env")

DEFAULTS = {
    "LLM_BACKEND": "auto",            # auto | claude_code | api
    "SCORING_MODEL": "claude-haiku-5-5",
    "PROFILE_MODEL": "claude-sonnet-5-5",
    "LETTER_MODEL": "claude-sonnet-5-5",
    "COLLECT_TIMES": "08:00,13:00,18:00",
    "PORT": "8765",
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "465",
    "IMAP_HOST": "imap.gmail.com",
    "AUTO_SEND": "1",
    "MAX_EMAILS_DAY": "100",         # plafond final après montée en charge
    "RAMP_START": "30",              # envois/jour la 1re semaine
    "RAMP_STEP": "20",               # +N envois/jour chaque semaine
    "SEND_HOURS": "08:30-18:30",
    "SEND_WEEKDAYS_ONLY": "1",
    "LETTERS_PER_RUN": "20",
    "SKIP_SCORING": "1",   # demandé : postuler à toutes les offres de comptabilité, sans tri
    "FOLLOWUP_DAYS": "10",
    "RECAP_TIME": "19:00",
    "FT_AUTO": "1",
    "SPONT_AUTO": "1",
    "SITE_AUTO": "1",
    "SITE_MAX_DAY": "30",
    "HELLOWORK_AUTO": "1",
    "METEOJOB_AUTO": "1",
    "LETTER_IA": "0",
    "SITE_AI_MAX_DAY": "60",
    "SPONT_SEARCH_MAX_DAY": "15",
    "APEC_AUTO": "0",
    "SITE_SKIP_DOMAINS": "apec.fr,cadremploi.fr,indeed.com",
    "SPONT_MAX_DAY": "30",
    "SPONT_ENRICH_PER_RUN": "6",
    "FT_MAX_DAY": "60",
    # mises à jour publiées sur la page de téléchargement GitHub
    "UPDATE_URL": "https://raw.githubusercontent.com/xDraysiix/jobpilot/main/updates/version.json",
    "FT_HEADLESS": "1",
    "FT_INTERVAL_MIN": "4",
    "FT_HOURS": "08:00-20:00",
    "FT_RAMP_START": "60",
    "FT_RAMP_STEP": "20",
}


def load_settings() -> dict:
    if SETTINGS_PATH.exists():
        try:
            return json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_settings(values: dict) -> dict:
    current = load_settings()
    for k, v in values.items():
        if v is None:
            continue
        current[k] = str(v).strip()
    SETTINGS_PATH.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return current


def env(name: str, default: str = "") -> str:
    val = load_settings().get(name)
    if val not in (None, ""):
        return str(val).strip()
    val = os.getenv(name)
    if val not in (None, ""):
        return val.strip()
    return DEFAULTS.get(name, default)


def env_int(name: str, default: int = 0) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def load_criteria() -> dict:
    with open(CRITERIA_PATH, encoding="utf-8-sig") as f:
        return yaml.safe_load(f)


def save_criteria(data: dict) -> None:
    with open(CRITERIA_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
