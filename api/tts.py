"""AI Virtual Professor voice: MadhurNeural (Indian male) via edge-tts.

PrabhatNeural wala purana Node implementation Microsoft ke naye
Sec-MS-GEC v2 check par fail hokar Google fallback par ja raha tha.
Ye Python function maintained edge-tts library use karta hai; agar
Edge kabhi fail ho to Google TTS fallback lesson ko rokta nahi.
Response header X-TTS-Provider batata hai asli awaaz kahan se aayi.
"""

import asyncio
import json
import re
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


def _clean_for_speech(text):
    # Board par dikhne wale markdown chinh professor bol na de:
    # **bold**, # heading, `code`, [link](url) aur chinhon ko
    # bolne layak shabdon mein badlo. Asli shabd nahi badalte.
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    # Board ke chinh bolne layak shabdon mein: teer, barabar, plus
    # aur aam sankshipt shabd professor akshar-akshar na bole.
    text = text.replace("->", " se ").replace("=>", " isliye ")
    # ">=" aur "<=" akela "=" badalne se pehle, warna chinh toot jayega.
    text = text.replace(">=", " bada ya barabar ").replace("<=", " chhota ya barabar ")
    text = text.replace("=", " barabar ").replace("+", " plus ")
    text = re.sub(r"\be\.g\.", "for example", text, flags=re.I)
    text = re.sub(r"\bi\.e\.", "matlab", text, flags=re.I)
    text = re.sub(r"\betc\.", "vagera", text, flags=re.I)
    text = re.sub(r"\bvs\.", "versus", text, flags=re.I)
    text = re.sub(r"\bapprox\.", "lagbhag", text, flags=re.I)
    text = re.sub(r"\bfig\.", "figure", text, flags=re.I)
    # Unicode board chinh bhi shabdon mein, warna professor inhe
    # chhod deta hai ya ajeeb bolta hai: barabar nahi, teer, guna,
    # bhaag, degree aur bullet.
    text = text.replace("≠", " barabar nahi hai ")
    text = text.replace("≤", " chhota ya barabar ").replace("≥", " bada ya barabar ")
    text = text.replace("→", " se ").replace("←", " se ").replace("↔", " aur ")
    text = text.replace("×", " guna ").replace("÷", " bhaag ").replace("−", " minus ")
    text = re.sub(r"°\s*C\b", " degree Celsius", text)
    text = re.sub(r"°\s*F\b", " degree Fahrenheit", text)
    text = text.replace("°", " degree ").replace("•", " ")
    # Bache chinh bhi shabdon mein: chhota/bada, slash, pipe, dollar, at.
    text = text.replace("<", " chhota hai ").replace(">", " bada hai ")
    text = text.replace("/", " by ").replace("|", " ya ")
    text = text.replace("@", " at ")
    # Ganit/board chinh: power, square root, plus-minus, infinity aur
    # Greek akshar (relational algebra ke sigma/pi, theta join) shabdon
    # mein, warna professor inhe chhod deta hai.
    text = re.sub(r"\^\s*(\d+)", r" power \1", text)
    text = text.replace("^", " power ").replace("√", " square root ")
    text = text.replace("±", " plus minus ").replace("∞", " infinity ")
    text = text.replace("∝", " proportional to ").replace("∈", " belongs to ")
    text = text.replace("∪", " union ").replace("∩", " intersection ")
    for symbol, word in (
        ("π", "pi"), ("σ", "sigma"), ("θ", "theta"), ("λ", "lambda"),
        ("α", "alpha"), ("β", "beta"), ("γ", "gamma"), ("δ", "delta"),
        ("Δ", "delta"), ("μ", "mu"), ("Ω", "omega"), ("φ", "phi"),
        ("ε", "epsilon"), ("ρ", "rho"),
    ):
        text = text.replace(symbol, " " + word + " ")
    # Fractions, square/cube aur logic chinh shabdon mein; Dr./Prof.
    # jaise sankshipt shabd professor akshar-akshar na bole.
    # Superscript ank power shabdon mein (x⁴, 10⁻³); akela ²/³ square/
    # cube hi rahe. Ye ²/³ wale replace se pehle chale, warna 10⁻³
    # ka ³ pehle cube ban kar power toot jata hai.
    _sup = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-"))

    def _sup_word(match):
        run = match.group(0)
        if run == "²":
            return " square "
        if run == "³":
            return " cube "
        return " power " + "".join(_sup[c] for c in run) + " "

    text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+", _sup_word, text)
    text = text.replace("½", " aadha ").replace("¼", " ek chauthai ")
    text = text.replace("¾", " teen chauthai ").replace("⅓", " ek tihai ")
    text = text.replace("²", " square ").replace("³", " cube ")
    text = text.replace("∀", " for all ").replace("∃", " exists ")
    text = text.replace("∴", " isliye ").replace("∵", " kyunki ")
    text = re.sub(r"\bDr\.", "Doctor", text)
    text = re.sub(r"\bProf\.", "Professor", text)
    text = re.sub(r"\bMr\.", "Mister", text)
    text = re.sub(r"\bMrs\.", "Missus", text)
    text = re.sub(r"\bNo\.(?=\s*\d)", "Number", text)
    # Approx/barabar ke roop, set theory aur calculus chinh bhi
    # shabdon mein: notes mein ≈, ⊂, ∑, ∫ aam hain aur professor
    # inhe bina bole aage badh jata tha.
    text = text.replace("≈", " lagbhag barabar ").replace("≡", " bilkul barabar ")
    text = text.replace("∼", " lagbhag ").replace("≅", " congruent ")
    text = text.replace("⊆", " subset ya barabar ").replace("⊂", " subset ")
    text = text.replace("⊇", " superset ya barabar ").replace("⊃", " superset ")
    text = text.replace("∅", " empty set ").replace("∑", " sum ")
    text = text.replace("∏", " product ").replace("∫", " integral ")
    text = text.replace("∂", " partial ").replace("∇", " nabla ")
    text = text.replace("∠", " angle ").replace("⊥", " perpendicular ")
    text = text.replace("∥", " parallel ")
    # Logic aur double-teer chinh shabdon mein; subscript ank aam
    # ankon mein taaki H2O / x1 jaise shabd professor sahi bole.
    text = text.replace("∧", " and ").replace("∨", " or ")
    text = text.replace("¬", " not ").replace("∉", " belongs nahi karta ")
    text = text.replace("⇒", " isliye ").replace("⇐", " kyunki ")
    text = text.replace("⇔", " barabar hai ").replace("↦", " se ")
    text = text.replace("⅔", " do tihai ").replace("⅕", " ek bata paanch ")
    for sub, digit in zip("₀₁₂₃₄₅₆₇₈₉", "0123456789"):
        text = text.replace(sub, digit)
    # Rs. rupees mein, aur tick/cross/taara/upar-neeche teer chinh
    # shabdon mein, warna professor inhe bina bole aage badh jata tha.
    text = re.sub(r"\bRs\.\s*(\d+(?:,\d+)*(?:\.\d+)?)", r"\1 rupees", text)
    text = text.replace("✓", " sahi ").replace("✔", " sahi ")
    text = text.replace("✗", " galat ").replace("✘", " galat ")
    text = text.replace("★", " star ").replace("↑", " upar ").replace("↓", " neeche ")
    # Section/paragraph/copyright jaise chinh aur Dept./Univ. jaise
    # sankshipt shabd bhi poore shabdon mein bolo.
    text = text.replace("§", " section ").replace("¶", " paragraph ")
    text = text.replace("©", " copyright ").replace("®", " registered ")
    text = text.replace("™", " trademark ").replace("⚠", " warning ")
    text = text.replace("☑", " sahi ").replace("☐", " khaali box ")
    text = text.replace("✅", " sahi ").replace("❌", " galat ")
    text = re.sub(r"\bDept\.", "Department", text)
    text = re.sub(r"\bUniv\.", "University", text)
    text = re.sub(r"\bGovt\.", "Government", text)
    text = re.sub(r"\bVol\.(?=\s*\d)", "Volume", text)
    text = re.sub(r"\bpp\.(?=\s*\d)", "pages", text)
    text = re.sub(r"\bet al\.", "aur saathi", text, flags=re.I)
    # Smart quotes/dash/ellipsis aam chinhon mein taaki rukna sahi aaye.
    text = text.replace("—", ", ").replace("–", ", ").replace("…", ".")
    text = text.replace("“", '"').replace("”", '"')
    text = text.replace("‘", "'").replace("’", "'").replace("\\", " ")
    text = re.sub(r"[*#`_~{}\[\]]+", " ", text)
    text = text.replace("&", " and ").replace("%", " percent ")
    # ₹100 ko "100 rupees" bolo, "rupees 100" nahi.
    text = re.sub(r"₹\s*(\d+(?:,\d+)*(?:\.\d+)?)", r"\1 rupees", text)
    text = text.replace("₹", " rupees ")
    # $100 / €100 / £100 bhi rakam pehle, currency baad mein bolo.
    for sign, word in (("$", "dollars"), ("€", "euros"), ("£", "pounds")):
        text = re.sub(re.escape(sign) + r"\s*(\d+(?:,\d+)*(?:\.\d+)?)",
                      r"\1 " + word, text)
        text = text.replace(sign, " " + word + " ")
    return " ".join(text.split())


