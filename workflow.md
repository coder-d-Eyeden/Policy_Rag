# Detailed Workflow

This document describes, step by step, everything that happens from the moment
a Government Order compendium PDF is uploaded to the moment a cited, clickable
answer appears on screen — plus the parallel Government Order Repository that
gets populated alongside it, the optional attachments pipeline, the delete
flow, and the automated evaluation pipeline used to measure how fast and how
token-efficient the system is. It's written to be handed to a different AI
assistant or a new contributor as complete context for this project.

---

## Part 0 — What this system is

A Django app for compendium PDFs that each contain:

1. An **index table** near the front, listing every Government Order (GO) in
   the volume: a serial number, Subject, Order No., Date, and a book "Page No."
   (or page range) telling you where that order's actual text lives.
2. The **actual order text**, laid out later in the same PDF, paginated using
   its own internal book-page numbers — which do **not** match the PDF's raw
   page indices (there's front matter, multiple volumes, etc. in between).

The system extracts that table, resolves book pages to real PDF pages, stores
every order as a first-class row in a **Government Order Repository** (a
Django model, browsable/filterable/searchable), *and* chunks + embeds the
order text into a vectorstore for RAG-based question answering. Both are kept
in sync from a single extraction pass — there's no separate manual data-entry
step for either.

A **second upload mode** ("Quick add") handles arbitrary PDFs that don't
follow the compendium layout: text is extracted page-by-page, chunked, and
embedded, but **no repository rows are created**. Both modes share the same
downstream retrieval pipeline, so the chat sees both kinds of PDFs
identically.

A separate, standalone **evaluation pipeline** runs a fixed set of questions
through the same adaptive RAG function the web app uses and records latency,
token usage, routing and LLM-judged answer quality (Part 6).

### Module layout

| Module | Responsibility |
|---|---|
| `pdf_processing.py` | Page extraction (`extract_pages`), chunking (`chunk_documents`, `chunk_documents_new`), embedding (`build_vectorstore`, `build_vectorstore_new`), `EMBED_MODEL` constant, `get_embeddings()` factory |
| `government_orders.py` | Date parsing (`parse_go_date`), category inference (`infer_category`), repository upsert (`save_government_orders`), metadata field matching (`_find_metadata_field`, `_GO_NO_PATTERNS`, `_GO_DATE_PATTERNS`, `_GO_SUBJECT_PATTERNS`) |
| `citation.py` | Highlight-coordinate building: `build_citation_data`, `get_cited_span`, `_find_span_in_keys`, `get_highlights`, `clean_text`, `make_snippet`, `get_lines_used` (kept for compatibility) |
| `formatting.py` | Answer HTML rendering (`format_answer_html`) |
| `attachments.py` | `extract_attachment()` — extracts text from an attached PDF/image (with OCR fallback) into Documents |
| `rag_utils.py` | LLM config (`get_llm`, Gemini only), `TokenUsageTracker`, `count_tokens`, prompts (`CITATION_PROMPT`, `TRANSLATE_PROMPT`, `COMPACT_PROMPT`, `ROUTER_PROMPT`, `GENERAL_PROMPT`), `format_docs_with_citations`, `clean_citations`, `extract_citations`, `translate_to_bengali`, `condense_answer`, `get_compact_variant`, router (`route_query`), direct reply (`answer_direct`), retrieval (`retrieve_across_stores`), debug helpers (`_print_docs`, `_get_page`, `_doc_name`, `_print_token_summary`), and the two public entry points `query_with_citations` and `adaptive_query_with_citations`. The relevance grader/query rewriter (`grade_relevance`, `rewrite_query`, `GRADE_PROMPT`, `REWRITE_PROMPT`) and the regex small-talk shortcut (`is_small_talk`, `DIRECT_PROMPT`, `_SMALL_TALK_RE`) are **no longer in the file**. The file also still has leftover imports from the earlier monolithic version (`extract_pages`, `build_vectorstore_new`, `save_government_orders`, `format_answer_html`, etc.) that it doesn't use itself. |
| `views.py` | All Django views, the two upload paths, the delete flow with pending-deletion queue, `extract_pdf_content`, `extract_pdf_content_simple` |
| `evaluate_rag.py` | Standalone evaluation script — not part of the Django app's request path at all (Part 6) |

`views.py` imports from `pdf_processing` and `government_orders` for the
upload flow, from `attachments` for the query flow's optional attachments,
and from `rag_utils` for the answer flow.

---

## Part 1 — Uploading and processing a PDF

The app supports two upload paths, unified behind a single "＋ Add a PDF to the
knowledge base" button and a mode switcher inside the modal:

- **Compendium** — the original flow. Parses the index table, populates the
  repository, chunks per GO boundary, embeds. Full metadata.
- **Quick add** — page-by-page text extraction, no table, no repository.
  Chunks and embeds normally. Best for one-off PDFs.

Both paths share the same `MEDIA_ROOT` and the same vectorstore layout, so
downstream retrieval, citations, and the delete flow treat them identically.

### 1.1 Upload (Compendium mode)

The user opens the modal, selects **Compendium**, picks a PDF, and fills in
three numeric fields: `table_start_page`, `table_end_page`, `starting_page`.
`views.py`'s `upload_pdf` view receives the file via `request.FILES["pdf_file"]`
and the three numbers via `request.POST`. If any of the three aren't valid
integers, the upload is rejected with an error rather than processed. Uploads
are only accepted when the `ALLOW_UPLOADS` environment variable is `True`.

### 1.2 What the three page numbers mean, and how to find them

All three are **0-indexed** (PyMuPDF/`fitz` convention) — a PDF viewer showing
"page 8" is index `7`.

- **`table_start_page` / `table_end_page`** — the PDF page range where the
  compendium's own index table is physically printed. Open the PDF, find
  where that table starts and ends, subtract 1 from each viewer page number.
- **`starting_page`** — resolves book-page numbers to real PDF pages via:
  ```
  pdf_page_index = starting_page + book_page - 1
  ```
  To find it: locate where book-page `1` (the table's first entry) actually
  starts in the PDF, note its viewer page, subtract 1, then solve for
  `starting_page` using the formula above with that entry's actual book page
  (usually 1, but **not always** — see the sanity check below).

**Example (Vol. I of this project):** index table on viewer pages 8–14 → PDF
indices 7–13. Content starts at viewer page 16 (index 15), and the table's
first entry has book page 1 → `starting_page = 15 + 1 - 1 = 15`. So the upload
form was filled `(7, 13, 15)`.

**Sanity checks before trusting these numbers:**

- Pick an entry from the **middle** of the table (not just the first row),
  note its book page, and verify `starting_page + book_page - 1` lands on
  the *correct* PDF page. Multi-volume compendiums sometimes continue
  pagination across volumes (Vol. II might start at book page 624, not 1).
- A discontinuity **mid-document** (an inserted unnumbered page, a re-numbered
  appendix) breaks the single-offset assumption for everything after it — this
  pipeline currently has no support for multiple offsets within one PDF.
- After extraction, compare `Output records: N` (printed to the console) with
  the actual row count of the table — a lower number usually means some rows
  had an unparseable `Page No.` column and were silently skipped (see 1.4).

### 1.3 File storage / deduplication

`views.py` saves the file to `MEDIA_ROOT` (`others/documents/`) under its
**original filename** — no UUID prefixing. If a file with that name already
exists there, the upload step is skipped and the existing file is reused.
This applies to both upload modes.

### 1.4 Table + content extraction — `extract_pdf_content()` (in `views.py`)

For every page in `[table_start_page, table_end_page]`, PyMuPDF's
`page.find_tables()` extracts any tables on that page. Each row becomes a
dict keyed by that table's own column headings (`Subject`, `Order No.`,
`Date`, `Page No.`, etc.), plus:

- `"Doc Name"` — the PDF's file path
- `"new_id"` — a running counter, unique per row

**Page number resolution:** each row's `Page No.` (e.g. `"217"` or `"217-219"`)
is parsed into one or more book page numbers. Each is converted to a real PDF
page index via `starting_page + book_page - 1`. Both the raw book pages
(`book_pages`) and resolved PDF indices are stored on the row.

**Rows with an unparseable `Page No.`** (blank, non-numeric, typo) produce an
empty `book_pages` list and are **silently dropped** — not flagged to the
user. This is a known gap.

**Content extraction:** for each surviving row, every PDF page in its
resolved range is opened and its text extracted **page by page** — each
page's text is kept as its own entry in `page_contents`, tagged with
`pdf_page_index` (0-indexed), `pdf_page` (1-indexed, for PDF.js), and
`book_page`. Book pages within a range are assumed to increment contiguously
alongside the PDF page range — computed by offsetting from the range's
*first* book page.

The final `output` list — used by everything downstream — looks like:

```python
[
  {
    "Content": "<concatenated text of every page in this entry>",
    "Meta_data": {
        "Doc Name": "...", "new_id": 1, "Subject": "...", "Order No.": "...",
        "Date": "...", "Page No.": "217 - 219",
        "book_page": 217, "book_pages": [217, 218, 219],
        "pdf_page_index": 216, "pdf_pages": [217, 218, 219],
    },
    "Page_contents": [
        {"pdf_page_index": 216, "pdf_page": 217, "book_page": 217, "text": "..."},
        {"pdf_page_index": 217, "pdf_page": 218, "book_page": 218, "text": "..."},
        {"pdf_page_index": 218, "pdf_page": 219, "book_page": 219, "text": "..."},
    ],
  },
  ...
]
```

### 1.5 Populating the Government Order Repository — `save_government_orders()` (`government_orders.py`)

This runs **unconditionally on every Compendium upload POST** (even re-uploads
of an already-processed PDF), separately from — and before — the (possibly
skipped) embedding step. Extraction is cheap; embedding is expensive, and the
repository should never require a full re-embed just to stay in sync.

For each entry in `output`, it:

1. Pulls `order_number`, `subject`, `date_raw` via `_find_metadata_field()` —
   a helper that matches metadata keys against regex patterns
   (`_GO_NO_PATTERNS`, `_GO_SUBJECT_PATTERNS`, `_GO_DATE_PATTERNS`) rather than
   assuming an exact column name.
2. Parses the date string into a real `date` via `parse_go_date()` (tries a
   list of known formats, then falls back to regex-extracting a date-like
   substring from noisier text).
3. Infers a **category** via `infer_category()` — keyword matching against
   the Subject text using `CATEGORY_KEYWORDS`. First match wins — order in
   `CATEGORY_KEYWORDS` matters.
4. Upserts a `GovernmentOrder` row via `update_or_create()`, keyed on
   `(source_pdf, order_number, pdf_page_start)` — this triple disambiguates
   rows even when `order_number` is blank or repeated, and means re-uploading
   the same PDF **updates** existing rows rather than duplicating them.

Returns `{new_id: pk}`, mapping each extraction record's `new_id` to its saved
database row — reserved for future use tying chunks directly to their GO row.

**The `GovernmentOrder` model** (`models.py`):

```python
class GovernmentOrder(models.Model):
    source_pdf = models.CharField(max_length=500, db_index=True)
    order_number = models.CharField(max_length=200, blank=True, db_index=True)
    date = models.DateField(null=True, blank=True, db_index=True)
    year = models.IntegerField(null=True, blank=True, db_index=True)
    subject = models.TextField()
    category = models.CharField(max_length=100, db_index=True, default="Uncategorized")
    is_amendment = models.BooleanField(default=False, db_index=True)
    book_page_start = models.IntegerField(null=True)
    book_page_end = models.IntegerField(null=True)
    pdf_page_start = models.IntegerField()   # 1-indexed (PDF.js convention)
    pdf_page_end = models.IntegerField()
    full_text = models.TextField()
```

Registered in Django admin (`admin.py`) with list/filter/search on
`order_number`, `subject`, `date`, `category`, and full-text `full_text`
search.

**Backfilling PDFs uploaded before this feature existed:** the management
command `python manage.py backfill_gos` (in
`ragapp/management/commands/backfill_gos.py`) re-runs `extract_pdf_content()`
+ `save_government_orders()` for a hardcoded list of `(pdf_path,
table_start_page, table_end_page, starting_page)` tuples, **without**
touching vectorstores — safe to re-run any time the category rules change
and you want existing rows re-tagged.

### 1.6 Chunking — `chunk_documents_new()` (`pdf_processing.py`)

Only runs if this PDF's vectorstore doesn't already exist (`get_vs_dir()`
returns a path that isn't a directory yet, or the folder still has an
`.incomplete` marker) — this is the expensive step the upload flow tries to
avoid repeating.

Each entry's `Content` is split into overlapping windows (`chunk_size = 6000`,
`overlap = 500`). For each chunk, the function walks `Page_contents` and
determines which underlying PDF pages actually contributed text to that
chunk's character range, storing:

