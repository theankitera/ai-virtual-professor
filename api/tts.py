"""AI Virtual Professor voice: MadhurNeural (Indian male) via edge-tts.

PrabhatNeural wala purana Node implementation Microsoft ke naye
Sec-MS-GEC v2 check par fail hokar Google fallback par ja raha tha.
Ye Python function maintained edge-tts library use karta hai; agar
Edge kabhi fail ho to Google TTS fallback lesson ko rokta nahi.
Response header X-TTS-Provider batata hai asli awaaz kahan se aayi.
"""

import asyncio
import json
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

ALLOWED_VOICES = {
    "MadhurNeural": "hi-IN-MadhurNeural",
    "PrabhatNeural": "en-IN-PrabhatNeural",
    "NeerjaNeural": "en-IN-NeerjaNeural",
}
MAX_TEXT_CHARS = 700
CACHE_MAX = 80
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 40
_audio_cache = {}
_rate_buckets = {}


def _check_rate_limit(key):
    now = time.time()
    bucket = _rate_buckets.get(key)
    if not bucket or now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket = [now, 0]
        _rate_buckets[key] = bucket
    bucket[1] += 1
    return bucket[1] <= RATE_LIMIT_MAX


async def _synthesize_edge(text, voice_name):
    import edge_tts

    communicate = edge_tts.Communicate(
        text,
        ALLOWED_VOICES[voice_name],
        rate="-8%",
        pitch="-2Hz",
    )
    chunks = []

    async def collect():
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(chunk["data"])

    await asyncio.wait_for(collect(), timeout=14)
    audio = b"".join(chunks)
    if not audio:
        raise RuntimeError("Edge TTS returned no audio")
    return audio


def _synthesize_google(text):
    words = text.split()
    chunks = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if len(candidate) > 180 and current:
            chunks.append(current)
            current = word
        else:
            current = candidate
    if current:
        chunks.append(current)

    audios = []
    for chunk in chunks:
        url = (
            "https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=en-IN&q="
            + urllib.parse.quote(chunk)
        )
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0.0.0 Safari/537.36",
                "Referer": "https://translate.google.com/",
            },
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            audios.append(response.read())
    audio = b"".join(audios)
    if not audio:
        raise RuntimeError("Google TTS returned no audio")
    return audio


def synthesize(text, voice_name):
    try:
        return asyncio.run(_synthesize_edge(text, voice_name)), "edge-" + voice_name.lower()
    except Exception:
        return _synthesize_google(text), "google-fallback"


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._json(200, {"ok": True, "voice": "MadhurNeural"})

    def do_POST(self):
        ip = (self.headers.get("x-forwarded-for") or "").split(",")[0].strip() or "unknown"
        if not _check_rate_limit(ip):
            self._json(429, {"error": "rate_limited"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            body = {}
        text = " ".join(str(body.get("text") or "").split())[:MAX_TEXT_CHARS].strip()
        voice_name = body.get("voice") if body.get("voice") in ALLOWED_VOICES else "MadhurNeural"
        if not text:
            self._json(400, {"error": "text_required"})
            return

        cache_key = voice_name + "|" + text
        cached = _audio_cache.get(cache_key)
        if cached:
            audio, provider = cached
        else:
            try:
                audio, provider = synthesize(text, voice_name)
            except Exception:
                self._json(502, {"error": "tts_unavailable"})
                return
            _audio_cache[cache_key] = (audio, provider)
            if len(_audio_cache) > CACHE_MAX:
                _audio_cache.pop(next(iter(_audio_cache)))

        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-TTS-Provider", provider)
        self.end_headers()
        self.wfile.write(audio)

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass
