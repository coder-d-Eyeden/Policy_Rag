# Code Walkthrough: Education Policy Advisor (Batch 6)

This document provides an architectural and file-by-file code walkthrough of **EduPolicyAdvisorBatch6**, a Django-based Retrieval-Augmented Generation (RAG) and Government Order (GO) repository application built for the Higher Education Department, Government of West Bengal.

---

## 1. System Overview & Tech Stack

The application ingests multi-volume Government Order compendium PDFs (and arbitrary standalone PDFs), indexes them into per-document Chroma vector stores, catalogs structured GO metadata into SQLite, and serves a split-pane chat + PDF.js viewer UI with clickable, page- and line-accurate citation highlighting, on-demand Bengali translation, compact summaries, and single-query file/image attachments.

| Layer | Technology / Library | Active Configuration in Code |
|---|---|---|
| **Web Framework** | Django 5.0 (`rag_ui`, `ragapp`) | SQLite (`db.sqlite3`), Session-based state, Django cache |
| **Static & Media Serving** | WhiteNoise + `django.views.static.serve` | `CompressedManifestStaticFilesStorage`, media at `others/documents/` |
| **LLM** | OpenAI via `langchain-openai` (`ChatOpenAI`) | `gpt-4o-mini`, `temperature=0`, `max_tokens=5000` (`ragapp/services/rag_utils.py`) |
| **Embeddings** | OpenAI via `langchain-openai` (`OpenAIEmbeddings`) | `text-embedding-3-small`, 1536 dimensions (`ragapp/services/pdf_processing.py`) |
| **Vector Store** | ChromaDB via `langchain-chroma` | One persistent directory per PDF under `vectorstores/vs_others/documents/` |
| **PDF Processing** | PyMuPDF (`pymupdf<2.0`, imported as `fitz`), `pypdf` | `find_tables()`, text extraction, word bounding boxes, 150 DPI PNG rasterization |
| **Frontend** | Bootstrap 5.3.3, PDF.js 3.11.174 (CDN), Vanilla JS | Split-pane resizable PDF viewer, lazy page rendering, client-side search |
| **Deployment** | Gunicorn + Render (`build.sh`) | Pre-built vectorstores tracked in Git; `collectstatic`, `migrate`, `backfill_gos` |

```mermaid
flowchart LR
    subgraph Ingestion ["Ingestion Pipeline"]
        PDF["Uploaded PDF"] --> Mode{"Upload Mode"}
        Mode -->|"Compendium (upload_pdf)"| Table["PyMuPDF find_tables() + extract_pdf_content()"]
        Table --> DB["SQLite: GovernmentOrder"]
        Table --> Chunk["chunk_documents_new() (6000 chars / 500 overlap)"]
        Mode -->|"Quick Add (upload_pdf_simple)"| Simple["extract_pdf_content_simple()"]
        Simple --> Chunk
        Chunk --> Embed["OpenAI text-embedding-3-small -> ChromaDB"]
    end

    subgraph Query ["Query & Citation Pipeline"]
        Q["User Query + Optional Attachment"] --> Att["attachments.py: extract_attachment()"]
        Q --> Ret["rag_utils.py: retrieve_across_stores()"]
        Att --> Prompt["CITATION_PROMPT -> gpt-4o-mini"]
        Ret --> Prompt
        Prompt -->|"Refusal < 250 chars"| Router["route_query() -> direct/retrieval"]
        Router -->|"direct"| Direct["GENERAL_PROMPT -> answer_direct()"]
        Prompt -->|"Grounded Answer"| Renum["citation.py: renumber_citations()"]
        Renum --> Cite["citation.py: build_citation_data()"]
        Cite --> Html["formatting.py: format_answer_html()"]
        Html --> UI["index.html + PDF.js Highlight Overlay"]
    end
```

---

## 2. Project & Module Layout