- `chunk_metadata["chunk_pages"]` — comma-joined string of PDF.js page numbers
- `chunk_metadata["chunk_book_pages"]` — comma-joined string of the
  *corresponding* book page for each entry in `chunk_pages` (same index order,
  `""` where unknown) — this positional alignment is what lets citation
  highlighting later report the correct book-page number for whichever
  specific PDF page actually contained the highlighted text.

The rest of the row's metadata (Subject, Order No., Date, etc.) is copied onto
every chunk derived from it, so each chunk is self-describing for the prompt
context step later. **`_get_page()` in `rag_utils.py` and
`get_retrieved_pages()` in `evaluate_rag.py` both read `pdf_pages`/`pdf_page`
from chunk metadata** — the first for debug prints, the second to show the
pages of each cited source in the evaluation output.

**⚠️ Known gap, not yet fixed:** `Meta_data` can contain list-valued fields
(`book_pages`, `pdf_pages`), and `chunk_metadata = metadata.copy()` carries
those lists straight through. Chroma only accepts scalar metadata values — if
you see an error from `build_vectorstore_new()` about metadata types, add a
sanitizer (flatten lists to comma-joined strings, drop `None`s) before
`chunks.append(...)` in this function. **This is also why `pdf_pages`
sometimes shows up as a full list** (e.g. `[627, 628, ..., 652]`) rather than
a single page in both the debug prints and the evaluation output — a chunk
spanning many pages reports all of them, not just the one most relevant to a
given answer.

