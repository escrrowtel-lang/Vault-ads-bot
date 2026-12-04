"""Admin-owned Gemini key pool for AI replies (premium plans only).

Up to MAX_KEYS keys are stored encrypted in the admin's settings. Requests are spread
round-robin across the keys, so one key does not carry all the load. A key that gets a
rate limit (HTTP 429) is skipped for COOLDOWN_429 seconds.
"""
import json
import logging
import os
import time

import httpx
from cryptography.fernet import Fernet, InvalidToken

import subscriptions as subs_core

log = logging.getLogger("ai-pool")

MAX_KEYS = 3
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")  # change with env if Google retires this model
GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
COOLDOWN_429 = 60
SETTING_KEY = "gemini_keys"

_fernet_obj = None
_rr = {"next": 0}
_cooling: dict[str, float] = {}


def _fernet() -> Fernet:
    # Read the key on first use: bot.py imports this module before load_dotenv() runs.
    global _fernet_obj
    if _fernet_obj is None:
        _fernet_obj = Fernet(os.environ["FERNET_KEY"].encode())
    return _fernet_obj


def mask(key: str) -> str:
    return f"{key[:6]}…{key[-4:]}" if len(key) > 12 else "set"


async def get_keys() -> list[str]:
    if not subs_core.STORE:
        return []
    raw = await subs_core.run(subs_core.STORE.get_setting, SETTING_KEY)
    if not raw:
        return []
    try:
        blobs = json.loads(raw)
    except ValueError:
        return []
    keys = []
    for blob in blobs[:MAX_KEYS]:
        try:
            keys.append(_fernet().decrypt(blob.encode()).decode())
        except InvalidToken:
            log.warning("A stored Gemini key cannot be decrypted; it is skipped")
    return keys


async def set_keys(keys: list[str]) -> None:
    blobs = [_fernet().encrypt(k.encode()).decode() for k in keys[:MAX_KEYS]]
    await subs_core.run(subs_core.STORE.set_setting, SETTING_KEY, json.dumps(blobs))


async def pick_key() -> str | None:
    """Next key in round-robin order, skipping keys that are cooling down."""
    keys = await get_keys()
    if not keys:
        return None
    now = time.monotonic()
    n = len(keys)
    for step in range(n):
        idx = (_rr["next"] + step) % n
        if _cooling.get(keys[idx], 0.0) <= now:
            _rr["next"] = (idx + 1) % n
            return keys[idx]
    # Every key is cooling down: use the next one anyway, Google will answer or refuse.
    idx = _rr["next"] % n
    _rr["next"] = (idx + 1) % n
    return keys[idx]


async def gemini_chat(api_key: str, system: str, messages: list) -> str:
    contents = [
        {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
        for m in messages
    ]
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 160, "temperature": 0.4},
    }
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(GEMINI_GENERATE_URL.format(model=GEMINI_MODEL),
                         headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                         json=payload)
    if r.status_code == 429:
        _cooling[api_key] = time.monotonic() + COOLDOWN_429
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


async def key_valid(api_key: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(GEMINI_MODELS_URL, headers={"x-goog-api-key": api_key})
        return r.status_code == 200
    except httpx.HTTPError:
        return False
