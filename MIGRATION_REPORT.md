# Migration Report: Google Gemini to OpenAI API Transition

**Project:** West Bengal Higher Education Department — Education Policy Advisor (Batch 6)  
**Date:** November 19, 2026  
**Status:** Successfully Migrated & Verified Locally  

---

## 1. Executive Summary

This document provides a comprehensive record of all architectural, algorithmic, and code changes made to transition the Education Policy Advisor RAG system from **Google Gemini** (`gemini-3.6-flash` and `gemini-embedding-001`) to **OpenAI** (`gpt-4o-mini` and `text-embedding-3-small`).

In addition to replacing the API client libraries, this migration resolved three critical underlying issues:
1. **Embedding Dimension Incompatibility** (3072D vs. 1536D) requiring complete vectorstore regeneration.
2. **PyMuPDF 2.1 Breaking Changes** in table parsing that prevented government order extraction.
3. **Retrieval Starvation & Citation Stripping Bugs** that previously caused missing cross-document citations and erased frontend citation badges.

---

## 2. Summary of Modified Files

| File | Purpose of Modification |
|---|---|
| `requirements.txt` | Replaced `langchain-google-genai` with `langchain-openai`; pinned `pymupdf<2.0`. |
| `pdf_processing.py` | Migrated embeddings factory to `OpenAIEmbeddings` (`text-embedding-3-small`). |
| `rag_utils.py` | Migrated LLM backend to `ChatOpenAI` (`gpt-4o-mini`); fixed citation-stripping bug; balanced multi-document retrieval. |
| `formatting.py` | Added multi-bullet parser (`*`, `-`, `•`) to ensure HTML rendering is robust across model output styles. |
| `ragapp/views.py` | Implemented sequential citation renumbering (`[1], [2], [3]...`) for clean frontend presentation. |
| `build.sh` | Optimized Render build script to utilize pre-built vectorstores, eliminating 15-minute rebuild timeouts. |
| `sample.env` / `.env` | Replaced `GOOGLE_API_KEY` with `OPENAI_API_KEY`. |
| `vectorstores/` | Re-embedded all 3 compendium volumes with 1536-dimensional OpenAI embeddings. |

---

## 3. Detailed Component-by-Component Changes

### 3.1. Package Dependencies (`requirements.txt`)
* **Previous:** Depended on `langchain-google-genai` and unpinned `pymupdf`.
* **Changes:**
  - Removed `langchain-google-genai`.
  - Added `langchain-openai`.
  - Pinned `pymupdf<2.0` (specifically 1.25.x).
* **Rationale:** In PyMuPDF 2.x, the table extraction API changed header parsing (returning `['SI\nNo', 'Subject', 'OrderNo', 'Date', 'PageNo\n.']` instead of `Page No.`) and concatenated words without spaces, causing zero tables to be detected and crashing vectorstore generation. Pinned `<2.0` permanently resolves this.

---

### 3.2. Embeddings & Ingestion (`pdf_processing.py`)
* **Previous:**
  ```python
  from langchain_google_genai import GoogleGenerativeAIEmbeddings
  EMBED_MODEL = "gemini-embedding-001"  # 3072 dimensions
  def get_embeddings():
      return GoogleGenerativeAIEmbeddings(model=EMBED_MODEL, google_api_key=os.getenv("GOOGLE_API_KEY"))
  ```
* **New:**
  ```python
  from langchain_openai import OpenAIEmbeddings
  EMBED_MODEL = "text-embedding-3-small"  # 1536 dimensions
  def get_embeddings():
      return OpenAIEmbeddings(model=EMBED_MODEL, openai_api_key=os.getenv("OPENAI_API_KEY"))
  ```
* **Impact:** Vector representation shifted from 3072 to 1536 dimensions. Existing vector databases were completely re-embedded locally across all three Compendium PDFs (813 chunks total).

---

### 3.3. Language Model & Generation (`rag_utils.py`)
* **Previous:**
  ```python
  from langchain_google_genai import ChatGoogleGenerativeAI
  LLM_MODEL = "gemini-3.6-flash"
  def get_llm():
      return ChatGoogleGenerativeAI(model=LLM_MODEL, google_api_key=os.getenv("GOOGLE_API_KEY"), max_output_tokens=5000, temperature=0)
  ```
* **New:**
  ```python
  from langchain_openai import ChatOpenAI
  LLM_MODEL = "gpt-4o-mini"
  def get_llm():
      return ChatOpenAI(model=LLM_MODEL, openai_api_key=os.getenv("OPENAI_API_KEY"), max_tokens=5000, temperature=0)
  ```

---