### 1.7 Embedding — `build_vectorstore_new()` (`pdf_processing.py`)

Each chunk becomes a `langchain_core.documents.Document` (`page_content` =
chunk text, `metadata` = the full chunk metadata above), embedded with
`gemini-embedding-001` (via `GoogleGenerativeAIEmbeddings`), and persisted to
a Chroma vectorstore. Requests are paced to stay under
`EMBED_TOKENS_PER_MIN` (default `25000`, override via env var), batched
(`EMBED_BATCH_SIZE = 10`), with retry logic and resumability: the vectorstore
folder holds a `.incomplete` marker until every chunk is embedded, so
re-running the build resumes from where it left off.

### 1.8 Where things live on disk — `get_vs_dir()`

Two separate roots:

- **`others/documents/`** (`MEDIA_ROOT`) — actual PDF files, original filenames.
- **`vectorstores/vs_others/documents/<name>.pdf/`** — each PDF's persisted
  Chroma vectorstore. `get_vs_dir()` mirrors the PDF's relative path,
  prefixing only the top-level folder with `vs_`:
  ```python
  # others/documents/report.pdf  ->  vectorstores/vs_others/documents/report.pdf/
  ```
  Note the folder name keeps the literal `.pdf` extension. `evaluate_rag.py`
  finds the three compendium vectorstores through this same function
  (`get_vs_dir(pdf_path1/2/3)`), so there is no `--vs-dir` argument.

### 1.9 Session state

```python
request.session["pdf_names"]        # list of PDFs selected for chat
request.session["active_pdf_name"]  # which PDF the viewer previews
request.session["jump_page"]        # (transient) set by select_pdf(), consumed once by index()
```

### 1.10 Selecting PDFs — first visit, `select_pdf()`, and `select_pdfs()`

`_ensure_default_selection()` runs on every `index()` GET. On a user's **first
visit** (i.e. when `"pdf_names"` isn't yet in their session), it fills
`pdf_names` with **every PDF that has a vectorstore** and sets
`active_pdf_name` to the first one. After that, whatever the user chose is
respected — including an empty list. This makes the chat usable immediately
on first load without requiring the user to open the sidebar and tick boxes.

`select_pdf(pdf_name)` — used by the repository's View links — **adds** the
PDF to the selection (if not already there), makes it active, and optionally
accepts a `?page=N` query param (1-indexed) stored transiently in the session
as `jump_page`, consumed exactly once by `index()`'s next GET.

`select_pdfs(request)` — the sidebar checkbox form's POST handler —
**replaces** the whole selection from the submitted `pdfs` list. Any checked
PDF without a built vectorstore is skipped with a warning rather than failing
the request.

`select_pdf()` does **not** auto-rebuild a missing vectorstore — if `vs_dir`
doesn't exist for the requested PDF, the view errors and asks for re-upload
with the page numbers (since those aren't persisted anywhere outside the
original request).

### 1.11 Quick add — `upload_pdf_simple` + `extract_pdf_content_simple()`

The unified upload modal offers a second mode, "Quick add", for PDFs that
don't follow the compendium layout. `upload_pdf_simple()`:

1. Saves the file to `MEDIA_ROOT` (same as the strict flow).
2. Calls `extract_pdf_content_simple(pdf_path)` — page-by-page text
   extraction, no table parsing, **no page-number resolution**. Returns a
   single entry of the same `output` shape `extract_pdf_content` produces,
   with `book_page` set to `None` on every page:
   ```python
   [{
       "Content": "<all pages joined>",
       "Meta_data": {
           "Doc Name": pdf_path,
           "new_id": 1,
           "pdf_pages": [1, 2, 3, ...],
       },
       "Page_contents": [
           {"pdf_page_index": i, "pdf_page": i + 1, "book_page": None, "text": ...},
           ...
       ],
   }]
   ```
3. Chunks with `chunk_documents_new()` (same 6000/500 windows as the strict
   flow).
4. Builds the vectorstore.

**It does NOT call `save_government_orders()`.** Quick-added PDFs are
searchable through the chat but do not appear in `/repository/`. If a user
needs both, they must use Compendium mode.

The chunker's `chunk_pages` / `chunk_book_pages` metadata is still populated
correctly (`book_page` is `None` throughout), so citation highlighting works —
`build_citation_data()` falls back to the PDF page number when a book page
isn't available.

---

## Part 2 — Answering a question

### 2.1 Query submission

`views.py`'s `query()`:

1. Reads `query_text` from POST.
2. Creates one `TokenUsageTracker` for the whole request.
3. If a file was attached (`request.FILES["attachment"]`), calls
   `extract_attachment()` (Part 2.0) to build extra Documents.
4. Loads the vectorstores for every PDF currently in `pdf_names` (via
   `_get_vectorstore(vs_dir)`, memoized with `lru_cache`).
5. Calls **`adaptive_query_with_citations()`** (Part 2.2) with
   `skip_translation=True`, `store_names=pdf_names`, `extra_docs` and the
   tracker. **The view does not pass `k`**, so the function's own defaults
   (`k=10`, `fetch_k=25`) apply.
6. If the call raises (rate limit, outage), the error is printed and the user
   sees "The service is busy right now. Please try again in a minute."
7. Builds `citation_data` (Part 2.8), formats the English answer (Part 2.9)
   and caches `en_full` / `citation_data` for the lazy Bengali and Compact
   variants (Part 2.10).

### 2.0 Attachments — `extract_attachment()` (`attachments.py`)

If a PDF or image is attached:

- Uploaded size is capped (`MAX_UPLOAD_MB = 10`).
- PDFs: text is extracted page-by-page via PyMuPDF. Pages with under 30 chars
  of extractable text are treated as **scanned** and OCR'd by Gemini (up to
  `MAX_OCR_PAGES = 8` such pages per attachment). Images are OCR'd directly.
- Extracted text is split into ~1500-char chunks.
- If more than `MAX_ATTACH_CHUNKS = 5` chunks result, the top-5 most relevant
  to the query are picked via cosine similarity on the embedding model.
- Each Document gets metadata `is_attachment=True`, `file_name`, `page`,
  `title="User-attached file: <name>"`, and `source_pdf="Attached: <name>"`.

Attachment Documents are placed **first** in the retrieved list, so the LLM
sees them as the top-priority sources alongside retrieved chunks from the
selected PDFs. **They share the `k` budget:** `query_with_citations()` builds
the final list as `extra_docs + retrieved[: max(0, k - len(extra_docs))]`, so
with `k=10` and 5 attachment chunks only the 5 best retrieved chunks are kept.
The total sent to the LLM never exceeds `k` (unless the attachment alone
exceeds it).

### 2.2 The adaptive entry point — `adaptive_query_with_citations()`

