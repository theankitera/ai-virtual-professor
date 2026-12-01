# AI Virtual Professor — 3D Avatar Teacher

A 3D AI teacher that explains college subjects in Hindi and English, answers doubts **only from your own notes** — and says clearly when something isn't in the notes, instead of making it up.

> **Status: Phase 1 complete** — the RAG brain works fully in the browser. No 3D yet, no API key needed for the demo.

## What Phase 1 does

- **Sample DBMS notes pre-loaded** (7 units, 23 chunks, 300–500 tokens each, with file / page / unit / heading metadata) — try it instantly, no login.
- **Real hybrid search** — BM25 keyword + TF-IDF vector + heading-bonus reranking, top 4–5 chunks.
- **Structured JSON answers** — every answer comes as segments (`spoken_text` + `board_action` + `board_content`) with sources and a `missing_in_notes` flag.
- **Board preview** — key points and formulas appear on a whiteboard panel as the professor "speaks".
- **Clickable sources** — every factual answer cites file • Page N, so students can verify.
- **Confidence / partial-match badge** — shown when the retrieved context only partly matches.
- **Retrieval inspector** — see every chunk's BM25 / vector / reranked score.
- **Grounding test panel** — 20 syllabus questions + 5 out-of-syllabus questions. **Verified 25/25 pass**: in-syllabus questions answered, out-of-syllabus questions correctly refused with *"Yeh topic aapke uploaded notes/syllabus mein nahi mila"*.
- **Upload your own notes** — PDF / TXT / Markdown files are chunked and added to the same search (PDF parsing uses pdf.js from CDN; TXT/MD work fully offline).

## Demo mode vs live AI

This Phase 1 demo runs **entirely in the browser** — no API key, no server, no cost. A `DEMO MODE` chip and a clear *"Groq key lagate hi live AI on ho jayega"* state are shown; nothing fakes live AI.

When a free Groq API key is added, the same RAG pipeline will call the LLM (llama-3.3-70b) for live answers. One key also powers the shop assistant — no second key needed.

## How to run

Just open `index.html` in a browser. No build step, no install.

## Tech stack (100% free)

| Layer | Choice |
|---|---|
| Frontend | HTML + Tailwind, vanilla JS |
| Search | In-browser BM25 + TF-IDF + reranking |
| PDF parsing | pdf.js (CDN) |
| LLM (live mode) | Groq — llama-3.3-70b-versatile |
| Voice (Phase 2) | Edge-TTS (word timestamps for lip-sync) |
| 3D avatar (Phase 3) | V5 rig → .glb/.vrm, Three.js |

## Roadmap

- **Phase 1 — Brain + accuracy** ✅ (this repo): RAG, JSON answers, sources, grounding test.
- **Phase 2 — Voice + board sync**: Edge-TTS audio + word timestamps; whiteboard writes in sync with speech.
- **Phase 3 — 3D professor**: V5 rig with blink, idle motion and audio-driven lip-sync.
- **Phase 4 — Polish**: mic input (Groq Whisper), follow-up doubts, quiz mode, progress dashboard.

## Honest limits

- Phase 1 answers come from the loaded notes (sample DBMS notes or your uploads). Out-of-syllabus questions are refused, not answered.
- PDF parsing needs the pdf.js CDN; without internet, TXT/MD uploads still work.
- The 3D professor and voice are not in this phase yet.
