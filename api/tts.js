/*!
 * /api/tts — AI Virtual Professor natural Indian voice (Edge neural TTS)
 *
 * Browser ki robotic awaaz ki jagah Microsoft Edge Read Aloud ki neural
 * Indian English voice (PrabhatNeural) use hoti hai. Koi API key nahi
 * chahiye. Agar service kabhi fail ho jaye to frontend browser voice par
 * fallback kar deta hai — lesson rukta nahi.
 */

const crypto = require('crypto');
const WebSocket = require('ws');

const TRUSTED_CLIENT_TOKEN = '6A5AA1D4EAFF4E9FB37E23D68491D6F4';
// Microsoft samay-samay par purani Chromium version reject kar deta hai,
// isliye nayi se purani ki taraf try karo.
const CHROMIUM_VERSIONS = ['143.0.3650.75', '140.0.3485.54', '140.0.3485.14'];
const ALLOWED_VOICES = {
  PrabhatNeural: 'en-IN',
  NeerjaNeural: 'en-IN',
};
const MAX_TEXT_CHARS = 700;
const SYNTH_TIMEOUT_MS = 12000;

// Chhota in-memory cache + rate limit (repeat segment turant chalega).
const CACHE_MAX = 80;
const audioCache = new Map();
const RATE_LIMIT_WINDOW_MS = 60_000;
const RATE_LIMIT_MAX = 40;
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

function sanitizeText(input) {
  if (typeof input !== 'string') return '';
  return input
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, MAX_TEXT_CHARS);
}

