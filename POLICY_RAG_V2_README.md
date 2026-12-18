# EduPolicyAdvisorBatch6 — independently evaluated RAG v2

This is an **overlay** for the uploaded project, not a replacement project. Copy the files
in this ZIP into the root of your existing `EduPolicyAdvisorBatch6` folder (where
`manage.py` lives). Back up `ragapp/views.py` and `ragapp/services/citation.py` first;
those are the only pre-existing files changed. All other files are additions. Your originals,
PDFs, Chroma stores, SQLite database, Django models/migrations, and frontend remain untouched.

## Architecture

```
PDF compendia
  -> indexer.py      (TOC -> order metadata -> page-bounded chunks -> local JSONL)
  -> retriever.py   (branch routing -> BM25/title/phrase ranking -> page expansion)
  -> pipeline.py    (scope gate -> retrieval -> optional generation)
  -> generator.py   (model JSON -> verify quote/source ID -> metadata-derived citation)
  -> django_adapter.py -> existing PDF viewer and answer UI
```

The new retriever is intentionally sparse and CPU-only. It uses no costly remote embedding
calls. The included phrase experiment uses BM25 over two-word phrases, not a dense embedding
model. Dense/hybrid retrieval is the next experiment; it has not been claimed or evaluated.

| File | Role |
| --- | --- |
| `ragapp/services/policy_rag/indexer.py` | Parse original TOC tables and page text; build and audit a new independent index |
| `ragapp/services/policy_rag/retriever.py` | Deterministic institution router; multiple independently testable ranking modes |
| `ragapp/services/policy_rag/generator.py` | Injectable LLM backend, structured claim+evidence response, exact quote and ID checks |
| `ragapp/services/policy_rag/pipeline.py` | Combine retrieval and generation; default CLI does not call any model |
| `ragapp/services/policy_rag/django_adapter.py` | Opt-in compatibility adapter for the original Django code and click-to-PDF sources |
| `policy_rag_eval/evaluate.py` | Retrieve-only metrics by default; optional live generation evaluation |
| `policy_rag_eval/gold.jsonl` | 17 answerable benchmark questions plus the failing CAS case; manually inspected known relevant PDF pages |
| `policy_rag_eval/negative_cases.jsonl` | 3 explicit post-archive questions and 2 clarification cases |
| `policy_rag_eval/test_pipeline.py` | Offline unit and integration tests with the real index and scripted backend responses |
| `policy_rag_eval/results/` | Actual executed evaluation, per-query rankings, original store audit, index audit and offline tests |

## Stage 1: setup (Windows PowerShell)

Run inside your existing project folder, with your existing venv activated.

```powershell
cd H:\EduPolicyAdvisorBatch6
.\venv\Scripts\Activate.ps1
python -m pip install "pymupdf<2.0"
python -m ragapp.services.policy_rag.indexer
```

The indexer reads the three PDFs in `others/documents/` and writes `policy_index/orders.jsonl`,
`policy_index/chunks.jsonl` and `policy_index/audit.json`. No embedding API key is needed.
Index construction was tested with PyMuPDF 1.26.6. For exactly the same table extraction use
`python -m pip install pymupdf==1.26.6` in the venv. The generated index is intentionally not
included in the overlay; regenerate it from your PDFs. Index and audit use 1-indexed PDF pages,
not printed page numbers.

## Stage 2: retrieval (no LLM needed)

```powershell
python -m ragapp.services.policy_rag.retriever "I am an Assistant Librarian in a Government Engineering and Technological College applying for CAS senior scale promotion with a Ph.D. What courses and committee requirements apply?" -k 5 --mode expanded
python -m policy_rag_eval.evaluate
python -m unittest -v policy_rag_eval.test_pipeline
```

The benchmark compares 5 modes on the **same corpus**:
- baseline: BM25 passage only (not the old Chroma dense system).
- title: BM25 passage plus title/order-number boost.
- filtered: title mode with strict branch filtering before scoring.
- expanded (default): filtered plus promotion of highest-scoring adjacent page from the same top order.
- phrase: expanded plus phrase bigram ranking experiment.

Each result is one distinct order/page, with every chunk on that page attached for inspection.
The rank is calculated from the best matching chunk; the generator receives the reconstructed
page so a neighboring clause on it is not lost.

## Stage 3: run the joined pipeline locally

Retrieval-only, the default:
```powershell
python -m ragapp.services.policy_rag.pipeline "What are the study leave rules for contractual teachers in Government Engineering and Technical Colleges?"
```

For **live** generation, keep your key in your existing project `.env` or local environment.
Do not paste it into chat or commit it. Write `OPENAI_API_KEY` and optionally
`POLICY_RAG_MODEL=gpt-4o-mini` in the local `.env`. On standalone CLI a compatible provider
can also be configured with `POLICY_RAG_BASE_URL`. Calls use the configured provider and
may incur charges.

