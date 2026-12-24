"""Application configuration loaded from environment variables with safe defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple, Union

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int_list(value: str | None) -> List[int]:
    if not value:
        return []
    ids: List[int] = []
    for raw in value.split(","):
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            ids.append(int(cleaned))
        except ValueError:
            continue
    return ids


def normalize_channel(raw_channel: str, fallback_url: str = "") -> Tuple[Union[str, int], str]:
    """Normalize a Telegram channel reference into (chat_id_for_api, public_url)."""
    value = (raw_channel or "").strip()
    if not value:
        return "@txttospeechali", fallback_url or "https://t.me/txttospeechali"

    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.lower().startswith(prefix):
            slug = value[len(prefix):].strip().strip("/")
            if slug and not slug.startswith("+") and not slug.lower().startswith("joinchat"):
                username = slug.split("/")[0].lstrip("@")
                return f"@{username}", f"https://t.me/{username}"
            return value, value

    if value.lstrip("-").isdigit():
        return int(value), fallback_url or "https://t.me/txttospeechali"

    username = value.lstrip("@")
    return f"@{username}", f"https://t.me/{username}"


@dataclass(frozen=True)
class Config:
    bot_username: str
    telegram_bot_token: str
    elevenlabs_api_key: str
    elevenlabs_base_url: str
    required_channel: str
    required_channel_url: str
    forced_sub_enabled: bool
    admin_ids: Tuple[int, ...]
    admin_web_user: str
    admin_web_password: str
    admin_web_token: str
    admin_setup_key: str
    data_dir: Path
    db_path: Path
    port: int
    default_model_id: str
    default_voice_id: str
    max_text_length: int
    tts_chunk_size: int
    tts_output_format: str
    request_timeout: int


def load_config() -> Config:
    data_dir = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
    db_path = Path(os.getenv("DB_PATH", str(data_dir / "bot.db")))

    raw_channel = os.getenv("REQUIRED_CHANNEL", "@txttospeechali").strip() or "@txttospeechali"
    fallback_url = os.getenv("REQUIRED_CHANNEL_URL", "https://t.me/txttospeechali").strip()
    _, channel_url = normalize_channel(raw_channel, fallback_url)

    admin_web_password = os.getenv("ADMIN_WEB_PASSWORD", "AliTTSAdmin2026!")
    admin_web_token = os.getenv("ADMIN_WEB_TOKEN", "ali-tts-admin-token-2026")
    admin_setup_key = os.getenv("ADMIN_SETUP_KEY", admin_web_password)

    return Config(
        bot_username=os.getenv("BOT_USERNAME", "Ali_conv_txt_to_voix_bot").lstrip("@"),
        telegram_bot_token=os.getenv(
            "TELEGRAM_BOT_TOKEN",
            "9126953903:AAFBr23nSB4NQqvL9hUNoVglrBm9oYCKr94",
        ).strip(),
        elevenlabs_api_key=os.getenv(
            "ELEVENLABS_API_KEY",
            "sk_023644be18e2bec1ddf1f749ef5b6ba4f9257f574f9d04a2",
        ).strip(),
        elevenlabs_base_url=os.getenv("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/"),
        required_channel=raw_channel,
        required_channel_url=channel_url,
        forced_sub_enabled=_parse_bool(os.getenv("FORCED_SUB_ENABLED"), default=True),
        admin_ids=tuple(_parse_int_list(os.getenv("ADMIN_IDS", ""))),
        admin_web_user=os.getenv("ADMIN_WEB_USER", "admin"),
        admin_web_password=admin_web_password,
        admin_web_token=admin_web_token,
        admin_setup_key=admin_setup_key,
        data_dir=data_dir,
        db_path=db_path,
        port=int(os.getenv("PORT", "10000")),
        default_model_id=os.getenv("DEFAULT_MODEL_ID", "eleven_multilingual_v2"),
        default_voice_id=os.getenv("DEFAULT_VOICE_ID", ""),
        max_text_length=int(os.getenv("MAX_TEXT_LENGTH", "10000")),
        tts_chunk_size=int(os.getenv("TTS_CHUNK_SIZE", "2500")),
        tts_output_format=os.getenv("TTS_OUTPUT_FORMAT", "mp3_44100_128"),
        request_timeout=int(os.getenv("REQUEST_TIMEOUT", "60")),
    )
