"""ElevenLabs REST API v1 client, voice/model caching, and safe text chunking."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from config import Config

logger = logging.getLogger(__name__)

PRESET_MODELS: List[Dict[str, Any]] = [
    {
        "model_id": "eleven_multilingual_v2",
        "name": "Multilingual v2",
        "description": "أفضل جودة وتعبير، يدعم العربية و29 لغة",
        "maximum_text_length_per_request": 10000,
        "can_use_style": True,
        "can_use_speaker_boost": True,
        "preset": True,
    },
    {
        "model_id": "eleven_flash_v2_5",
        "name": "Flash v2.5",
        "description": "فائق السرعة وبتكلفة أقل (32 لغة بينها العربية)",
        "maximum_text_length_per_request": 40000,
        "can_use_style": False,
        "can_use_speaker_boost": True,
        "preset": True,
    },
    {
        "model_id": "eleven_turbo_v2_5",
        "name": "Turbo v2.5",
        "description": "توازن ممتاز بين السرعة والجودة (32 لغة)",
        "maximum_text_length_per_request": 40000,
        "can_use_style": False,
        "can_use_speaker_boost": True,
        "preset": True,
    },
]

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\u061F\u061B\u060C])\s+")


class ElevenLabsError(Exception):
    """Structured error raised when an ElevenLabs API request fails."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        code: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def chunk_text(text: str, max_chars: int = 2500) -> List[str]:
    """Split long text into safe TTS chunks along paragraph, sentence, or word boundaries."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if max_chars < 50:
        max_chars = 50
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: List[str] = []
    remaining = cleaned

    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining.strip())
            break

        window = remaining[:max_chars]
        split_idx = -1

        # 1. Paragraph break
        idx = window.rfind("\n\n")
        if idx >= max_chars // 3:
            split_idx = idx + 2

        # 2. Line break
        if split_idx == -1:
            idx = window.rfind("\n")
            if idx >= max_chars // 3:
                split_idx = idx + 1

        # 3. Sentence or clause punctuation
        if split_idx == -1:
            matches = list(_SENTENCE_SPLIT_RE.finditer(window))
            for m in reversed(matches):
                if m.start() >= max_chars // 4:
                    split_idx = m.end()
                    break

        # 4. Whitespace boundary
        if split_idx == -1:
            idx = window.rfind(" ")
            if idx >= max_chars // 4:
                split_idx = idx + 1

        # 5. Hard slice fallback for unbroken tokens
        if split_idx <= 0:
            split_idx = max_chars

        piece = remaining[:split_idx].strip()
        if piece:
            chunks.append(piece)
        remaining = remaining[split_idx:].lstrip()

    return chunks


class ElevenLabsService:
    """Thread-safe wrapper around ElevenLabs REST API v1."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.base_url = config.elevenlabs_base_url
        self._session = requests.Session()
        self._session.headers.update(
            {
                "xi-api-key": config.elevenlabs_api_key,
                "Accept": "application/json",
            }
        )
        self._cache_lock = threading.RLock()
        self._voices_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._models_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"xi-api-key": self.config.elevenlabs_api_key}
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _extract_error(resp: requests.Response) -> ElevenLabsError:
        status = resp.status_code
        code = ""
        message = f"HTTP {status}"
        try:
            payload = resp.json()
            detail = payload.get("detail", payload)
            if isinstance(detail, dict):
                code = str(detail.get("code") or detail.get("status") or "")
                message = str(detail.get("message") or detail.get("type") or message)
            elif isinstance(detail, str) and detail.strip():
                message = detail.strip()
        except Exception:
            if resp.text:
                message = resp.text.strip()[:250]
        return ElevenLabsError(message=message, status_code=status, code=code)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        try:
            resp = self._session.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                headers=self._headers(headers),
                timeout=timeout or self.config.request_timeout,
            )
        except requests.RequestException as exc:
            raise ElevenLabsError(f"Network error contacting ElevenLabs: {exc}") from exc

        if resp.status_code >= 400:
            raise self._extract_error(resp)
        return resp

    # --- Voices & Models ---

    def list_voices(self, force_refresh: bool = False, ttl: int = 600) -> List[Dict[str, Any]]:
        now = time.time()
        with self._cache_lock:
            ts, cached = self._voices_cache
            if not force_refresh and cached and (now - ts) < ttl:
                return list(cached)

        resp = self._request("GET", "/v1/voices", timeout=25)
        raw_voices = resp.json().get("voices", [])
        voices: List[Dict[str, Any]] = []
        for v in raw_voices:
            voices.append(
                {
                    "voice_id": v.get("voice_id", ""),
                    "name": v.get("name", "Unknown Voice"),
                    "category": v.get("category", "premade"),
                    "description": v.get("description") or "",
                    "preview_url": v.get("preview_url") or "",
                    "labels": v.get("labels") or {},
                    "settings": v.get("settings") or {},
                }
            )

        with self._cache_lock:
            self._voices_cache = (now, voices)
        return list(voices)

    def get_voice_by_id(self, voice_id: str) -> Optional[Dict[str, Any]]:
        if not voice_id:
            return None
        for v in self.list_voices():
            if v["voice_id"] == voice_id:
                return v
        return None

    def resolve_default_voice(self) -> Tuple[str, str]:
        """Return (voice_id, voice_name) using configured default or first available voice."""
        voices = self.list_voices()
        if self.config.default_voice_id:
            for v in voices:
                if v["voice_id"] == self.config.default_voice_id:
                    return v["voice_id"], v["name"]
            return self.config.default_voice_id, "Default Voice"
        if voices:
            return voices[0]["voice_id"], voices[0]["name"]
        return "21m00Tcm4TlvDq8ikWAM", "Rachel"

    def list_models(self, force_refresh: bool = False, ttl: int = 1800) -> List[Dict[str, Any]]:
        now = time.time()
        with self._cache_lock:
            ts, cached = self._models_cache
            if not force_refresh and cached and (now - ts) < ttl:
                return list(cached)

        merged: Dict[str, Dict[str, Any]] = {
            m["model_id"]: dict(m) for m in PRESET_MODELS
        }
        try:
            resp = self._request("GET", "/v1/models", timeout=25)
            api_models = resp.json()
            if isinstance(api_models, list):
                for m in api_models:
                    if not m.get("can_do_text_to_speech", True):
                        continue
                    mid = m.get("model_id")
                    if not mid:
                        continue
                    preset = merged.get(mid, {})
                    merged[mid] = {
                        "model_id": mid,
                        "name": m.get("name") or preset.get("name") or mid,
                        "description": preset.get("description") or m.get("description") or "",
                        "maximum_text_length_per_request": m.get(
                            "maximum_text_length_per_request",
                            preset.get("maximum_text_length_per_request", 5000),
                        ),
                        "can_use_style": m.get("can_use_style", preset.get("can_use_style", True)),
                        "can_use_speaker_boost": m.get(
                            "can_use_speaker_boost", preset.get("can_use_speaker_boost", True)
                        ),
                        "languages_count": len(m.get("languages") or []),
                        "token_cost_factor": m.get("token_cost_factor", 1.0),
                        "preset": bool(preset.get("preset", False)),
                    }
        except ElevenLabsError as exc:
            logger.warning("Could not fetch /v1/models (using presets): %s", exc.message)

        # Put presets first in defined order, then remaining API models
        preset_ids = [m["model_id"] for m in PRESET_MODELS]
        ordered: List[Dict[str, Any]] = [merged[mid] for mid in preset_ids if mid in merged]
        for mid, model in merged.items():
            if mid not in preset_ids:
                ordered.append(model)

        with self._cache_lock:
            self._models_cache = (now, ordered)
        return list(ordered)

    def get_model_info(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in self.list_models():
            if m["model_id"] == model_id:
                return m
        return None

    # --- Text-to-Speech ---

    def text_to_speech(
        self,
        *,
        text: str,
        voice_id: str,
        model_id: str,
        stability: float = 0.5,
        similarity_boost: float = 0.75,
        style: float = 0.0,
        use_speaker_boost: bool = True,
        output_format: Optional[str] = None,
    ) -> Tuple[bytes, int]:
        """Convert text to MP3 audio bytes and return (audio_bytes, char_count)."""
        payload: Dict[str, Any] = {
            "text": text,
            "model_id": model_id or self.config.default_model_id,
            "voice_settings": {
                "stability": round(max(0.0, min(1.0, stability)), 2),
                "similarity_boost": round(max(0.0, min(1.0, similarity_boost)), 2),
                "style": round(max(0.0, min(1.0, style)), 2),
                "use_speaker_boost": bool(use_speaker_boost),
            },
        }
        fmt = output_format or self.config.tts_output_format
        resp = self._request(
            "POST",
            f"/v1/text-to-speech/{voice_id}",
            params={"output_format": fmt},
            json_body=payload,
            headers={"Accept": "audio/mpeg", "Content-Type": "application/json"},
            timeout=max(self.config.request_timeout, 60),
        )
        char_header = resp.headers.get("x-character-count")
        try:
            chars_used = int(char_header) if char_header is not None else len(text)
        except ValueError:
            chars_used = len(text)
        return resp.content, chars_used

    # --- User & Subscription ---

    def get_user_subscription(self) -> Dict[str, Any]:
        resp = self._request("GET", "/v1/user/subscription", timeout=20)
        data = resp.json()
        if isinstance(data, dict) and "subscription" in data and isinstance(data["subscription"], dict):
            return data["subscription"]
        return data if isinstance(data, dict) else {}

    def get_user_info(self) -> Dict[str, Any]:
        resp = self._request("GET", "/v1/user", timeout=20)
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def health_check(self) -> Dict[str, Any]:
        """Run a quick API health + quota check returning status, latency, and subscription summary."""
        start = time.perf_counter()
        result: Dict[str, Any] = {
            "ok": False,
            "latency_ms": 0,
            "tier": "unknown",
            "status": "unknown",
            "character_count": None,
            "character_limit": None,
            "remaining": None,
            "next_reset_unix": None,
            "voices_count": None,
            "error": "",
        }
        try:
            sub = self.get_user_subscription()
            elapsed = int((time.perf_counter() - start) * 1000)
            used = int(sub.get("character_count", 0) or 0)
            limit = int(sub.get("character_limit", 0) or 0)
            result.update(
                {
                    "ok": True,
                    "latency_ms": elapsed,
                    "tier": sub.get("tier", "free"),
                    "status": sub.get("status", "active"),
                    "character_count": used,
                    "character_limit": limit,
                    "remaining": max(0, limit - used),
                    "next_reset_unix": sub.get("next_character_count_reset_unix"),
                }
            )
            return result
        except ElevenLabsError as sub_err:
            # Fallback to /v1/voices in case API key lacks user_read scope
            try:
                voices = self.list_voices(force_refresh=True)
                elapsed = int((time.perf_counter() - start) * 1000)
                result.update(
                    {
                        "ok": True,
                        "latency_ms": elapsed,
                        "voices_count": len(voices),
                        "status": "limited_scope",
                        "error": f"Quota endpoint unavailable ({sub_err.message}), voices OK.",
                    }
                )
                return result
            except ElevenLabsError as voice_err:
                elapsed = int((time.perf_counter() - start) * 1000)
                result["latency_ms"] = elapsed
                result["error"] = voice_err.message
                return result
