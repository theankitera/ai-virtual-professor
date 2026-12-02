/* AI Virtual Professor support inbox Worker.
 * Public students can submit a doubt/feedback request. Reading and status
 * changes require the ADMIN_TOKEN secret. Requests are data for the owner
 * to review; they are never executed as instructions.
 */

const ALLOWED_ORIGIN = 'https://my-ai-professor.vercel.app';
const TYPES = new Set(['doubt', 'notes_request', 'feedback']);
const STATUSES = new Set(['new', 'reviewed', 'resolved']);

function corsHeaders(request) {
  const origin = request.headers.get('Origin') || '';
  return {
    'Access-Control-Allow-Origin': origin === ALLOWED_ORIGIN ? origin : ALLOWED_ORIGIN,
    'Access-Control-Allow-Methods': 'GET,POST,PATCH,OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type,Authorization',
    'Vary': 'Origin',
  };
}

function json(request, body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...corsHeaders(request) },
  });
}

function clean(value, max) {
  return String(value || '')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, max);
}

async function sha256(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

function isAdmin(request, env) {
  const auth = request.headers.get('Authorization') || '';
  return !!env.ADMIN_TOKEN && auth === `Bearer ${env.ADMIN_TOKEN}`;
}

export class SupportInbox {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.sql = ctx.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS requests (
        id TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL,
        type TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '',
        topic TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL,
        page TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'new'
      );
      CREATE TABLE IF NOT EXISTS rate_limits (
        ip_hash TEXT NOT NULL,
        hour_bucket INTEGER NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (ip_hash, hour_bucket)
      );
    `);
  }

  async fetch(request) {
    const url = new URL(request.url);

    if (request.method === 'POST' && url.pathname === '/requests') {
      let body;
      try { body = await request.json(); } catch { return json(request, { error: 'invalid_json' }, 400); }
      if (body.website) return json(request, { ok: true }); // honeypot
      const type = TYPES.has(body.type) ? body.type : 'doubt';
      const message = clean(body.message, 2000);
      if (message.length < 5) return json(request, { error: 'message_required' }, 400);

      const ip = request.headers.get('CF-Connecting-IP') || request.headers.get('X-Forwarded-For') || 'unknown';
      const ipHash = await sha256(ip);
      const hourBucket = Math.floor(Date.now() / 3600000);
      const row = this.sql.exec(
        'SELECT count FROM rate_limits WHERE ip_hash = ? AND hour_bucket = ?',
        ipHash, hourBucket
      ).toArray()[0];
      const count = row ? row.count : 0;
      if (count >= 10) return json(request, { error: 'rate_limited' }, 429);
      this.sql.exec(
        `INSERT INTO rate_limits (ip_hash, hour_bucket, count) VALUES (?, ?, 1)
         ON CONFLICT(ip_hash, hour_bucket) DO UPDATE SET count = count + 1`,
        ipHash, hourBucket
      );

      const id = crypto.randomUUID();
      this.sql.exec(
        `INSERT INTO requests (id, created_at, type, name, contact, topic, message, page, status)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new')`,
        id,
        Date.now(),
        type,
        clean(body.name, 80),
        clean(body.contact, 120),
        clean(body.topic, 160),
        message,
        clean(body.page, 300)
      );
      return json(request, { ok: true, id }, 201);
    }

    if (request.method === 'GET' && url.pathname === '/requests') {
      if (!isAdmin(request, this.env)) return json(request, { error: 'unauthorized' }, 401);
      const status = url.searchParams.get('status') || '';
      const limit = Math.min(200, Math.max(1, Number(url.searchParams.get('limit') || 100)));
      const rows = status && STATUSES.has(status)
        ? this.sql.exec(
            'SELECT * FROM requests WHERE status = ? ORDER BY created_at DESC LIMIT ?',
            status, limit
          ).toArray()
        : this.sql.exec(
            'SELECT * FROM requests ORDER BY created_at DESC LIMIT ?',
            limit
          ).toArray();
      return json(request, { ok: true, requests: rows });
    }

    if (request.method === 'PATCH' && url.pathname === '/requests') {
      if (!isAdmin(request, this.env)) return json(request, { error: 'unauthorized' }, 401);
      let body;
      try { body = await request.json(); } catch { return json(request, { error: 'invalid_json' }, 400); }
      if (!body.id || !STATUSES.has(body.status)) return json(request, { error: 'invalid_status' }, 400);
      this.sql.exec('UPDATE requests SET status = ? WHERE id = ?', body.status, String(body.id));
      return json(request, { ok: true });
    }

    return json(request, { error: 'not_found' }, 404);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders(request) });
    }
    if (url.pathname === '/health') return json(request, { ok: true });
    if (url.pathname === '/requests') {
      const id = env.SUPPORT.idFromName('professor-support-inbox');
      return env.SUPPORT.get(id).fetch(request);
    }
    return json(request, { error: 'not_found' }, 404);
  },
};
