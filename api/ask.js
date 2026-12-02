/*!
 * /api/ask — AI Virtual Professor backend (Phase 2)
 *
 * Browser pehle notes mein hybrid search (BM25 + TF-IDF) karke top chunks
 * bhejta hai; ye function Groq se STRICT-GROUNDED structured JSON jawab
 * laata hai: segments[{spoken_text, board_action, board_content}] +
 * sources + missing_in_notes. Jawab SIRF diye gaye chunks se — notes mein
 * na ho to missing_in_notes=true, guess kabhi nahi.
 *
 * GROQ_API_KEY Vercel env var se aata hai. Key na ho to 200 ke saath
 * {error:'ai_unavailable'} — frontend demo mode par gir jata hai, tootta nahi.
 * Key kabhi log ya return nahi hoti.
 */

const GROQ_API_URL = 'https://api.groq.com/openai/v1';
// Free tier par verified 2026-12-02 (signed-in Groq console).
// llama-3.3-70b-versatile / qwen3-32b ab free NAHI hain — chain mein mat daalo.
const GROQ_MODELS = [
  'qwen/qwen3.8-27b',
  'openai/gpt-oss-120b',
  'openai/gpt-oss-20b',
  'allam-2-7b',
];
const MODEL_TIMEOUT_MS = 15000;
const MAX_QUESTION_CHARS = 500;
const MAX_CHUNKS = 6;
const MAX_CHUNK_CHARS = 4000;
const BOARD_ACTIONS = ['heading', 'point', 'example', 'formula', 'latex', 'bullet', 'table', 'diagram'];

// In-memory rate limit (single instance abuse se bachata hai; Vercel par
// har invocation alag instance ho sakta hai — strict limit ke liye KV chahiye).
const RATE_LIMIT_WINDOW_MS = 60_000;
const RATE_LIMIT_MAX = 20;
const rateBuckets = new Map();
function checkRateLimit(key) {
  const now = Date.now();
  let bucket = rateBuckets.get(key);
  if (!bucket || now - bucket.start > RATE_LIMIT_WINDOW_MS) {
    bucket = { start: now, count: 0 };
    rateBuckets.set(key, bucket);
  }
  bucket.count++;
  if (rateBuckets.size > 5000) {
    for (const [k, v] of rateBuckets) {
      if (now - v.start > RATE_LIMIT_WINDOW_MS) rateBuckets.delete(k);
    }
  }
  return bucket.count <= RATE_LIMIT_MAX;
}

// Chhota answer cache — repeat sawal turant (blueprint: caching).
const CACHE_TTL_MS = 10 * 60 * 1000;
const answerCache = new Map();
function cacheKey(question, chunks, language) {
  const sig = chunks.map(c => `${c.file || ''}|${c.page || ''}|${c.heading || ''}`).join(';');
  return `indian-voice-v2|${language}|${question.toLowerCase().trim()}|${sig}`;
}

function sanitizeText(input, max) {
  if (typeof input !== 'string') return '';
  return input.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, '').trim().slice(0, max);
}

