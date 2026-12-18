# Government Order RAG + Repository System

A Django app for uploading multi-volume Government Order (GO) compendium PDFs,
automatically extracting and cataloging every individual order (number, date,
subject, category), and answering natural-language questions about them with
page-accurate, clickable citations — in English or Bengali.

## What you can do

1. **Ask a question** — grounded, cited answers, in English or Bengali, with a
   "Compact" variant for a shorter view. Greetings and general-knowledge
   questions that the documents can't answer are routed to a short direct
   reply instead of a "not enough information" message.
2. **Browse the repository** — a searchable, filterable table of every GO ever
   extracted, with a one-click jump straight to that order's page in the PDF.
3. **Upload a PDF in either of two modes:**
   - **Quick add** — no index table needed. Page-by-page text extraction,
     chunking, and embedding. Best for one-off documents that don't follow
     the compendium format.
   - **Compendium** — you provide three page numbers (table start, table end,
     content offset). Table is parsed, one repository row per GO, and a
     metadata-rich vectorstore is built.
4. **Attach a file to a single query** — PDF or image, OCR'd if scanned,
   chunked, and used as an extra source for that answer only. Not persisted.
5. **Delete a PDF** — from the sidebar's "Select documents for chat"
   dropdown. Removes the file, its vectorstore, its repository rows, and its
   entry in the session. **The pre-loaded compendium volumes cannot be
   deleted** (see `PROTECTED_PDFS` in `views.py`).
6. **Run the evaluation pipeline** — a standalone script that runs a question
   set through the same adaptive RAG function the web app uses and records
   latency, real token usage, routing, citations and LLM-judged faithfulness
   and relevance to CSV/JSON. Not part of the Django request path.

For the full step-by-step data flow see **`WORKFLOW.md`**.

---

## Folder structure

```text
project/
│   manage.py
│   requirements.txt
│   build.sh
│   .env                              # GOOGLE_API_KEY, ALLOW_UPLOADS
│   evaluate_rag.py
│   eval_questions.json
│
│   # Core RAG and Ingestion Modules (in the root folder)
│   rag_utils.py
│   pdf_processing.py
│   government_orders.py
│   citation.py
│   formatting.py
│   attachments.py
│
├─ rag_ui/
│   ├─ settings.py
│   ├─ urls.py
│   ├─ asgi.py
│   └─ wsgi.py
│
├─ others/
│   └─ documents/                     # uploaded PDFs (MEDIA_ROOT)
│       ├─ compendium_vol_I.pdf
│       ├─ compendium_vol_II.pdf
│       └─ compendium_vol_III.pdf
│
├─ vectorstores/
│   └─ vs_others/documents/           # one Chroma store per PDF
│       ├─ compendium_vol_I.pdf/
│       ├─ compendium_vol_II.pdf/
│       └─ compendium_vol_III.pdf/
│
└─ ragapp/                            # Django App
    ├─ models.py                      # GovernmentOrder
    ├─ admin.py
    ├─ urls.py
    ├─ views.py                       # all Django views + extraction
    ├─ management/
    │   └─ commands/
    │       ├─ backfill_gos.py
    │       └─ build_vectorstores.py
    ├─ static/ragapp/
    │   ├─ css/app.css
    │   └─ img/wb_emblem.png
    └─ templates/ragapp/
        ├─ index.html
        └─ repository.html
```

## Setup

```bash
python -m venv venv
# Windows:  .\venv\Scripts\activate
# Unix:     source venv/bin/activate

pip install -r requirements.txt

# Create .env in the project root:
#   GOOGLE_API_KEY=your_key_here
#   ALLOW_UPLOADS=True
#   EMBED_TOKENS_PER_MIN=25000        # optional, paces embedding calls

python manage.py makemigrations ragapp
python manage.py migrate
python manage.py createsuperuser       # optional
python manage.py runserver
```

Visit:

- `http://127.0.0.1:8000/` — query UI
- `http://127.0.0.1:8000/repository/` — browsable repository
- `http://127.0.0.1:8000/admin/` — raw DB access

## How to use it

### Upload a PDF

Click **Select ▾ → ＋ Add a PDF to the knowledge base**. The modal has two modes:

- **Quick add** (default) — pick a file, click Upload. Text is extracted
  page-by-page, chunked, and embedded. No repository rows are created. Best
  for textbooks, circulars, and one-off documents.