This is the function the Django view and `evaluate_rag.py` call.

```python
adaptive_query_with_citations(
    query, vectorstores, k=10, fetch_k=25, skip_translation=False,
    store_names=None, extra_docs=None, return_timings=False, tracker=None,
)
```

It **always retrieves and answers from the documents first**, so a normal
policy question costs a single LLM call:

1. **Retrieve + answer.** Calls `query_with_citations()` (Part 2.3) with
   `print_summary=False` and `return_timings=True`. This is one LLM call
   (`CITATION_PROMPT`).
2. **Fallback only if the documents had no answer.** If `en_full` contains
   `"does not contain sufficient information"`, `route_query()` (Part 2.4)
   decides whether the message was really a greeting or a general-knowledge
   question:
   - `direct` → `answer_direct()` replies with `GENERAL_PROMPT`. Unless
     `skip_translation=True` it is also translated to Bengali. `variants` is
     replaced, `retrieved` becomes `[]`, and the direct call's time is added to
     `generation_s` and `total_s`.
   - `retrieval` → the "not enough information" answer is returned unchanged.
3. Prints the token summary and returns `(variants, retrieved)` or, with
   `return_timings=True`, `(variants, retrieved, timings)` where `timings`
   holds `retrieval_s`, `generation_s` and `total_s`.

What it does **not** do: there is no regex small-talk shortcut before
retrieval, no relevance grader, and no query-rewrite retry loop. The code for
all of these (`grade_relevance`, `rewrite_query`, `GRADE_PROMPT`,
`REWRITE_PROMPT`, `is_small_talk`, `_SMALL_TALK_RE`, `DIRECT_PROMPT`) has been
**removed from `rag_utils.py`**, not just disabled.

Consequences:

- A greeting such as "hi" still pays for an embedding + vector search and a
  full answer attempt before the router sends it to the direct reply
  (3 LLM calls total).
- A badly worded policy question gets one attempt only. It is not rewritten
  and retried.
- The accumulated `tracker` (the view's tracker already counted attachment
  OCR tokens) gives one consolidated summary per request.

To restore the old behaviour you would need to re-add the small-talk regex
and/or the grader and rewrite prompts and functions (they are in version
control history, not in the current file).

### 2.3 Retrieval — `query_with_citations()` (`rag_utils.py`)

Signature defaults: `k=12`, `fetch_k=30` — **these apply only when it is called
directly.** When called from `adaptive_query_with_citations` it receives `k=10`,
`fetch_k=25`. (`use_mmr` and `score_threshold` are still in the signature but
are ignored; retrieval uses plain similarity search with a relative cutoff.)
It calls `retrieve_across_stores()` which:

1. Runs `similarity_search_with_score(query, k=per_store_k)` against **every**
   selected PDF's vectorstore, where `per_store_k = max(fetch_k, k)` (25 via
   the adaptive wrapper), collecting `(doc, distance)` hits.
2. Annotates each doc with `source_pdf = <name>` (used later for citation
   resolution, and by the evaluation script to report which volume a citation
   came from).
3. Sorts all hits **across all PDFs together**, keeping only hits whose score
   is within `rel_margin = 0.25` (i.e. within `best * 1.25`) of the best hit,
   with a `min_keep = 4` safety net so context is never empty.
4. Trims to the final `k`.

`query_with_citations()` then:

- Prints `[retrieval] chunks per PDF` and the top-k list (`_print_docs`)
  *before* attachments are merged.
- Inserts `extra_docs` (attachment chunks) **first** if present, trimming
  retrieved chunks so the total stays at `k` (Part 2.0).
- Calls `format_docs_with_citations()` (Part 2.5). The `retrieval_s` timer
  stops here, so it includes retrieval, attachment merge and context
  formatting.
- Counts tokens of the question and context (`count_tokens()`, tokenizer
  calls). **These two calls happen after `retrieval_s` stops and before the
  LLM call, so they are counted inside `generation_s`.**
- Calls the LLM with `CITATION_PROMPT` (Part 2.6).
- Cleans up the answer via `clean_citations()`.
- Counts tokens of the answer (this third `count_tokens` call happens after
  `generation_s` stops, so it only shows up in `total_s`).
- Unless `skip_translation=True`, also calls `translate_to_bengali()` on the
  cleaned English answer, producing `variants["bn_full"]` (skipped when the
  answer is a "no information" refusal). The Django view and
  `evaluate_rag.py` both pass `skip_translation=True`, because Bengali is
  generated lazily on demand by `get_bengali()`. With `skip_translation=True`
  `bn_full` is simply a copy of `en_full`.
- With `return_timings=True`, returns `(variants, retrieved, timings)` with
  `retrieval_s`, `generation_s` and `total_s`.

`query_with_citations()` accepts a `tracker=` (a fresh one is created if none
is passed) and prints a consolidated `[tokens]` summary when
`print_summary=True` (default) — debug only.

**Debug printing:** `_print_docs()` prints the retrieved top-k with each
chunk's page info (via `_get_page()`), document name (`_doc_name()`: basename
of `Doc Name`, falling back to `source_pdf`), score, and a short content
preview. The Django view lets these print; nothing is gated behind a flag.

### 2.4 Router and direct replies — `route_query()`, `answer_direct()`

Used only after the documents failed to answer (Part 2.2).

- **`ROUTER_PROMPT`** — tells the model to answer `direct` **only** for
  greetings, thanks, farewells, small talk, or general-knowledge questions with
  nothing to do with education, government service, pay, leave, recruitment,
  admission, grants, universities, colleges or government orders (example:
  "what is the capital of India"). Anything that could relate to the
  department, or any doubt, → `retrieval`. The reply must be one word.
- **`route_query()`** — parses the reply: contains `retrieval` → `retrieval`;
  contains `direct` → `direct`; **any error or unparseable reply defaults to
  `retrieval`**, the safe choice for a policy advisor.
- **`GENERAL_PROMPT`** — keeps the "Education Policy Advisor" persona. For a
  greeting or thanks it replies warmly in 1–3 sentences and invites a question
  about the government orders; for a general-knowledge question it just
  answers. No citations, no markdown headings, no mention of instructions.
- **`answer_direct()`** — `GENERAL_PROMPT | get_llm() | StrOutputParser()`.

Risk to be aware of: the router only runs when the documents had no answer, so
a mislabelled policy question would receive a general, uncited reply instead of
the "not enough information" message. The prompt is biased toward `retrieval`
to keep this rare.

### 2.5 Formatting retrieved chunks — `format_docs_with_citations()`

Each retrieved chunk gets a `[n]` source ID plus a header built from metadata:

```
Source [1] (Title: 'Uploaded PDF', Page: 217, G.O. No.: 502-Edn(U), Date: 28-08-2009)
<chunk text>
```

`go_no` / `go_date` are pulled via the same `_find_metadata_field()` pattern
matching used in the repository step. The `Page:` value still reads
`d.metadata.get("page", "Unknown")` — a legacy key that returns `"Unknown"`
for chunks whose page info actually lives under `pdf_pages`. Since the
citation prompt forbids citing page numbers directly, this is cosmetic; if
you ever start relying on it, switch it to `pdf_pages`.