### 3.4. Retrieval Balancing & Document Starvation Fix (`rag_utils.py`)
* **Problem:** In the legacy code, `retrieve_across_stores()` sorted all chunks across all PDFs purely by raw distance and applied a strict relative cutoff:
  $$\text{cutoff} = \text{best\_score} \times 1.25$$
  Because OpenAI embeddings produce larger L2 distances (~0.84–1.15) compared to Gemini (~0.45–0.60), Volume I (which had many generic leave sections) monopolized all top slots (`score < 1.050`), and all 61 chunks from Volume II and Volume III were dropped as "weak chunks."
* **Solution:**
  1. Increased `rel_margin` from `0.25` to `0.45` in both the function definition and the caller in `query_with_citations()`.
  2. Implemented a **per-document cap** (`max_per_store = 6`):
     ```python
     num_stores = max(len(vectorstores), 1)
     max_per_store = max(k // num_stores + 2, 4) if num_stores > 1 else k
     ```
     Once Volume I reaches its cap, top Government Orders from Volume II and Volume III are guaranteed inclusion in the context.

---

### 3.5. Citation Stripping Bug Fix (`rag_utils.py`)
* **Problem:** The legacy `clean_citations()` function contained:
  ```python
  if "does not contain sufficient information" in ans.lower():
      ans = re.sub(r"\[\d+\]", "", ans)  # Wiped out every citation in the entire answer!
  ```
  Whenever OpenAI answered a query thoroughly but added an edge-case caveat at the end (e.g., *"The provided text does not contain sufficient information regarding private colleges"*), `clean_citations()` deleted every `[1]`, `[2]`, `[3]` from the entire response, leaving blank spaces before periods (`mandatory .`) and an empty Sources list.
* **Solution:** Modified to only strip citations if the answer is a short, pure refusal (`len(trimmed) < 200`):
  ```python
  def clean_citations(ans: str) -> str:
      trimmed = ans.strip()
      if trimmed.lower().startswith("the provided text does not contain sufficient information") and len(trimmed) < 200:
          ans = re.sub(r"\[\d+\]", "", ans)
          ans = re.sub(r"\*\*Sources?:?\*\*.*$", "", ans, flags=re.MULTILINE)
          ans = ans.strip()
          ans += "\n\n(No sources cited - information not found in text.)"
      return ans
  ```

---

### 3.6. Markdown HTML Formatting (`formatting.py`)
* **Problem:** `format_answer_html()` used `re.search(r'\s\*\s+\S', answer_text)` and only converted lines beginning with asterisks (`* `) into bullet lists. OpenAI defaulted to hyphens (`- `), causing the answer to collapse into an unformatted continuous block of text.
* **Solution:** Updated the regular expression to match `[*\-•]`:
  ```python
  if re.search(r'(?:^|\s)[*\-•]\s+\S', answer_text):
      parts = re.split(r'(?:^|\s*)[*\-•]\s+', answer_text)
  ```

---

### 3.7. Sequential Citation Renumbering (`ragapp/views.py`)
* **Problem:** When 14 chunks are retrieved, a query might cite chunks `[5]`, `[7]`, and `[12]`. On the frontend, this looked arbitrary and non-sequential.
* **Solution:** Added `renumber_citations()` in `views.py`. It inspects the generated answer, maps whatever chunks were cited to sequential order (`1, 2, 3...` by first appearance), replaces the in-text tags, and updates the `citation_data` IDs. The user sees clean `Source [1]`, `Source [2]`, `Source [3]` both in the prose and in the collapsible Source cards, with PDF highlights fully preserved.

---

### 3.8. Deployment Optimization (`build.sh`)
* **Previous:** `python manage.py build_vectorstores --force` was executed on every Render deployment.
* **Problem:** Rebuilding three compendiums on Render's free tier took 15+ minutes, risked HTTP timeouts, and consumed unnecessary embedding API quota on every git push.
* **Solution:** Commented out the rebuild step in `build.sh`. The vectorstores are pre-built locally and tracked directly in Git (`vectorstores/** binary`), allowing Render builds to complete in ~90 seconds.

---

## 4. Verification & Testing Results

| Test Query | Volume Sources | Citation Integrity | Result |
|---|---|---|---|
| *"I am a part-time teacher can I take 12 days casual leave in a year?"* | Vol I (Calcutta Univ.) & Vol II (2010 GO) | Cited both sets of rules; renumbered `[1], [2]...` | **PASSED** |
| *"What are the rules for Career Advancement for professors in engineering colleges?"* | Vol I & Vol II | All PBAS/API stages cited; Sources list populated | **PASSED** |
| *"Under university examination rules, within how many working days must a candidate apply for paper review?"* | Vol I | Exact 7-day rule cited | **PASSED** |