### Core Django Project (`rag_ui/`)
- [rag_ui/settings.py](file:///H:/EduPolicyAdvisorBatch6/rag_ui/settings.py): Loads `.env`, enforces `DJANGO_SECRET`, configures `DEBUG`, `RENDER_EXTERNAL_HOSTNAME` (`ALLOWED_HOSTS` & `CSRF_TRUSTED_ORIGINS`), WhiteNoise static storage, SQLite, `MEDIA_ROOT` (`others/documents`), `VECTORSTORE_ROOT` (`vectorstores/vs_others/documents`), and `X_FRAME_OPTIONS = 'SAMEORIGIN'`.
- [rag_ui/urls.py](file:///H:/EduPolicyAdvisorBatch6/rag_ui/urls.py): Mounts `/admin/`, `ragapp.urls` at `/`, and explicitly serves `/media/<path>` in both dev and prod via `django.views.static.serve`.
- [rag_ui/wsgi.py](file:///H:/EduPolicyAdvisorBatch6/rag_ui/wsgi.py) & [rag_ui/asgi.py](file:///H:/EduPolicyAdvisorBatch6/rag_ui/asgi.py): Standard Django WSGI/ASGI entry points.

### Django App (`ragapp/`)
- [ragapp/models.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/models.py): Defines the `GovernmentOrder` model.
- [ragapp/urls.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/urls.py): Routes UI pages, query/toggle endpoints, selection actions, upload endpoints, and deletion.
- [ragapp/views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py): HTTP request handlers, session/cache management, and repository browsing.
- [ragapp/management/commands/backfill_gos.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/management/commands/backfill_gos.py): Re-extracts the three pre-loaded compendiums into `GovernmentOrder` rows without touching vectorstores.
- [ragapp/management/commands/build_vectorstores.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/management/commands/build_vectorstores.py): CLI command to run `process_pdf()` across the pre-loaded compendiums (`--force`, `--only`).
- [ragapp/templates/ragapp/index.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/index.html): Main chat interface, upload modal, PDF.js viewer, search bar, and citation/toggle scripts.
- [ragapp/templates/ragapp/repository.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/repository.html): Filterable/searchable repository table of `GovernmentOrder` records.
- [ragapp/static/ragapp/css/app.css](file:///H:/EduPolicyAdvisorBatch6/ragapp/static/ragapp/css/app.css): Responsive layout styling, sidebar resizer, chat bubbles, PDF highlight boxes, and mobile drawer behavior.

### Application Services (`ragapp/services/`)
- [ragapp/services/ingestion.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/ingestion.py): Compendium and simple PDF text extraction (`extract_pdf_content()`, `extract_pdf_content_simple()`, `process_pdf()`), Chroma caching (`_get_vectorstore()`), `get_vs_dir()` path mapping, `PROTECTED_PDFS`, and Windows `.pending_deletions.json` cleanup helpers.
- [ragapp/services/pdf_processing.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/pdf_processing.py): Embedding factory (`get_embeddings()`), chunking (`chunk_documents()`, `chunk_documents_new()`), and resumable rate-limited Chroma indexing (`_build_store()`, `_add_in_batches()`).
- [ragapp/services/government_orders.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/government_orders.py): Date parsing (`parse_go_date()`), keyword-based category inference (`infer_category()`), metadata key lookup (`_find_metadata_field()`), and DB upsert (`save_government_orders()`).
- [ragapp/services/rag_utils.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/rag_utils.py): LLM factory (`get_llm()`), `TokenUsageTracker`, prompt templates, multi-store retrieval (`retrieve_across_stores()`), adaptive routing (`adaptive_query_with_citations()`), translation, and condensation.
- [ragapp/services/attachments.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/attachments.py): Per-query PDF/image attachment extraction with PyMuPDF and multimodal LLM OCR fallback.
- [ragapp/services/citation.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/citation.py): Matches answer sentences back to chunk spans, maps them to normalized PyMuPDF word/line bounding boxes (`build_citation_data()`), and renumbers citations sequentially (`renumber_citations()`).
- [ragapp/services/formatting.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/formatting.py): Converts markdown bullet lists and `[n]` tags into safe, clickable HTML.

### Evaluation & Auxiliary Scripts (`eval/` & root)
- [eval/evaluate_rag.py](file:///H:/EduPolicyAdvisorBatch6/eval/evaluate_rag.py): Production-aligned batch evaluator measuring latency, token usage, routing, and citations (LLM judge disabled for cost).
- [eval/evaluate_rag_with_accuracy.py](file:///H:/EduPolicyAdvisorBatch6/eval/evaluate_rag_with_accuracy.py): Full evaluator including `JUDGE_PROMPT` / `judge_answer()` (1–5 Faithfulness and Relevance scores).
- [eval/prev_evaluate_rag.py](file:///H:/EduPolicyAdvisorBatch6/eval/prev_evaluate_rag.py): Legacy single-store evaluator using `HuggingFaceEmbeddings` and `Hit@k`/`MRR`/`Precision@k` metrics.
- [new.py](file:///H:/EduPolicyAdvisorBatch6/new.py): Utility script generating `folder_structure.txt`.

---

## 3. Data Model & Repository Persistence

### `GovernmentOrder` ([ragapp/models.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/models.py#L4-L25))
Each extracted GO from a compendium upload creates or updates one row in SQLite:
- **Identification**: `source_pdf` (indexed filename), `order_number` (indexed string), `date` (`DateField`, nullable/indexed), `year` (integer, indexed), `subject` (`TextField`).
- **Classification**: `category` (indexed string, default `"Uncategorized"`), `is_amendment` (`BooleanField`, default `False`).
- **Page Mapping**: `book_page_start`, `book_page_end` (internal printed page numbers), `pdf_page_start`, `pdf_page_end` (1-indexed physical PDF pages).
- **Content**: `full_text` (`TextField`).
- **Indexing & Ordering**: Composite index on `["category", "year"]`; default ordering `["-date", "order_number"]`.

### Metadata Normalization & Upsert ([ragapp/services/government_orders.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/government_orders.py))
- **`_find_metadata_field(metadata, patterns)`**: Compendium index tables have inconsistent column headers across volumes. Regex patterns (`_GO_NO_PATTERNS`, `_GO_DATE_PATTERNS`, `_GO_SUBJECT_PATTERNS`) match metadata dictionary keys case-insensitively.
- **`parse_go_date(date_str)`**: Tries 12 `strptime` formats directly, then searches with `_DATE_PATTERN` to extract embedded dates before retrying the formats.
- **`infer_category(subject_text)`**: Performs rule-based matching against `CATEGORY_KEYWORDS` (12 categories such as `"Pay & Allowances"`, `"Retirement & Pension"`, `"Leave"`, `"Recruitment & Appointment"`, etc.), defaulting to `"Uncategorized"` with zero LLM calls.
- **`save_government_orders(output, source_pdf)`**: Upserts via `GovernmentOrder.objects.update_or_create(source_pdf=source_pdf, order_number=order_number, pdf_page_start=pdf_pages[0], defaults=...)`.

---

## 4. Document Ingestion & Vectorstore Building

Two upload routes exist in [ragapp/views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py), both gated by `os.getenv("ALLOW_UPLOADS") == "True"` and decorated with `@require_POST`.

### 4.1 Compendium Mode (`upload_pdf` & `extract_pdf_content`)
1. **Input**: Receives `pdf_file` plus three 0-indexed integers: `table_start_page`, `table_end_page`, and `starting_page` ([views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py#L45-L102)).
2. **Table Extraction** ([`extract_pdf_content`](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/ingestion.py#L131-L263)):
   - Opens the PDF via `fitz.open(pdf_path)` and iterates `range(table_start_page, table_end_page + 1)`.
   - Calls PyMuPDF's `page.find_tables()`, treats `data[0]` as column headings, and builds one `row_dict` per row with `"Doc Name"` and sequential `"new_id"`.
3. **Book-to-PDF Page Resolution**:
   - Splits `"Page No."` on `"-"` to collect `book_pages` (integers).
   - Computes 0-indexed PDF page indices via `starting_page + book_page - 1`. Rows without numeric `"Page No."` entries are skipped.
4. **Order Text Assembly**:
   - Iterates `range(start_page, end_page + 1)` for each GO, calling `doc[page_index].get_text()`.
   - Builds `page_contents` (`pdf_page_index`, 1-indexed `pdf_page`, `book_page`, `text`) and concatenates `Content`.
5. **Persistence**: Calls `save_government_orders()`, then checks whether `vs_dir` is missing or contains `.incomplete` before chunking and embedding.

### 4.2 Quick Add Mode (`upload_pdf_simple` & `extract_pdf_content_simple`)
- [`extract_pdf_content_simple`](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/ingestion.py#L96-L128) extracts non-empty text page-by-page across the entire PDF and wraps it into a **single** entry matching `extract_pdf_content`'s output schema (`book_page: None`).
- Bypasses `save_government_orders()` (no repository rows created) and feeds directly into `chunk_documents_new()` and `build_vectorstore_new()`.

### 4.3 Boundary-Aware Chunking & Resumable Embedding ([ragapp/services/pdf_processing.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/pdf_processing.py))
- **`chunk_documents_new(output)`** ([lines 131–177](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/pdf_processing.py#L131-L177)):
  - Splits each GO's `Content` using `chunk_size = 6000` and `overlap = 500`.
  - Tracks cumulative character offsets of `Page_contents` so every chunk knows the exact list of physical PDF pages (`chunk_pages`) and book pages (`chunk_book_pages`) it spans. These are serialized as comma-separated strings (e.g., `"45,46"`) because ChromaDB metadata values must be scalar primitives.
- **`_build_store()` & `_add_in_batches()`** ([lines 55–92](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/pdf_processing.py#L55-L92)):
  - Writes a `.incomplete` marker file in `persist_dir` before starting and deletes it upon completion.
  - Assigns deterministic IDs (`f"{prefix}-{i}"`) and queries `vs.get(include=[])["ids"]` to skip already-embedded chunks, making interrupted builds safely resumable.
  - Embeds in batches of `EMBED_BATCH_SIZE = 10`, sleeps proportionally to `EMBED_TOKENS_PER_MIN` (default `25000`), and retries 429/quota exceptions up to `EMBED_MAX_RETRIES = 6` with a 60-second backoff (failing fast on `"perday"` quota errors).

### 4.4 Vectorstore Path Convention (`get_vs_dir`)
Defined in [ragapp/services/ingestion.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/ingestion.py#L83-L93), `get_vs_dir(pdf_path)` replaces the top-level relative directory (`others`) with `vs_others`, mapping `others/documents/<name>.pdf` to `vectorstores/vs_others/documents/<name>.pdf/`.

---

## 5. Query, Attachment & Adaptive RAG Pipeline

### 5.1 Request Lifecycle (`views.query`)
When the user submits the ask form (`POST /query/` -> [`query`](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py#L317-L393)):
1. **Attachment Processing** ([`ragapp/services/attachments.py`](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/attachments.py#L63-L114)):
   - If `request.FILES.get("attachment")` is present, `extract_attachment()` enforces `MAX_UPLOAD_MB = 10` and allowed extensions (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`).
   - For PDFs, reads text per page via `fitz`; if a page has `< 30` characters (scanned) and `ocr_used < MAX_OCR_PAGES` (`8`), renders a 150 DPI PNG and calls `_ocr()` (sending a multimodal `HumanMessage` with base64 image data to `get_llm()`).
   - Splits extracted text on paragraph boundaries into `CHUNK_CHARS = 1500` chunks tagged with `"is_attachment": True`.
   - If `len(chunks) > MAX_ATTACH_CHUNKS` (`5`), `_top_chunks()` embeds the query and attachment chunks via `get_embeddings()`, ranks by cosine similarity, and keeps the top 5 in original page order.
2. **Vectorstore Loading**: Opens cached `Chroma` instances via `@lru_cache(maxsize=8) _get_vectorstore(vs_dir)` for every filename in `request.session["pdf_names"]`.
3. **Adaptive RAG Call**: Invokes `adaptive_query_with_citations(..., skip_translation=True, store_names=pdf_names, extra_docs=extra_docs, tracker=tracker)`.
4. **Post-Processing & Caching**:
   - Calls `renumber_citations()` to normalize citation IDs sequentially (`[1], [2], ...`).
   - Renders HTML via `format_answer_html()`.
   - Stores `{"en_full", "bn_full", "citation_data"}` in Django's cache under `last_query_<session_key>` for 1,800 seconds (30 minutes).

### 5.2 Balanced Multi-Store Retrieval (`retrieve_across_stores`)
Implemented in [ragapp/services/rag_utils.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/rag_utils.py#L343-L406):
- Runs `vs.similarity_search_with_score(query, k=per_store_k)` across every selected PDF store (`per_store_k = max(fetch_k, k)`, with `fetch_k=25` and `k=14` default in `adaptive_query_with_citations`).
- Tags `doc.metadata["source_pdf"]` and sorts all hits ascending by L2 distance (`best = all_hits[0][1]`).
- Computes a relative distance threshold: `cutoff = best * (1 + rel_margin)` where `rel_margin = 0.45`.
- **Two-pass selection with per-store cap**:
  - When `num_stores > 1`, `max_per_store = max(k // num_stores + 2, 4)` (e.g., `6` when searching 3 volumes with `k=14`).
  - **Pass 1** picks hits `<= cutoff` without exceeding `max_per_store` per volume, preventing one large volume from starving others.
  - **Pass 2** backfills remaining slots up to `k` from hits `<= cutoff`.
  - **Safety net** guarantees at least `min_keep = 4` chunks even if scores exceed `cutoff`.
- In `query_with_citations()`, if `extra_docs` (from an attachment) are provided, they are placed **first** and retrieved chunks are trimmed to `max(0, k - len(extra_docs))`.

### 5.3 Adaptive Routing & Generation (`adaptive_query_with_citations`)
Implemented in [ragapp/services/rag_utils.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/rag_utils.py#L469-L523):
- **Fast 1-call path**: Always retrieves and runs `CITATION_PROMPT | get_llm() | StrOutputParser()` first.
- **`clean_citations()`**: Only strips `[n]` markers if the response is a short pure refusal (`startswith("the provided text does not contain sufficient information")` and `len < 200`), preventing partial-caveat answers from losing valid citations.
- **Fallback router**: If the trimmed answer starts with the refusal marker and is `< 250` chars, `route_query()` invokes `ROUTER_PROMPT` to classify the query as `"direct"` (greetings/general knowledge) or `"retrieval"` (domain policy question with missing info). Only `"direct"` invokes `answer_direct()` (`GENERAL_PROMPT`) and clears `retrieved = []`.

### 5.4 On-Demand Translation, Condensation & Formatting
- **Lazy Bengali & Compact endpoints** ([ragapp/views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py#L396-L448)):
  - `POST /get_bengali/` checks the session-keyed cache; if `bn_full` is `None`, calls `translate_to_bengali()` (`TRANSLATE_PROMPT` instructs formal Bengali while preserving English administrative terms and `[n]` markers), caches it, and returns rendered HTML.
  - `POST /get_compact/` takes `lang` (`"en"` or `"bn"`), ensures `bn_full` exists if `lang == "bn"`, invokes `get_compact_variant()` (`COMPACT_PROMPT`), and returns rendered HTML.
- **HTML Rendering** ([ragapp/services/formatting.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/formatting.py#L5-L49)):
  - Escapes HTML via `django.utils.html.escape`.
  - Detects bulleted output starting with `*`, `-`, or `•` and splits into an optional intro `<p>` plus `<ul class="answer-list"><li>...</li></ul>`.
  - `_linkify_single_text()` converts known `[n]` markers into `<a href="#" class="citation-link" data-citation="n">[n]</a>`.

---

## 6. Word-Level Citation & PDF.js Highlighting

### 6.1 Sequential Renumbering (`renumber_citations`)
In [ragapp/services/citation.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/citation.py#L347-L379), raw LLM citations (e.g., `[4], [11], [2]`) are ordered by first appearance in `answer_text`, resolved against `retrieved_docs` via `build_citation_data()`, and remapped to sequential `[1], [2], [3]...` in both the answer text and `citation_data`.

### 6.2 Span & Coordinate Extraction ([ragapp/services/citation.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/citation.py))
`build_citation_data()` handles each cited chunk:
1. **Attachment Shortcut**: If `metadata.get("is_attachment")` is true, emits a card with `pdf_url: None` and a 700-char cleaned snippet.
2. **Cross-OS Path Resolution**: Uses `ntpath.basename()` on `Doc Name` / `source_pdf` so Windows-style paths stored inside pre-built Chroma metadata resolve properly on Linux deployments (`settings.MEDIA_ROOT`).
3. **Passage Localization (`get_cited_span`)** ([lines 68–109](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/citation.py#L68-L109)):
   - Splits `answer_text` into sentences (supporting `.`, `!`, `?`, and Bengali danda `\u0964`) and isolates sentences citing `[cited_id]`.
   - Builds 3-gram (falling back to 2-gram) sets of alphanumeric-normalized word keys (`_key()`), scans `chunk_text`, clusters nearby hits (`max_gap=40`), selects the densest cluster, and widens outward up to 40 words to full sentence boundaries (`_expand_to_sentence()`).
4. **PDF Word-Box Matching (`get_highlights`)** ([lines 165–213](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/citation.py#L165-L213)):
   - Opens the PDF with PyMuPDF and reads `page.get_text("words")` across all `chunk_pages` (supporting multi-page GOs).
   - `_find_span_in_keys()` first tries exact prefix/suffix sequence matching (`L = 4, 3, 2` words), then falls back to 3-gram/2-gram clustering if PyMuPDF text extraction differs due to hyphenation or ligatures.
   - Merges word bounding boxes per `(block, line)` tuple into line rectangles and normalizes coordinates `[0..1]` against page width and height.
   - **Fallback**: If `len(span_words) < 8` (`MIN_SPAN_WORDS`) or `get_highlights()` returns empty, sets `approx = True` and attempts to highlight the entire chunk text, falling back to the first `45` words (`FALLBACK_WORDS`).

### 6.3 Frontend Viewer & Highlight Overlay ([index.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/index.html#L830-L1524))
- Renders PDFs lazily using an `IntersectionObserver` (`rootMargin: '700px 0px'`). Each `.pdf-page` stacks four layers: `<canvas>`, `.hl-layer`, `.search-layer`, and `.textLayer`.
- Clicking any `.citation-link` or `.citation-card` looks up its record in `#citation-data-json`, opens the sidebar, loads the target PDF if different from `currentPdfUrl`, draws percentage-positioned `.hl-box` divs on `.hl-layer`, and invokes `startJump()` to scroll directly to the first highlight box.
- Includes a full client-side PDF search engine (`getPageIndex`, `runSearch`, `rectsForRange`) bound to `Ctrl+F` when hovering or focused in the sidebar.

---

## 7. Repository Browser, Session Model & PDF Deletion

### 7.1 Session State ([ragapp/views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py))
| Session Key | Managed By | Purpose |
|---|---|---|
| `pdf_names` | `_ensure_default_selection`, `select_pdfs`, `select_pdf`, `deselect_pdf`, `delete_pdf`, `upload_pdf*` | List of PDF filenames searched during chat. Defaults to all PDFs with existing vectorstores on first visit. |
| `active_pdf_name` | Same as above | PDF currently loaded in the PDF.js preview sidebar. |
| `jump_page` | `select_pdf` (set), `index` (popped once) | 1-indexed page number to jump to when opening a GO from `/repository/`. |

### 7.2 Repository View ([views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py#L521-L558) & [repository.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/repository.html))
- Filters `GovernmentOrder.objects.all()` by GET parameters `category`, `year`, `source_pdf`, and `q` (`subject`, `order_number`, or `full_text` `icontains`), paginated at 25 orders per page.
- Each row's **View** button links to `select_pdf/<source_pdf>/?page=<pdf_page_start>`, adding that volume to `pdf_names` if absent, setting `active_pdf_name`, and jumping directly to the GO's start page.

### 7.3 Deletion & Windows Chroma File-Lock Queue (`delete_pdf`)
Implemented in [ragapp/views.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/views.py#L162-L287) with queue helpers in [ragapp/services/ingestion.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/ingestion.py#L25-L67):
1. Refuses deletion if `ALLOW_UPLOADS != "True"` or `pdf_name in PROTECTED_PDFS` (`compendium_vol_I.pdf`, `compendium_vol_II.pdf`, `compendium_vol_III.pdf`).
2. Guards against path traversal using `os.path.realpath(pdf_path).startswith(real_root + os.sep)`.
3. Attempts to release Chroma's memory-mapped SQLite/HNSW handles (`vs._client._system.stop()`, `vs.delete_collection()`, `_get_vectorstore.cache_clear()`, `gc.collect()`).
4. Runs `shutil.rmtree(vs_dir)`. On Windows, if `data_level0.bin` remains locked by the active process, the path is persisted to `vectorstores/.pending_deletions.json` and automatically swept by `_sweep_pending()` on subsequent `index()` requests (succeeding after a server restart).
5. Deletes matching `GovernmentOrder` rows, retries removing the PDF file up to 6 times, and updates session lists.

---

## 8. Evaluation Pipeline & Management Commands

### 8.1 Evaluation Scripts (`eval/`)
- **[eval/evaluate_rag.py](file:///H:/EduPolicyAdvisorBatch6/eval/evaluate_rag.py)** & **[eval/evaluate_rag_with_accuracy.py](file:///H:/EduPolicyAdvisorBatch6/eval/evaluate_rag_with_accuracy.py)**:
  - Insert `BASE_DIR` onto `sys.path`, bootstrap Django (`django.setup()`), and load `.env` so they call the exact same `adaptive_query_with_citations()` used by `views.py`.
  - Instrument `ragapp.services.rag_utils.retrieve_across_stores` (`install_retrieval_timer()`) and extend `TokenUsageTracker` (`TimedTracker`) to separate `Retrieval(s)`, `LLM(s)`, `Other(s)`, and `Total(s)`.
  - Support per-question `source_compendium` filtering, incremental JSON/CSV saving, automatic retry/resume (pruning failed rows on startup), exponential backoff on `429`, automatic `k` reduction (`cur_k - 2`) on `413`, and clean termination (`RunLimitReached`) on daily quota or billing errors.
  - `eval/evaluate_rag_with_accuracy.py` runs an LLM-as-judge (`JUDGE_PROMPT`, 1–5 Faithfulness & Relevance) on non-refused retrieval answers unless `--no-judge` is passed; `eval/evaluate_rag.py` bypasses the judge (`judge_tokens = 0`) to save API costs.

### 8.2 Management Commands & Deployment
- **[build.sh](file:///H:/EduPolicyAdvisorBatch6/build.sh)**: Installs dependencies, runs `collectstatic`, `migrate`, and `backfill_gos`. Vectorstore rebuilding (`build_vectorstores --force`) is commented out because pre-built Chroma stores are committed in `vectorstores/`.
- **[backfill_gos.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/management/commands/backfill_gos.py)** & **[build_vectorstores.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/management/commands/build_vectorstores.py)**: Hardcode the 0-indexed table bounds and content offsets for the three base volumes:
  - `compendium_vol_I.pdf`: `(7, 13, 15)`
  - `compendium_vol_II.pdf`: `(7, 24, 25)`
  - `compendium_vol_III.pdf`: `(7, 12, 13)`

---

## 9. Codebase Observations & Technical Debt

During analysis of the source files, a few inconsistencies and cleanup candidates were observed:

1. **Documentation vs. Active OpenAI Backend**: [README.md](file:///H:/EduPolicyAdvisorBatch6/README.md), [workflow.md](file:///H:/EduPolicyAdvisorBatch6/workflow.md), and [sample.env](file:///H:/EduPolicyAdvisorBatch6/sample.env) still reference `GOOGLE_API_KEY` / Gemini, whereas [ragapp/services/rag_utils.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/rag_utils.py) and [ragapp/services/pdf_processing.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/pdf_processing.py) actively use `OPENAI_API_KEY` (`gpt-4o-mini` and `text-embedding-3-small`), as documented in [MIGRATION_REPORT.md](file:///H:/EduPolicyAdvisorBatch6/MIGRATION_REPORT.md). `sample.env` also omits `OPENAI_API_KEY` and `ALLOW_UPLOADS`.
2. **Retrieval `k` Parameter Discrepancy**: `README.md` lists `k=10` and `rel_margin=0.25`, while `adaptive_query_with_citations()` in [ragapp/services/rag_utils.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/rag_utils.py#L469) defaults to `k=14`, `fetch_k=25`, and `query_with_citations()` passes `rel_margin=0.45` (and `eval/evaluate_rag.py` uses `DEFAULT_K = 8` only as a baseline when shrinking `k` on HTTP 413 errors).
3. **`is_amendment` Field Unused at Ingestion**: `GovernmentOrder.is_amendment` exists in [ragapp/models.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/models.py#L11) and renders a badge in [repository.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/repository.html#L58), but `save_government_orders()` in [ragapp/services/government_orders.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/services/government_orders.py#L161-L175) does not populate it.
4. **Commented-Out `admin.py`**: [ragapp/admin.py](file:///H:/EduPolicyAdvisorBatch6/ragapp/admin.py) is entirely commented out and references legacy field names (`go_number`, `is_current`, `needs_review`, `supersedes`) removed in migration `0002`.
5. **Template Context Gap for `attachment_name`**: [index.html](file:///H:/EduPolicyAdvisorBatch6/ragapp/templates/ragapp/index.html#L213) checks `{% if attachment_name %}` to render a `📎` badge on the submitted user bubble, but `views.query()` does not pass `attachment_name` in its render context.
6. **Legacy Parameters & Constants**: `ragapp/services/rag_utils.py` retains unused constants (`GROQ_MODEL`, `LLM_REPO`) and unused parameters (`use_mmr`, `score_threshold` on `query_with_citations`).
