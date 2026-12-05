# AI Virtual Professor — 3D Avatar Teacher

A 3D AI teacher that explains college subjects in Hindi and English, answers doubts **only from your own notes** — and says clearly when something isn't in the notes, instead of making it up.

> **Status: Phase 3 built** — live AI answers via Groq (`/api/ask`), voice/board sync, support inbox, and a realistic rigged 3D Indian professor with idle/talk/thoughtful animations.

**Live:** https://my-ai-professor.vercel.app

## What it does

- **Sample DBMS notes pre-loaded** (7 units, 23 chunks, 300–500 tokens each, with file / page / unit / heading metadata) — try it instantly, no login.
- **Real hybrid search** — BM25 keyword + TF-IDF vector + heading-bonus reranking, top chunks only. Devanagari questions work too (common technical terms are mapped).
- **Strict grounding** — answers come only from the retrieved note chunks. Out-of-notes questions are refused with *"Yeh topic aapke uploaded notes/syllabus mein nahi mila"* — never guessed.
- **Structured JSON answers** — segments (`spoken_text` + `board_action` + `board_content`) + sources + `missing_in_notes` + confidence.
- **Support inbox** — students can submit doubts, notes requests and feedback from the site. Requests are stored in a Cloudflare Worker inbox for owner review; they are not sent directly to the owner’s personal agent as instructions. Missing-notes answers include a one-click button to send that doubt to the inbox.
- **Realistic Indian professor** — full-body rigged 3D professor in a smart blazer, shirt, jeans and glasses. He idles naturally, gestures while talking, and uses a thoughtful pose for board gestures.
- **Indian voice command + board sync** — tap 🎤 Bolo and ask in Hindi/Hinglish, or say commands like “ruk jao”, “pause karo” and “dobara bolo”. Voice input is shown in the box in English/Hinglish (for example “what is dbms” or “dbms kya hai”), and the professor answers in a Hinglish pattern with a natural Indian male neural voice (Edge MadhurNeural via `/api/tts`), and the board writes each segment's key point at the same time. Play / Pause / Stop controls included.
- **Voice Beta Test** — plays a short Hinglish sample through `/api/tts`, shows the real `X-TTS-Provider` header (for example `edge-madhurneural` vs `google-fallback`), and checks device readiness for Kokoro/Piper without auto-downloading their heavy browser models.
- **Clickable sources** — every factual answer cites file • Page N, so students can verify in the notes.
- **Confidence / partial-match badge**, **retrieval inspector** (BM25 / vector / reranked scores per chunk).
- **Grounding test panel** — 20 syllabus + 5 out-of-syllabus questions, **verified 25/25 pass**.
- **Upload your own notes** — PDF / TXT / Markdown, chunked by headings into the same search (PDF parsing uses pdf.js from CDN).

## Demo mode vs live AI

- **Demo mode (no key):** answers are generated in the browser from the notes (pre-written segment answers + extractive fallback). A `DEMO MODE` chip is shown; nothing fakes live AI.
- **Live AI (key set):** the browser sends the question + top note chunks to `/api/ask` (Vercel serverless function), which calls Groq with a strict-grounding prompt and returns the same structured JSON. Model chain (free tier, verified 2026-12-02): `qwen/qwen3.8-27b` → `openai/gpt-oss-120b` → `openai/gpt-oss-20b` → `allam-2-7b`. If the key is missing or Groq fails, the site silently falls back to demo answers.

### Turn on live AI (one step)

1. Vercel → project **ai-virtual-professor** → Settings → Environment Variables.
2. Add `GROQ_API_KEY` = your free Groq key (Production), Save.
3. Redeploy (Deployments → latest → Redeploy).

The same key can power other projects — no second key needed. Never commit the key to this repo.

## How to run

- **Full experience:** deploy on Vercel (static `index.html` + `api/ask.js` serverless function). No build step.
- **Demo only:** just open `index.html` in a browser — search, board, voice and tests work; live AI needs the `/api/ask` endpoint.

## Tech stack (100% free)

| Layer | Choice |
|---|---|
| Frontend | Single-file HTML/CSS/vanilla JS |
| Search | In-browser BM25 + TF-IDF + reranking |
| PDF parsing | pdf.js (CDN) |
| LLM (live mode) | Groq free tier — qwen3.8-27b → gpt-oss-120b → gpt-oss-20b → allam-2-7b |
| Voice | Browser speech recognition (hi-IN, Roman Hinglish transcript) + Edge neural TTS MadhurNeural; browser voice fallback |
| 3D avatar (Phase 3) | Rigged GLB professor + idle/talk/thoughtful clips, Three.js; model license in `assets/professor/LICENSE.txt` |

## Roadmap

- **Phase 1 — Brain + accuracy** ✅ RAG, JSON answers, sources, grounding test 25/25.
- **Phase 2 — Voice + board sync** ✅ Groq live answers (`/api/ask`), speech + board in sync, play/pause/stop. (Live AI activates when `GROQ_API_KEY` is set on Vercel.)
- **Phase 3 — 3D professor** ✅ Realistic rigged Indian professor (GLB) with glasses, natural idle, talking gestures with jaw/lip movement, and thoughtful pose.
- **Phase 4 — Polish**: follow-up doubts, quiz mode, leaderboard, progress dashboard.

## Honest limits

- Answers come only from the loaded notes (sample DBMS notes or your uploads). Out-of-notes questions are refused, not answered.
- Live AI needs the `GROQ_API_KEY` env var on Vercel; until then the site is in demo mode.
- Voice command needs a browser with speech recognition (Chrome/Edge) and mic permission. Natural voice uses the Edge Read Aloud endpoint through `/api/tts`; if it is unavailable, the browser's Indian voice is used as fallback.
- PDF parsing needs the pdf.js CDN; without internet, TXT/MD uploads still work.