**⚠️ Known gap:** the header has no document/volume name. `CITATION_PROMPT`
rule 5b tells the model that the source header shows a "Document", but the
header only carries `Title` (default `'Uploaded PDF'`), so when several
volumes are searched the model cannot tell which volume a source came from.
Fix: add `Document: <basename of source_pdf>` to the header in this function.

### 2.6 Generating the English answer — `CITATION_PROMPT`

Sent to the LLM along with the query and formatted context. Enforces:

- Use only the Extracted Text — no outside knowledge or assumptions.
- Cite only as `[n]`, exactly as given; never invent a source ID.
- If the text contains a rule, formula, procedure, table or worked example
  relevant to the query, apply it to the query's values even if the exact
  number or wording doesn't appear in the text; show arithmetic step by step
  without introducing new numeric facts.
- **Supersession handling**: when a later G.O. revises/amends/supersedes an
  earlier one, apply and cite the later one as governing; if the text doesn't
  establish which governs, say so.
- **Multiple documents (5b)**: consider all documents; if more than one is
  relevant, include and cite each; if they differ, state what each says
  instead of silently picking one.
- **Attachments (5c)**: a source whose title starts with `User-attached file`
  was supplied by the user; use it together with the other sources and cite
  it like any other.
- Don't claim something is "not allowed" or "absent" just because it isn't
  found — only if the text explicitly says so.
- State explicitly when there isn't enough information, using the exact
  phrase `"The provided text does not contain sufficient information to
  answer this query."` — this is what `clean_citations()` keys off of, what
  `adaptive_query_with_citations()` uses to decide whether to call the router,
  and what `evaluate_rag.py` checks against `REFUSAL_PHRASE`. If only part is
  answerable, answer that part and use the same line for the rest.
- **Style**: start directly with the answer (no "According to the text"),
  citations right after the claim, bullets only for 3+ parallel points, no
  mention of the instructions or retrieval process.

Output passes through `clean_citations()`, which, if the model refused, strips
stray `[n]` markers and `**Sources**` lines and appends "(No sources cited -
information not found in text.)". This becomes `variants["en_full"]`.

### 2.7 Citation verification — `extract_citations()`

Regexes every `[n]` out of `en_full`. Downstream, `build_citation_data()`
verifies each against its source chunk (Part 2.8) — if the chunk and answer
share no 3+ word / 10+ char phrase, the citation is flagged unverified. Only
runs against `en_full`.

### 2.8 Highlight-coordinate building — `build_citation_data()` (`citation.py`)

For each cited source:

1. **Attachment chunks** are handled specially: no coordinates (they live in
   the upload, not on disk), `page` from metadata, `approx=True`,
   `pdf_url=None`. They show the snippet but don't jump the viewer.
2. **Regular chunks:** `chunk_pages` (comma string) → list of PDF page
   numbers. If missing, falls back to a legacy `"page"` field.
3. `get_cited_span(chunk_text, answer_text, cited_id)` finds the contiguous
   region of the chunk the answer drew from — a phrase-overlap search against
   the sentences in the answer that carry `[cited_id]`, first at 3-grams then
   2-grams, widened outward to whole sentences. If no span is found, returns
   `[]`.
4. `get_highlights(pdf_path, chunk_pages, span_words)` opens the PDF once,
   collects every word on every page in `chunk_pages` (with page number),
   then `_find_span_in_keys()` searches the concatenated word stream for the
   span:
   - **Exact attempt** — try first-4-words then first-3 then first-2, find
     the last-4-then-3-then-2, sanity-check the distance.
   - **Fuzzy fallback** — n-gram (3 then 2) hits merged into the strongest
     cluster with a `max_gap` tolerance. This handles hyphenation, ligatures,
     and the slight tokenization difference between `get_text()` and
     `get_text("words")`.

   Output is `[{"page": p, "rects": [{x0,y0,x1,y1}, ...]}, ...]` — **one
   entry per page the span touches** — with rects normalized to `[0,1]` for
   the frontend.
5. If no highlights, `approx=True` and a fallback is attempted: highlight the
   **whole chunk's** words, or failing that, the first `FALLBACK_WORDS = 45`
   words of the chunk. The UI shows the "Exact passage not located" note in
   this case.
6. `book_page` is resolved from `chunk_book_pages`' positional map for
   whichever `selected_page` was actually highlighted.

Result per citation:

```python
{
  "id": "1",
  "page": 217,
  "page_label": "217" or "217–218",
  "book_page": 217,
  "go_no": "...", "go_date": "...",
  "rects": [...],                 # first-page rects, kept for compatibility
  "highlights": [                 # one entry per page
    {"page": 217, "rects": [...]},
    {"page": 218, "rects": [...]},
  ],
  "snippet": "...",
  "approx": False,
  "pdf_name": "...", "pdf_url": "...",
}
```

### 2.9 Formatting for display — `format_answer_html()` (`formatting.py`)

Escapes the raw text, then either:

- Splits markdown-style `* claim` bullets into
  `<ul class="answer-list"><li>…</li></ul>` (detecting an intro line ending
  in `:` as a separate paragraph), or
- Emits a single `<p>`.

In both cases, `[n]` markers are linkified into
`<a class="citation-link" data-citation="n">` **only for IDs present in
`citation_data`** — unverified numbers stay plain, non-clickable text.

### 2.10 Lazy Bengali and Compact variants

Only `en_full` is generated during `query()`. `bn_full`, `en_compact`, and
`bn_compact` are generated on demand:

- `get_bengali()` POST handler — first call translates `en_full` via
  `translate_to_bengali()` and caches `bn_full` in the session-scoped cache
  (`_last_query_cache_key`). Subsequent toggles reuse it.
- `get_compact()` POST handler — calls
  `get_compact_variant(lang, en, bn)` → `COMPACT_PROMPT` (~half length,
  citations preserved, same language as the input). For `lang="bn"`, the
  Bengali full text is ensured first.

"No information" answers don't need translating, so `query()` reuses the
English text as `bn_full` for them.

This keeps the initial query fast and defers expensive optional variants
until the user actually clicks a toggle. The tradeoff: the first click of the
Bengali button, or of the Compact button, is slower than subsequent clicks
(one extra LLM call each).

### 2.11 Rendering

`en_full` renders into
`<div class="answer-content" data-lang="en" data-detail="full">`;
the three other variants live in separate hidden divs. `citation_data` is
serialized via Django's `json_script` filter for the frontend JS to consume
without an extra request.

> **Template gotcha:** every `{{ variable }}` must stay on a single line.
> Django's template tokenizer does not match `{{ }}` across a newline by
> default — a split tag silently prints as literal text with no server error.

> **Inline-script gotcha:** passing a possibly-`None` Django value into inline
> JS as `const X = {{ value|default:"null" }};` is fragile. The safer pattern
> used for `jump_page`:
> ```javascript
> const JUMP_PAGE = Number("{{ jump_page|default:'' }}") || null;
> ```
> Always produces valid JS regardless of what Django renders inside the
> quotes.