def _trim_for_speech(text, limit=MAX_TEXT_CHARS):
    # Lambai seema par shabd beech mein na kate: aakhri poore shabd
    # tak rakho, taaki professor aadha shabd bolkar na ruke.
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].strip()
    return cut or text[:limit]


def _check_rate_limit(key):
    now = time.time()
    bucket = _rate_buckets.get(key)
    if not bucket or now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket = [now, 0]
        _rate_buckets[key] = bucket
    bucket[1] += 1
    return bucket[1] <= RATE_LIMIT_MAX


async def _synthesize_edge(text, voice_name, timeout=10):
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

    await asyncio.wait_for(collect(), timeout=timeout)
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


def _cacheable(provider):
    # Google fallback ko cache mat karo: Edge ek baar fail ho jaye to
    # fallback awaaz instance ki zindagi bhar chipki rehti thi aur
    # MadhurNeural wapas nahi aati thi. Sirf asli Edge audio cache hoga.
    return provider.startswith("edge-")


def synthesize(text, voice_name):
    # Edge kabhi-kabhi ek baar fail hokar turant theek ho jata hai.
    # Google fallback par jaane se pehle ek chhota retry Madhur awaaz
    # milne ke chance badhata hai; doosri koshish ka timeout chhota hai
    # taaki lesson zyada der na ruke.
    for attempt, timeout in enumerate((10, 8), start=1):
        try:
            audio = asyncio.run(_synthesize_edge(text, voice_name, timeout=timeout))
            return audio, "edge-" + voice_name.lower(), attempt
        except Exception:
            if attempt == 1:
                time.sleep(0.4)
    return _synthesize_google(text), "google-fallback", 2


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
        text = _trim_for_speech(_clean_for_speech(str(body.get("text") or ""))).strip()
        voice_name = body.get("voice") if body.get("voice") in ALLOWED_VOICES else "MadhurNeural"
        if not text:
            self._json(400, {"error": "text_required"})
            return

        cache_key = voice_name + "|" + text
        cached = _audio_cache.get(cache_key)
        cache_state = "hit" if cached else "miss"
        attempts = 0
        if cached:
            audio, provider = cached
        else:
            try:
                audio, provider, attempts = synthesize(text, voice_name)
            except Exception:
                self._json(502, {"error": "tts_unavailable"})
                return
            if _cacheable(provider):
                _audio_cache[cache_key] = (audio, provider)
                if len(_audio_cache) > CACHE_MAX:
                    _audio_cache.pop(next(iter(_audio_cache)))

        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        # Fallback audio browser/CDN mein bhi cache na ho, warna Edge
        # theek hone ke baad bhi purani fallback awaaz bajti rahegi.
        self.send_header(
            "Cache-Control",
            "public, max-age=86400" if _cacheable(provider) else "no-store",
        )
        self.send_header("X-TTS-Provider", provider)
        self.send_header("X-TTS-Cache", cache_state)
        self.send_header("X-TTS-Attempts", str(attempts))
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