- **Compendium** — fill in three 0-indexed page numbers:
  - **Table start page** / **Table end page** — the PDF pages where the
    compendium's own index table (Subject / Order No. / Date / Page No.)
    lives.
  - **Content start offset** — where the book's internal page 1 actually
    begins in the PDF.

  See `WORKFLOW.md` Part 1.2 for how to derive these numbers, including the
  edge cases (continuation across volumes, mid-document discontinuities).

Every upload adds the PDF to the active selection and opens it in the
viewer, so the chat is usable immediately.

### Delete a PDF

Click **Select ▾**, then the 🗑 button on any row. The pre-loaded compendiums
(`compendium_vol_I.pdf`, `compendium_vol_II.pdf`, `compendium_vol_III.pdf`)
have no 🗑 — they are protected by `PROTECTED_PDFS` in `views.py`.

Deletion is immediate from the user's perspective: the PDF file, DB rows,
and session entry are gone, and the vectorstore folder is removed. On Windows
there is a known Chroma file-lock issue — if the folder is still held by the
current `runserver` process, it is **queued** in
`vectorstores/.pending_deletions.json` and cleaned up on the next `index()`
load. After a server restart the mmap is gone, so the folder is always
removed then.

### Ask, toggle, cite

- Type a question, or click a suggestion chip.
- Citations like `[1]`, `[2]` are clickable — they open the exact page in
  the viewer and highlight the passage the answer was drawn from. Multi-page
  citations highlight every page the cited passage spans.
- Toggle **English / বাংলা** and **Expand / Compact**. The English answer is
  generated eagerly; the Bengali translation and compact variants are
  generated on demand (first toggle is slower, subsequent toggles instant).
- Attach a file to a single query with the 📎 in the input bar. The
  attachment is used for that answer only — not persisted, not added to the
  knowledge base. Attachment chunks take slots from the same top-`k` budget
  as retrieved chunks (they are placed first, and the weakest retrieved chunks
  are dropped to make room).
- Questions the documents can't answer (e.g. "what is the capital of India",
  "hi") are detected by a small router and answered directly, without
  citations. Policy questions the documents don't cover still return the
  "does not contain sufficient information" message.

### Retrieval defaults

| Setting | Value | Where |
|---|---|---|
| Chunks sent to the LLM (`k`) | **10** | `adaptive_query_with_citations()` (what the web app and `evaluate_rag.py` use) |
| Chunks fetched per PDF (`fetch_k`) | **25** | same |
| Relative score margin | 0.25 (keep chunks within `best × 1.25`) | `retrieve_across_stores()` |
| Minimum chunks kept | 4 | `retrieve_across_stores()` |

`query_with_citations()` has its own defaults (`k=12`, `fetch_k=30`) that only
apply if you call it directly — the adaptive wrapper always overrides them.

### How many LLM calls does a question cost?

| Situation | LLM calls |
|---|---|
| Policy question answered from the documents | 1 (answer) |
| Policy question the documents don't cover | 2 (answer + router) |
| Greeting / general-knowledge question | 3 (answer attempt + router + direct reply) |
| Bengali or Compact toggle | +1 each, on demand |
| Attached scanned PDF / image | + OCR calls for those pages |

Token counting for debug output (`count_tokens`) makes up to three tokenizer
requests per answer attempt (question, context, answer). These are not
recorded in the token tracker.

### Repository

`/repository/` lists every GO row that was ever extracted from a Compendium
upload. Filter by category, year, or source PDF; search subject,
order-number, or full text; click **View** on any row to jump to that order's
page in the PDF viewer.

### Evaluation

```bash
# from the project root (same folder as manage.py)
python evaluate_rag.py --questions eval_questions.json

# skip the faithfulness/relevance judge, force k, write to new files
python evaluate_rag.py --questions eval_questions.json --k 8 --no-judge \
    --csv-out eval_report_v2.csv --json-out eval_report_v2.json
```

The script calls `adaptive_query_with_citations()` exactly as `views.py`
does and writes one CSV row and one JSON entry per question.

`eval_questions.json` format (`source_compendium` is optional):

```json
{
  "title": "RAG Evaluation Test Set",
  "total_questions": 2,
  "questions": [
    { "id": 1, "question": "Within how many working days must a candidate apply for paper review?" },
    { "id": 2, "question": "What is the retirement age?", "source_compendium": "Compendium Volume II" }
  ]
}
```

| `source_compendium` value | What is searched |
|---|---|
| missing / `""` / `"all"` / `"any"` / `"*"` | all three compendium volumes together |
| `"Compendium Volume II"` | that volume only (case-insensitive) |
| `["Compendium Volume I", "Compendium Volume III"]` | those volumes only |