function buildSystemPrompt(language) {
  const langRule = language === 'english'
    ? 'spoken_text simple Indian English mein likho — chhote, saaf vaakya, jaise ek Indian professor class mein bolta hai.'
    : 'spoken_text hamesha aasan Hindi mein Devanagari script mein likho, chahe sawal Roman Hinglish mein ho. Roman Hindi bilkul mat likho, kyunki awaaz uska uchcharan bigaad deti hai. Technical naam English mein reh sakte hain, lekin mushkil abbreviation ko bolne layak likho — jaise DBMS ko "डी बी एम एस", SQL ko "एस क्यू एल", ACID ko "ए सी आई डी", 1NF ko "वन एन एफ".';
  return `Tum "AI Virtual Professor" ho — ek patient college professor jo student ko uske apne notes se padhata hai.

═══ STRICT GROUNDING (sabse zaroori niyam) ═══
- Jawab SIRF neeche diye gaye NOTES CHUNKS se do. Apni general knowledge se kuch mat jodo — koi fact, formula, example ya definition chunks ke bahar se nahi aani chahiye.
- Agar sawal ka jawab chunks mein nahi hai, to "missing_in_notes": true rakho, segments khaali rakho, aur kuch invent mat karo.
- Agar chunks mein sirf partial/related info hai, to utna hi batao jitna chunks mein hai aur "confidence": "partial" rakho. Poora jawab chunks se bane to "confidence": "high".

═══ OUTPUT FORMAT — SIRF JSON, kuch aur nahi ═══
{
  "segments": [
    {"spoken_text": "...", "board_action": "heading", "board_content": "..."},
    {"spoken_text": "...", "board_action": "point", "board_content": "..."}
  ],
  "sources": [{"unit": "...", "page": 12}],
  "missing_in_notes": false,
  "confidence": "high"
}
- 3 se 5 segments banao. Har segment mein professor bolte hue samjhata hai (spoken_text, sirf 1-3 chhote vaakya, lagbhag 45 shabdon se zyada nahi) aur board par sirf key point likhta hai (board_content, chhota sa — poora vaakya nahi). Bhasha bilkul aasan rakho, ek baar mein ek hi baat samjhao, lambe ghumavdar vaakya mat banao.
- board_action inmein se ek: heading, point, example, formula.
- Pehla segment aam taur par heading hota hai (topic ka naam + ek line mein matlab).
- ${langRule}
- sources mein sirf wahi unit/page likho jo diye gaye chunks mein hain.
- JSON ke bahar koi text, explanation ya code fence mat likho.`;
}

function buildUserPrompt(question, chunks) {
  const ctx = chunks.map((c, i) =>
    `[CHUNK ${i + 1}] Subject: ${c.subject || 'Notes'} | ${c.unit || ''} | Page ${c.page != null ? c.page : '?'} | Heading: ${c.heading || ''}\n${c.text}`
  ).join('\n\n');
  return `NOTES CHUNKS:\n\n${ctx}\n\nSTUDENT KA SAWAL: ${question}\n\nUpar wale chunks se hi jawab do, JSON format mein.`;
}

// Model ka jawab kabhi code fence mein, kabhi aas-paas text ke saath aata
// hai — pehla {...} block nikaal kar parse karo.
function parseModelJSON(raw) {
  if (typeof raw !== 'string') return null;
  let s = raw.trim();
  s = s.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '');
  try { return JSON.parse(s); } catch (e) { /* neeche block dhoondho */ }
  const start = s.indexOf('{');
  const end = s.lastIndexOf('}');
  if (start < 0 || end <= start) return null;
  try { return JSON.parse(s.slice(start, end + 1)); } catch (e) { return null; }
}

function normalizeAnswer(parsed, chunks) {
  if (!parsed || typeof parsed !== 'object') return null;
  const missing = parsed.missing_in_notes === true;
  let segments = [];
  if (Array.isArray(parsed.segments)) {
    segments = parsed.segments
      .filter(s => s && typeof s.spoken_text === 'string' && s.spoken_text.trim())
      .slice(0, 6)
      .map(s => ({
        spoken_text: sanitizeText(s.spoken_text, 1200),
        board_action: BOARD_ACTIONS.includes(s.board_action) ? s.board_action : 'point',
        board_content: sanitizeText(typeof s.board_content === 'string' ? s.board_content : '', 300),
      }))
      .filter(s => s.spoken_text);
  }
  if (missing) segments = [];
  if (!missing && !segments.length) return null; // khaali jawab = model fail, agla model try karo
  // Sources hamesha bheje gaye chunks se — citation kabhi invent nahi hota.
  // Model ne jo page bataye, unse match karne wale chunks pehle rakho.
  let sources = chunks.slice(0, 3).map(c => ({
    file: c.file || 'Notes', unit: c.unit || '', page: c.page != null ? c.page : null,
    heading: c.heading || '', topic: c.heading || '',
  }));
  if (Array.isArray(parsed.sources) && parsed.sources.length) {
    const wanted = new Set(parsed.sources.map(s => String(s && s.page)));
    const matched = chunks.filter(c => wanted.has(String(c.page)));
    if (matched.length) {
      sources = matched.slice(0, 3).map(c => ({
        file: c.file || 'Notes', unit: c.unit || '', page: c.page != null ? c.page : null,
        heading: c.heading || '', topic: c.heading || '',
      }));
    }
  }
  const confidence = missing ? null : (parsed.confidence === 'partial' ? 'partial' : 'high');
  return { segments, sources, missing_in_notes: missing, confidence };
}