```powershell
python -m ragapp.services.policy_rag.pipeline "I am an Assistant Librarian in a Government Engineering and Technological College applying for CAS Senior Scale. I already hold a Ph.D. What courses and committee requirements apply?" --live
python -m policy_rag_eval.evaluate --live
```

Live evaluation writes `live_generation_results.json` with answer, validated claim/evidence
pairs, known cited-page recall/overlap, latency, and empty manual correctness/faithfulness fields.
**Fill the manual fields against the underlying Government Orders.** Quote existence is a
structural safety check, not proof of entailment or legal correctness. The current turn's
results do not contain live generation: no API credentials or local model endpoint were available.
Offline tests use a scripted backend and should not be confused with model accuracy.

## Stage 4: opt in to the existing Django app

Test the independent CLI first. Then set the environment flag in PowerShell:

```powershell
$env:POLICY_RAG_V2 = "1"
python manage.py check
python manage.py runserver
```

Or add `POLICY_RAG_V2=1` to your local project .env. The app's existing model factory
is used by the adapter; it retains click-to-PDF citations, original HTML output and lazy translation.
No database migrations are needed. The flag defaults OFF, leaving the legacy implementation
unchanged. With it ON, the v2 query path does not call old Chroma similarity search. Select
one or more original compendium PDFs. Attachments/custom uploaded PDFs are not supported
in this experimental path (explicitly rejected); legacy mode remains available.

Turn off v2 with `Remove-Item Env:POLICY_RAG_V2` (and remove the flag from .env if added),
then restart. Django/LangChain dependencies were not installed in the execution environment;
the changed integration files compile, but the running Django server was not exercised here.

## Evaluation results and interpretation

See `policy_rag_eval/results/retrieval_summary.json` and `retrieval_per_query.csv`.
Pilot gold pages were manually identified using the actual three compendia from the uploaded
ZIP. These labels are not exhaustive relevance judgments, and the set is developmental,
not an independent held-out test. Using the same test queries to choose a default is model
selection; reserve a new independent set for a final estimate.

- Hit@K: percentage of questions whose top K includes at least one known relevant page.
- Recall@K: fraction of labeled relevant pages retrieved, averaged across questions.
- Known-page precision@5: fraction of returned top-five pages that are listed in the pilot labels.
  It is only overlap with known labels, not true precision; unlabeled pages can also be relevant.
- MRR@10: reciprocal rank of the first known relevant page, averaged across questions.
- Branch precision@5: among the five explicit-branch queries only, fraction of retrieved pages
  whose **stored** branch matches the expected code; not proof that every provision applies.
- Negative route checks cover only explicit year/clarification guards, not open-ended abstention.

### Key audit findings and limitations

1. Original Chroma snapshots: 813 chunks; none have a branch_code metadata field. Existing
   G.O. number metadata can be used to derive normalized branch identifiers. Old similarity
   search did not constrain branch, and chunks were up to 6,000 characters across pages.
2. New TOC index: printed/PDF-page offsets are derived for the three specific supplied files.
   Some TOC ranges omit continuation pages or combine multiple orders. Index audit logs 75
   unassigned pages; readable numbered gaps are retained as Unknown, not silently labeled.
   These are excluded from explicit branch retrieval. A manual split resolves the final
   Volume III compound K-3/fellowship range; other compound catalog entries require review.
   The TOC-derived order/date fields are marked provisional; verified identity ultimately
   needs order-header and continuation-page checks. CAS order page 186 has a conflicting
   extracted year versus TOC and forwarding endorsements, so the generator omits a certain date.
3. Source-specific mapping matters: the compendium labels government-run general degree
   colleges under Appointment Branch (Edn(A)), while government-aided/sponsored colleges
   are Edn(CS). The router distinguishes explicit government general degree from aided
   colleges rather than treating all government colleges as engineering colleges. Confirm
   this rule with your policy SME. Unknown scope uses discovery retrieval; ambiguous government
   college or multi-branch comparisons return clarification. English rules are not a complete
   multilingual classifier; role/subject relevance still needs review; cross-branch
   exceptions require a separately approved applicability map.
4. Page expansion does not guarantee all facts within top K; it increases context.
   The default is a measured development choice, not production-ready. The benchmark still
   misses the precise weekly direct-teaching guideline query in the first ten pages.
5. Genuine evaluation of generated correctness, completeness, faithfulness, and refusal
   behavior requires a configured model and human-validated answer set. No legal advice is
   established by retrieval metrics. Expand independent test questions before deployment.

## Next measured experiment

Build dense embeddings with your chosen local embedding model for the new page-bounded chunks,
compare dense-only and reciprocal-rank-fusion hybrid against the exact same dev/held-out
gold. Add title and role-aware reranking and institution-applicability checks, then a source
metadata review. Only enable v2 for production once retrieval and live generation pass the agreed thresholds.
