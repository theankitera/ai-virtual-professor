/* /api/support — Professor support inbox proxy.
 * Student doubt/feedback yahan se Cloudflare Worker inbox mein save hota hai.
 * Owner baad mein summary dekh kar approve karta hai; request kabhi seedha
 * personal agent ko instruction ki tarah nahi jati.
 */

const WORKER_URL = 'https://professor-support-inbox.theankitera.workers.dev/requests';
const TYPES = new Set(['doubt', 'notes_request', 'feedback']);
const buckets = new Map();

function clean(value, max) {
  return String(value || '')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, max);
}

function rateLimited(ip) {
  const now = Date.now();
  let bucket = buckets.get(ip);
  if (!bucket || now - bucket.start > 3600000) {
    bucket = { start: now, count: 0 };
    buckets.set(ip, bucket);
  }
  bucket.count++;
  if (buckets.size > 5000) {
    for (const [key, value] of buckets) {
      if (now - value.start > 3600000) buckets.delete(key);
    }
  }
  return bucket.count > 10;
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
  if (rateLimited(ip)) return res.status(429).json({ error: 'rate_limited' });

  let body = req.body;
  if (typeof body === 'string') {
    try { body = JSON.parse(body); } catch (e) { body = {}; }
  }
  body = body || {};
  if (body.website) return res.status(200).json({ ok: true });

  const payload = {
    type: TYPES.has(body.type) ? body.type : 'doubt',
    name: clean(body.name, 80),
    contact: clean(body.contact, 120),
    topic: clean(body.topic, 160),
    message: clean(body.message, 2000),
    page: clean(body.page, 300),
  };
  if (payload.message.length < 5) {
    return res.status(400).json({ error: 'message_required' });
  }

  try {
    const response = await fetch(WORKER_URL, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Origin: 'https://my-ai-professor.vercel.app',
        'User-Agent': 'Mozilla/5.0 AI-Virtual-Professor-Support',
        'X-Forwarded-For': ip,
      },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) return res.status(502).json({ error: 'support_unavailable' });
    return res.status(201).json({ ok: true, id: data.id || null });
  } catch (e) {
    console.warn(`[professor-support] failed: ${e && e.message ? e.message : e}`);
    return res.status(502).json({ error: 'support_unavailable' });
  }
};