---

## Part 3 — Interacting with the results

### 3.1 Toggling language / detail

Pure client-side — `setLanguage()` / `setDetail()` flip `d-none` on the
pre-rendered divs, and lazily call `get_bengali()` / `get_compact()` on first
use of a variant that isn't cached yet (Part 2.10).

### 3.2 Clicking a citation

`.citation-link` and `.citation-card` click handlers look up the full citation
in the `citationData` JS object (built from the embedded JSON). They open the
sidebar (if closed), and:

- If the target PDF differs from the currently loaded one,
  `loadPdf(url, first_page, items)` swaps the whole PDF and jumps.
- If it's the same PDF, they set `highlight = { items }` and call
  `startJump(first_page, '.hl-box')`.

`items` is the citation's `highlights` array — the `.hl-layer` overlay draws
one `.hl-box` per rect per page, so multi-page citations highlight every page
the passage spans.

### 3.3 PDF.js rendering + highlighting

`renderPage()` renders each page's `<canvas>` at the current zoom. The
`.hl-layer` overlay sits above the canvas, absolutely positioned with each box
sized as a **percentage** of the page element's width/height — the boxes scale
with the page automatically, no re-conversion on zoom. `startJump()` scrolls
so that the first `.hl-box` on the target page is visible about one-third of
the way down the viewport.

### 3.4 Manual navigation

Prev/next/jump/zoom all rebuild pages at the new zoom level and clear any
active highlight (via the `jump = null` reset at the start of `startJump()`).

### 3.5 Jump-to-page from the Repository

`repository.html`'s "View" link points to
`{% url 'select_pdf' pdf_name=go.source_pdf %}?page={{ go.pdf_page_start }}`.
`select_pdf()` stores `page` as `session["jump_page"]`; `index()`'s next GET
pops it into the template context as `jump_page`; `index.html`'s inline
script reads it into `JUMP_PAGE` and, once PDF.js finishes loading, opens
directly on that page instead of page 1.

### 3.6 Mobile behavior

On screens ≤992px the PDF sidebar becomes a **full-screen overlay** with
`z-index: 200` over the main area. Since the app header (containing the
hamburger that opens the sidebar) sits under that overlay, a dedicated
**✕ close button** appears in the sidebar's own header (`.sidebar-close-btn`,
`d-lg-none` — so it's hidden on desktop). `onclick="toggleSidebar(false)"`
closes the overlay. `fitToWidth()` on mobile uses `window.innerWidth - 32`
directly rather than `wrap.clientWidth`, so the PDF fits on first load
without needing manual zoom-out.

### 3.7 Delete a PDF — `delete_pdf`

The bin in the "Select documents for chat" dropdown (one per non-protected
PDF) posts to `/delete/<pdf_name>/`. The view:

1. **Refuses** if `pdf_name in PROTECTED_PDFS` (the three compendiums) —
   the frontend hides the bin for these, but the backend guard is the real
   protection. Deletion is also refused when `ALLOW_UPLOADS` isn't `True`.
2. Best-effort release of Chroma's file handles: `system.stop()` (if the
   version exposes it), `delete_collection()`, `cache_clear()`,
   `gc.collect()`.