| Option | Default | Meaning |
|---|---|---|
| `--questions` | `eval_questions.json` | question file |
| `--k` | not passed | chunks sent to the LLM; if omitted the adaptive function's own default (10) is used |
| `--csv-out` / `--json-out` | `eval_report.csv` / `.json` | output files |
| `--sleep` | `2.0` | seconds between questions |
| `--max-retries` | `5` | attempts per question |
| `--max-wait` | `600` | stop the run if the API asks to wait longer than this (seconds) |
| `--no-judge` | off | skip faithfulness/relevance scoring |

Measured per question: `Retrieval(s)`, `LLM(s)`, `Other(s)`, `Total(s)`,
real `input_tokens` / `output_tokens` / `total_tokens` / `llm_calls`,
`tokens_estimate`, `judge_tokens`, `route`, `cited_from` (which volume the
citations came from), `refused`, `faithfulness`, `relevance`. See
`WORKFLOW.md` Part 6. If an older CSV with different columns exists, use new
`--csv-out` / `--json-out` names.

## Session model at a glance

| Session key | Meaning |
|---|---|
| `pdf_names` | List of PDFs currently selected for chat. Populated with every available PDF on a user's first visit; after that, exactly what the user chose (including empty). Deleted PDFs are removed automatically. |
| `active_pdf_name` | Which PDF the viewer previews. |
| `jump_page` | Transient, 1-indexed. Set by `select_pdf()`, consumed once by `index()`. |

`select_pdfs()` replaces the whole selection from the sidebar's checkbox form.
`select_pdf()` (used by the repository's View link) **adds** the PDF to the
selection and makes it active. `delete_pdf()` removes the PDF from both.

## Key files at a glance

| File | What it does |
|---|---|
| `models.py` | `GovernmentOrder` — one row per extracted order: number, date, subject, category, amendment flag, page ranges |
| `pdf_processing.py` | PDF page extraction, boundary-aware chunking, embedding, `EMBED_MODEL`, `get_embeddings` |
| `government_orders.py` | Category inference, date parsing, repository upsert (`save_government_orders`), metadata field matching |
| `citation.py` | Highlight-coordinate building for click-to-jump citations, including multi-page spans and fuzzy-match fallback |
| `formatting.py` | Converts a raw LLM answer into citation-linked, bullet-formatted HTML |
| `attachments.py` | `extract_attachment()` — PDF/image attachments are chunked (and OCR'd via Gemini if needed), capped at `MAX_ATTACH_CHUNKS` chunks passed to the answer prompt |
| `rag_utils.py` | LLM config (Gemini only) + prompts (`CITATION_PROMPT`, `TRANSLATE_PROMPT`, `COMPACT_PROMPT`, `ROUTER_PROMPT`, `GENERAL_PROMPT`), `TokenUsageTracker`, source formatting, retrieval (`retrieve_across_stores`), the router (`route_query`) and direct-reply (`answer_direct`) used for questions the documents can't answer, and the two public entry points: `query_with_citations()` and `adaptive_query_with_citations()` (defaults `k=10`, `fetch_k=25`) |
| `views.py` | Django views — `upload_pdf` (compendium), `upload_pdf_simple` (quick add), `query`, `select_pdf`, `select_pdfs`, `deselect_pdf`, `delete_pdf`, `repository`, plus `extract_pdf_content()` / `extract_pdf_content_simple()` and the `.pending_deletions.json` queue/sweep helpers |
| `admin.py` | Django admin registration for `GovernmentOrder` |
| `management/commands/backfill_gos.py` | One-off command to populate the repository from PDFs uploaded before this feature existed, without touching their vectorstores |
| `evaluate_rag.py` | Standalone script: runs `eval_questions.json` through `adaptive_query_with_citations()` the same way `views.py` does, measures retrieval/LLM/other/total time and real token usage, optionally scores faithfulness/relevance with an LLM judge, writes `eval_report.csv` and `eval_report.json`, resumes and retries safely |
| `eval_questions.json` | Question set: `id`, `question`, and an optional `source_compendium` |
| `index.html` | Unified upload modal (Quick / Compendium tabs), delete buttons in the Select dropdown, PDF.js viewer, language/detail toggles, mobile close button |
| `repository.html` | Filterable/searchable GO table with per-row "View" jump |
| `app.css` | All styling, including the responsive overlay sidebar on mobile |

For the complete, detailed data flow — useful if you're handing this project
to a different AI assistant or a new contributor — see **`WORKFLOW.md`**.