function escapeXml(s) {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

function secMsGec() {
  let seconds = BigInt(Math.floor(Date.now() / 1000)) + 11644473600n;
  seconds -= seconds % 300n;
  const ticks = seconds * 10000000n;
  return crypto
    .createHash('sha256')
    .update(`${ticks}${TRUSTED_CLIENT_TOKEN}`)
    .digest('hex')
    .toUpperCase();
}

function timestamp() {
  return new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function synthesizeOnce(text, voiceName, chromiumVersion) {
  return new Promise((resolve, reject) => {
    const lang = ALLOWED_VOICES[voiceName];
    const connectionId = crypto.randomUUID().replace(/-/g, '');
    const url =
      'wss://speech.platform.bing.com/consumer/speech/synthesize/readaloud/edge/v1' +
      `?TrustedClientToken=${TRUSTED_CLIENT_TOKEN}` +
      `&Sec-MS-GEC=${secMsGec()}` +
      `&Sec-MS-GEC-Version=1-${chromiumVersion}` +
      `&ConnectionId=${connectionId}`;
    const major = chromiumVersion.split('.')[0];
    const headers = {
      'User-Agent':
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
        `(KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36 Edg/${major}.0.0.0`,
      Origin: 'chrome-extension://jdiccldimpdaibmpdkjnbmckianbfold',
      Pragma: 'no-cache',
      'Cache-Control': 'no-cache',
      'Accept-Encoding': 'gzip, deflate, br',
      'Accept-Language': 'en-US,en;q=0.9',
      Cookie: `muid=${crypto.randomBytes(16).toString('hex').toUpperCase()};`,
    };

    let ws;
    try {
      ws = new WebSocket(url, { headers });
    } catch (e) {
      reject(e);
      return;
    }
    const chunks = [];
    let settled = false;
    const finish = (err, audio) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { ws.close(); } catch (e) { /* ignore */ }
      if (err) reject(err);
      else resolve(audio);
    };
    const timer = setTimeout(
      () => finish(new Error('Edge TTS timeout')),
      SYNTH_TIMEOUT_MS
    );

    ws.on('open', () => {
      ws.send(
        `X-Timestamp:${timestamp()}\r\n` +
          'Content-Type:application/json; charset=utf-8\r\n' +
          'Path:speech.config\r\n\r\n' +
          '{"context":{"synthesis":{"audio":{"metadataoptions":' +
          '{"sentenceBoundaryEnabled":"false","wordBoundaryEnabled":"true"},' +
          '"outputFormat":"audio-24khz-48kbitrate-mono-mp3"}}}}'
      );
      const ssml =
        `<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='${lang}'>` +
        `<voice name='Microsoft Server Speech Text to Speech Voice (${lang}, ${voiceName})'>` +
        `<prosody pitch='+0Hz' rate='-8%' volume='+0%'>${escapeXml(text)}</prosody>` +
        '</voice></speak>';
      ws.send(
        `X-RequestId:${crypto.randomUUID().replace(/-/g, '')}\r\n` +
          'Content-Type:application/ssml+xml\r\n' +
          `X-Timestamp:${timestamp()}\r\n` +
          `Path:ssml\r\n\r\n${ssml}`
      );
    });
    ws.on('message', (data, isBinary) => {
      if (!isBinary) {
        if (data.toString('utf8').includes('Path:turn.end')) {
          const audio = Buffer.concat(chunks);
          if (audio.length) finish(null, audio);
          else finish(new Error('Edge TTS returned no audio'));
        }
        return;
      }
      const buf = Buffer.from(data);
      if (buf.length < 2) return;
      const headerLen = buf.readUInt16BE(0);
      const header = buf.slice(2, 2 + headerLen).toString('utf8');
      if (header.includes('Path:audio')) chunks.push(buf.slice(2 + headerLen));
    });
    ws.on('error', () => finish(new Error('Edge TTS websocket error')));
    ws.on('close', () => {
      if (!settled && !chunks.length) finish(new Error('Edge TTS closed without audio'));
    });
  });
}

async function synthesizeGoogle(text) {
  const words = text.split(/\s+/);
  const chunks = [];
  let current = '';
  for (const word of words) {
    if ((current + ' ' + word).trim().length > 180 && current) {
      chunks.push(current);
      current = word;
    } else {
      current = (current + ' ' + word).trim();
    }
  }
  if (current) chunks.push(current);
  const audios = [];
  for (const chunk of chunks) {
    const url =
      'https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=en-IN&q=' +
      encodeURIComponent(chunk);
    const response = await fetch(url, {
      headers: {
        'User-Agent':
          'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
          '(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36',
        Referer: 'https://translate.google.com/',
      },
    });
    if (!response.ok) throw new Error(`Google TTS ${response.status}`);
    audios.push(Buffer.from(await response.arrayBuffer()));
  }
  const audio = Buffer.concat(audios);
  if (!audio.length) throw new Error('Google TTS returned no audio');
  return audio;
}

async function synthesize(text, voiceName) {
  let lastError = null;
  for (const version of CHROMIUM_VERSIONS) {
    try {
      return await synthesizeOnce(text, voiceName, version);
    } catch (e) {
      lastError = e;
    }
  }
  try {
    return await synthesizeGoogle(text);
  } catch (e) {
    throw lastError || e;
  }
}

module.exports = async function handler(req, res) {
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'method_not_allowed' });
  }
  const ip =
    (req.headers['x-forwarded-for'] || '').split(',')[0].trim() ||
    req.socket?.remoteAddress ||
    'unknown';
  if (!checkRateLimit(ip)) {
    return res.status(429).json({ error: 'rate_limited' });
  }

  let body = req.body;
  if (typeof body === 'string') {
    try { body = JSON.parse(body); } catch (e) { body = {}; }
  }
  body = body || {};
  const text = sanitizeText(body.text);
  const voiceName = ALLOWED_VOICES[body.voice] ? body.voice : 'PrabhatNeural';
  if (!text) return res.status(400).json({ error: 'text_required' });

  const cacheKey = `${voiceName}|${text}`;
  let audio = audioCache.get(cacheKey);
  if (!audio) {
    try {
      audio = await synthesize(text, voiceName);
    } catch (e) {
      console.warn(`[professor-tts] failed: ${e && e.message ? e.message : e}`);
      return res.status(502).json({ error: 'tts_unavailable' });
    }
    audioCache.set(cacheKey, audio);
    if (audioCache.size > CACHE_MAX) {
      audioCache.delete(audioCache.keys().next().value);
    }
  }

  res.setHeader('Content-Type', 'audio/mpeg');
  res.setHeader('Content-Length', audio.length);
  res.setHeader('Cache-Control', 'public, max-age=86400');
  return res.status(200).send(audio);
};