3. Try `rmtree(vs_dir)` — removing the whole folder.
4. If the folder survives (Chroma's HNSW index is mmapped and Windows
   won't release it while `runserver` is alive): append `vs_dir` to
   `vectorstores/.pending_deletions.json`. **The request does not fail.**
5. Sweep `.pending_deletions.json` — retries any folders queued from this
   or earlier deletes. Successful removals are dropped from the file; the
   file itself is deleted when empty.
6. Delete `GovernmentOrder.objects.filter(source_pdf=pdf_name)` rows.
7. Delete the PDF file, with up to 6 retries (a browser tab may still be
   fetching `/media/<name>.pdf`).
8. Remove `pdf_name` from `pdf_names` in the session and, if it was the
   active PDF, fall back to the first remaining selection (or `None`).
9. Redirect to `index()` with an accurate flash message: "deleted", or
   "deleted — folder will be cleaned up on next restart", or "removed from
   index, but the PDF file is still open elsewhere".

**The user-facing delete always succeeds** — the PDF vanishes from the
sidebar and session, and the DB rows are gone. Disk-level cleanup of the
vectorstore may be deferred by up to one `runserver` restart, and is
guaranteed to succeed once the mmap is released (which happens when the
process exits).

### 3.8 The pending-deletions queue

`vectorstores/.pending_deletions.json` is a JSON array of absolute folder
paths that couldn't be removed during a request. Two functions manage it:

- `_load_pending()` / `_save_pending()` — read/write the JSON file.
- `_sweep_pending()` — called at the top of `index()`. For each queued
  path: if it no longer exists, drop it; if `rmtree` succeeds, drop it;
  otherwise leave it queued. When the list becomes empty, the JSON file is
  removed.

Because `_sweep_pending()` runs on **every** `index()` load, and the mmap
is released whenever the Python process ends, restarting `runserver` and
opening the page is guaranteed to finish cleanup.

---

## Part 4 — The Government Order Repository (browsing, independent of Q&A)

`views.py`'s `repository()` view serves `/repository/`, querying
`GovernmentOrder` directly (no LLM, no vectorstore involved at all):

- **Filters**: `category`, `year`, `source_pdf` — all via simple `.filter()`.
- **Search** (`q`): `icontains` across `subject`, `order_number`, `full_text`,
  combined with `Q()` OR.
- **Pagination**: 25 rows/page, filters carried through pagination links.
- **Per-row "View"**: see Part 3.5.

Fully decoupled from the RAG answer flow. You can browse/search/filter every
GO extracted from every uploaded PDF without ever hitting the LLM. Note that
**Quick-add PDFs never appear here** (they don't call
`save_government_orders()`); only Compendium uploads create repository rows.

---

## Part 5 — LLM backend (`get_llm()`) and known operational issues

**Only one backend exists in `rag_utils.py`: Gemini** via
`ChatGoogleGenerativeAI`:

```python
LLM_MODEL = "gemini-3.6-flash"
MAX_TOKENS = 5000
TEMPERATURE = 0
```

Uses `GOOGLE_API_KEY` from environment (raises `RuntimeError` if missing).
The constants `GROQ_MODEL` and `LLM_REPO` are still defined at the top of the
file but are **unused**: the Groq (`ChatGroq`) and Hugging Face
(`HuggingFaceEndpoint` + `ChatHuggingFace`) implementations are no longer in
the file at all (they were previously kept commented out). Every module that
needs the LLM goes through `get_llm()`, so switching backends later only means
re-adding an implementation there; no other code changes are required.

**Token accounting.** Every LLM call made through a chain that's been given
`config=_cfg(tracker)` gets recorded in a `TokenUsageTracker` callback
(`on_llm_end`). The tracker accumulates `(label, input, output, total)` per
call, reading `usage_metadata` from the response message. `_print_token_summary(tracker)`
prints them; the Django view creates one tracker per request and threads it
through `extract_attachment()` and `adaptive_query_with_citations()` so the
consolidated `[tokens]` line reflects the whole request. In production this is
a debugging aid only. `evaluate_rag.py` reads the same tracker (via a timing
subclass) to report real token usage per question (Part 6). `count_tokens()`
calls the model's tokenizer (`get_num_tokens`), which may be an extra API
request that the tracker does not record; it runs three times per answer
attempt (question, context, answer) and falls back to `len/4` on error.

**Number of LLM calls per query in production:**

- Policy question answered from the documents → **1 call** (`CITATION_PROMPT`).
- Policy question the documents don't cover → **2 calls** (citation + router);
  the router says `retrieval` and the "not enough information" answer is
  returned.
- Greeting or general-knowledge question → **3 calls** (citation attempt +
  router + `answer_direct`). `+1` translation only if `skip_translation=False`,
  which the Django view and the evaluation script never use.
- Plus up to 2 extra on-demand calls if the user clicks Bengali and Compact:
  `translate_to_bengali` (once per session) and `get_compact_variant` (once
  per language).
- Plus OCR calls inside `extract_attachment()` for scanned pages or images.

The previous design (relevance grader + rewrite loop) used 2 calls for a
normal question and up to 5 when the query was rewritten; that code path has
been removed.

---

## Part 6 — Automated evaluation pipeline

A standalone script, `evaluate_rag.py`, that runs a question set through the
**real** `adaptive_query_with_citations()` function — called exactly as
`views.py` calls it — and records latency, token usage, routing, citations and
(optionally) LLM-judged answer quality. It is not part of the Django request
path — it's run manually from the command line.

### 6.1 Question set — `eval_questions.json`

```json
{
  "title": "RAG Evaluation Test Set",
  "total_questions": 2,
  "questions": [
    { "id": 1, "question": "..." },
    { "id": 2, "question": "...", "source_compendium": "Compendium Volume II" }
  ]
}
```

- `id` — **integer**, unique. Used for resume and as the CSV key.
- `question` — the natural-language query.
- `source_compendium` — **optional**:
  - missing / `""` / `"all"` / `"any"` / `"*"` → search all three volumes together
    (a volume with no vectorstore is skipped with a warning),
  - `"Compendium Volume I"` / `"II"` / `"III"` (case-insensitive) → that volume only,
  - a list of those names → only those volumes.
  An explicitly named volume without a vectorstore is an error for that
  question. An unknown name fails that question with a clear message.

Names map to the pre-loaded PDFs through `COMPENDIUM_PDF_PATHS`
(`pdf_path1/2/3` from `views.py`) and `get_vs_dir()`. When several volumes are
searched, `retrieve_across_stores()` ranks all their chunks together, as in the
web app.

Fields from the old format (`_category`, `expected_pdf_pages`,
`expected_go_keywords`, `should_answer`) are not read any more.

### 6.2 How a question is run

`query_with_retry()` calls

```python
adaptive_query_with_citations(question, vectorstores, skip_translation=True,
                              store_names=names, tracker=tracker)   # + k=... only if --k is given
```

`return_timings` is **not** used, so timings are measured from outside:

- **`TimedTracker`** — subclass of `TokenUsageTracker` that also records the
  start/end of every LLM call. Summed → `LLM(s)`.
- **Retrieval timer** — `rag_utils.retrieve_across_stores` is wrapped at start-up
  so its time is summed per question → `Retrieval(s)`. Neither timer changes the
  adaptive function itself. (This is narrower than the internal `retrieval_s`
  in `timings`, which also includes attachment merging and context formatting.)
- `Total(s)` = wall-clock time of the whole call; `Other(s)` = `Total − Retrieval − LLM`
  (token counting — all three `count_tokens` calls — context formatting, merging, etc.).
- A **fresh tracker is created for every attempt**, so failed attempts never
  count toward tokens or time. Retry waits are excluded.
- Embeddings come from `get_embeddings()` (the same Gemini embeddings as the
  web app).

### 6.3 Token metrics

- `input_tokens` / `output_tokens` / `total_tokens` / `llm_calls` — real API
  usage summed over every LLM call the adaptive function made (answer, router,
  direct reply, …).
- `judge_tokens` — tokens used by the judge, reported **separately** and not
  included in the numbers above.
- `tokens_estimate` — rough `len/4` estimate of context + answer + question,
  kept for comparison with older runs.

### 6.4 Routing and citations

- `route` — `retrieval` if retrieved documents were returned, `direct` if the
  router sent the question to the direct reply (no documents returned). A
  refused policy question therefore shows `route = retrieval` with
  `refused = True`.
- `refused` — the answer contains the refusal phrase.
- `cited_from` — which volume(s) the cited chunks actually came from (from the
  `source_pdf` annotation). Most useful when `source_compendium` is not set.
- JSON only: `volumes_searched`, `k_requested`, `k_used`, `answer_full`, and
  `cited_sources` (per `[n]`: `source_pdf`, `pdf_pages`, `go_no`, `go_date`,
  `preview`; or an `error` if the model cited a source that was never sent).

### 6.5 Faithfulness and relevance (LLM-as-judge)

Unless `--no-judge` is given, `judge_answer()` asks the same `get_llm()` model
to score the answer 1–5:

- **Faithfulness** — is every claim grounded in the retrieved context?
- **Relevance** — does the answer address the question?

The judge sees the same numbered context the answer LLM saw
(`format_docs_with_citations()`), so `[1]`, `[2]` line up. It must return a
JSON object; the parser strips code fences and extracts the first `{...}`, and
falls back to `None` scores with the raw output in `judge_reason` if parsing
fails. The judge is **skipped** for refusals, for the `direct` route (no
context), and with `--no-judge`; `judge_reason` says which. Because the judge
is the same model that wrote the answers, scores tend to be lenient — treat
them as relative, and use the same judge for any system you compare.

### 6.6 Retry, quota and resume behaviour

- **Resume:** on start-up, rows with an empty `Retrieval(s)` (failed
  questions) are removed from the CSV and JSON so they are retried; questions
  already answered are skipped.
- **429 / rate limit / `RESOURCE_EXHAUSTED`:** waits as long as the API asks
  (parses `try again in`, `retry in` and `retryDelay`), otherwise exponential
  backoff capped at 120 s.
- **413 / request too large:** retries with `k` reduced by 2 (minimum 2, from
  the default 10 if `--k` wasn't given).
- **Payment/billing (402, "payment required", "billing", "insufficient
  credit"), daily quota (`PerDay`), or a wait longer than `--max-wait`:** the
  run **stops cleanly** (`RunLimitReached`) and does **not** record that
  question as failed — re-run later to continue from it. This avoids filling
  the CSV with error rows for every remaining question.
- Any other error is recorded as a failed row (`answer_preview = "ERROR: ..."`)
  and retried on the next run.
- Files are written after every question, so a crash never loses completed work.

### 6.7 Output files

- **`eval_report.csv`** — one row per question with columns: `id`, `question`,
  `source_compendium`, `cited_from`, `route`, `Retrieval(s)`, `LLM(s)`,
  `Other(s)`, `Total(s)`, `input_tokens`, `output_tokens`, `total_tokens`,
  `llm_calls`, `tokens_estimate`, `judge_tokens`, `refused`, `faithfulness`,
  `relevance`, `judge_reason`, `answer_preview`.
- **`eval_report.json`** — the same data plus the full answer and cited sources.
- If an existing CSV has different columns (older versions of the script), the
  script stops with an explanation. Use new `--csv-out` / `--json-out` names or
  rename the old files.
- `print_summary()` prints averages: retrieval, LLM, other and total time;
  input, output and total tokens; LLM calls; faithfulness and relevance (over
  judged questions only); refusals, direct-route questions, questions searched
  across all volumes, and failed question IDs.

### 6.8 Running it

```bash
# from the project root, same folder as manage.py
python evaluate_rag.py --questions eval_questions.json
python evaluate_rag.py --questions eval_questions.json --k 8 --no-judge \
    --csv-out eval_report_v2.csv --json-out eval_report_v2.json
```

Options: `--questions` (default `eval_questions.json`), `--k` (default: not
passed, so the function's own default of 10 applies; `fetch_k` stays at 25),
`--json-out`, `--csv-out`, `--sleep` (2.0), `--max-retries` (5), `--max-wait`
(600), `--no-judge`. `DJANGO_SETTINGS_MODULE` at the top of the script must
match the actual settings module (`rag_ui.settings` for this project), since it
calls `django.setup()` before importing anything from `rag_utils.py`.

**Comparing with another RAG system** (for example a knowledge-graph variant):
use the same questions, the same `source_compendium` setting and the same
judge. Compare `total_tokens` (real API usage) and `Total(s)`; remember that
`LLM(s)` here includes the router call when it happens, and that answers that
were refused or came from the failed rows should be excluded from both sides.
Also keep `k` the same on both sides (this system's default is 10).

Retrieval-quality metrics from the earlier version (Hit@k, MRR, Precision@k
against `expected_pdf_pages`, and `refusal_correct` against `should_answer`) are
no longer computed. `cited_from` and the `cited_sources` list in the JSON are
the replacements for checking where answers came from.

---

## Design tradeoffs worth knowing

- **Repository population is decoupled from embedding.** Extraction always
  runs; embedding only runs if the vectorstore doesn't already exist. This
  means re-uploading a PDF is a cheap way to refresh/re-tag its repository
  entries (e.g. after changing `CATEGORY_KEYWORDS`) without re-embedding —
  but also means the repository can silently go stale relative to category
  logic changes unless you either re-upload or run `backfill_gos`.
- **Quick add vs. Compendium is not symmetric.** Quick add never populates
  the repository — the PDF is searchable through the chat but does not
  appear in `/repository/`. Compendium mode does both. If a user needs both,
  they must use Compendium mode; there is no "backfill a Quick-added PDF
  into the repository later" path. Adding one would require persisting the
  three page numbers (or detecting them heuristically), which is the same
  problem the strict flow already solved manually.
- **Category tagging is pure keyword matching**, not an LLM call — fast,
  deterministic, free, and fully auditable (`CATEGORY_KEYWORDS` in
  `government_orders.py` is the entire ruleset), but will miscategorize or
  leave `"Uncategorized"` any subject phrased in ways the keyword lists don't
  anticipate.
- **Supersession is currently prompt-driven** (recency-sorted context +
  explicit prompt instructions), **not repository-driven** — there's no
  `supersedes` foreign-key or `is_current` boolean in `GovernmentOrder` yet.
  The model infers "later GO governs" from date order in the prompt each
  query, rather than that relationship being pre-computed and stored.
- **`chunk_documents_new` chunks per GO-entry boundary**, not raw character
  windows across arbitrary page breaks — avoids splitting a table from its
  explanatory text, since chunking always respects each GO's own start/end
  first. For Quick add, there's exactly one entry for the whole PDF, so the
  chunking is a uniform 6000/500 sliding window.
- **Chroma metadata list-value gap** (Part 1.6) is a known unfixed issue —
  flagged here so it's not mistaken for a new bug if it resurfaces. It also
  makes the page list shown for a cited chunk look wider than the page that
  actually contains the passage.
- **Citation verification is phrase-overlap based, not semantic** — fast and
  dependency-free, but can produce false "unverified" flags on short or
  heavily paraphrased claims. `build_citation_data()` mitigates via a whole-
  chunk and first-N-words fallback.
- **No OCR fallback for stored PDFs** — pages with no extractable text
  (scanned images) are silently skipped during both upload flows.
  Attachments *do* have OCR fallback via `extract_attachment()` (Part 2.0);
  the stored-PDF path does not.
- **Windows + Chroma + delete** is the trickiest operational issue. Chroma's
  HNSW index (`data_level0.bin`) is mmapped for the lifetime of the process.
  Windows refuses to delete or rename an mmapped file. The design is:
  release the client best-effort, try `rmtree`, if it fails queue the folder
  in `.pending_deletions.json`, sweep on the next `index()`. Users always
  see "deleted"; disk cleanup is deferred by up to one process restart. On
  macOS/Linux the mmap is released on file unlink, so the folder is always
  removed in-request.
- **Protected compendiums.** `PROTECTED_PDFS` in `views.py` lists the three
  pre-loaded volumes. Both the frontend (via `deletable_pdf_names`, no bin
  shown) and the backend (`delete_pdf` refuses) enforce the guard. To add a
  fourth compendium, edit one tuple — the template's `deletable_pdf_names`
  context var updates automatically.
- **Answer first, route second.** The adaptive function always retrieves and
  answers from the documents, and only asks the router when the answer is a
  refusal. This makes the common case (a real policy question) cost a single
  LLM call, at the price of one wasted answer call and one wasted retrieval
  for greetings and general-knowledge questions.
- **No second chance for badly worded questions.** The relevance grader and
  query-rewrite retry were removed (the code is gone from `rag_utils.py`, not
  just unused), so a poorly phrased policy question that retrieves the wrong
  chunks returns "not enough information" instead of being rewritten and
  retried. If you want a retry back, re-add a rewrite step and trigger it only
  when the router answers `retrieval`.
- **Router default is `retrieval`.** Any router error or unclear reply is
  treated as a policy question, so the worst case is the standard refusal
  message, never an uncited general answer to a policy question.
- **Context budget is shared.** `k=10` chunks (each up to ~6000 chars) is the
  total the LLM sees, including any attachment chunks. A larger attachment
  therefore crowds out retrieved chunks rather than adding to the context.
- **Evaluation is separate from — and doesn't gate — production.** There's
  no CI hook or upload-time check that runs `evaluate_rag.py` automatically.
- **Judge scores are self-assessed.** The faithfulness/relevance judge is the
  same model that generates the answers, so absolute scores are optimistic; use
  them to compare runs, not as an absolute quality measure.