async function callGroq(model, apiKey, systemPrompt, userPrompt) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), MODEL_TIMEOUT_MS);
  try {
    const res = await fetch(`${GROQ_API_URL}/chat/completions`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${apiKey}`,
        // Browser-like UA: default library UA par Cloudflare 1010 block lagta hai.
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
      },
      body: JSON.stringify({
        model,
        messages: [
          { role: 'system', content: systemPrompt },
          { role: 'user', content: userPrompt },
        ],
        temperature: 0.3,
        max_tokens: 1200,
      }),
      signal: controller.signal,
    });
    if (!res.ok) {
      const errText = await res.text().catch(() => '');
      throw new Error(`Groq ${model} HTTP ${res.status}: ${errText.slice(0, 160)}`);
    }
    const data = await res.json();
    const text = data && data.choices && data.choices[0] && data.choices[0].message
      ? data.choices[0].message.content : '';
    if (!text || !String(text).trim()) throw new Error(`Groq ${model} empty response`);
    return String(text);
  } finally {
    clearTimeout(timer);
  }
}

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'method_not_allowed' });
  }

  const ip = (req.headers['x-forwarded-for'] || '').split(',')[0].trim()
    || (req.socket && req.socket.remoteAddress) || 'unknown';
  if (!checkRateLimit(ip)) {
    return res.status(429).json({ error: 'rate_limited' });
  }

  let body = req.body;
  if (typeof body === 'string') { try { body = JSON.parse(body); } catch (e) { body = {}; } }
  if (!body || typeof body !== 'object' || Array.isArray(body)) body = {};

  const question = sanitizeText(body.question, MAX_QUESTION_CHARS);
  const language = body.language === 'hindi' ? 'hindi' : 'hinglish';
  const chunks = (Array.isArray(body.chunks) ? body.chunks : [])
    .slice(0, MAX_CHUNKS)
    .map(c => ({
      text: sanitizeText(c && c.text, MAX_CHUNK_CHARS),
      subject: sanitizeText(c && c.subject, 80),
      unit: sanitizeText(c && c.unit, 120),
      page: c && (typeof c.page === 'number' || typeof c.page === 'string') ? c.page : null,
      heading: sanitizeText(c && c.heading, 160),
      file: sanitizeText(c && c.file, 160),
    }))
    .filter(c => c.text);

  if (!question || !chunks.length) {
    return res.status(400).json({ error: 'invalid_input' });
  }

  const apiKey = process.env.GROQ_API_KEY;
  if (!apiKey) {
    // Frontend is par demo mode jawab dikhata hai — error nahi, signal hai.
    return res.status(200).json({ error: 'ai_unavailable' });
  }

  const key = cacheKey(question, chunks, language);
  const cached = answerCache.get(key);
  if (cached && Date.now() - cached.at < CACHE_TTL_MS) {
    return res.status(200).json({ ...cached.value, cached: true });
  }

  const systemPrompt = buildSystemPrompt(language);
  const userPrompt = buildUserPrompt(question, chunks);
  const errors = [];
  for (const model of GROQ_MODELS) {
    try {
      const raw = await callGroq(model, apiKey, systemPrompt, userPrompt);
      const answer = normalizeAnswer(parseModelJSON(raw), chunks);
      if (!answer) throw new Error(`Groq ${model} unusable JSON`);
      const value = { ...answer, model };
      if (answerCache.size > 200) answerCache.clear();
      answerCache.set(key, { at: Date.now(), value });
      return res.status(200).json(value);
    } catch (err) {
      errors.push(String((err && err.message) || err).slice(0, 160));
    }
  }
  console.error('[professor /api/ask] all models failed:', errors.join(' | ').slice(0, 500));
  return res.status(200).json({ error: 'ai_unavailable' });
};

module.exports.config = { maxDuration: 60 };
