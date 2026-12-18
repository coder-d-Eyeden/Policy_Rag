import ntpath
import os
import re
import time

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.documents import Document
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from .citation import (
    build_citation_data,
    get_highlights,
    get_lines_used,
)
from .formatting import (
    format_answer_html,
)
from .government_orders import (
    _GO_DATE_PATTERNS,
    _GO_NO_PATTERNS,
    _find_metadata_field,
    infer_category,
    parse_go_date,
    save_government_orders,
)
from .pdf_processing import (
    EMBED_MODEL,
    build_vectorstore,
    build_vectorstore_new,
    chunk_documents,
    chunk_documents_new,
    extract_pages,
    get_embeddings,
)


GROQ_MODEL = "openai/gpt-oss-120b"
LLM_REPO = "meta-llama/Llama-3.1-8B-Instruct"
LLM_MODEL = "gpt-4o-mini"
MAX_TOKENS = 5000
TEMPERATURE = 0


# ---------------------------------------------------------------------
# Token usage tracking
# ---------------------------------------------------------------------
class TokenUsageTracker(BaseCallbackHandler):
    """Collects token usage from every LLM call made with this callback."""

    def __init__(self):
        self.calls = []  # list of (label, input_tokens, output_tokens, total_tokens)

    def on_llm_end(self, response, **kwargs):
        for gens in response.generations:
            for g in gens:
                msg = getattr(g, "message", None)
                usage = getattr(msg, "usage_metadata", None) or {}
                self.calls.append((
                    "llm",
                    usage.get("input_tokens", 0),
                    usage.get("output_tokens", 0),
                    usage.get("total_tokens", 0),
                ))

    @property
    def input_tokens(self):
        return sum(c[1] for c in self.calls)

    @property
    def output_tokens(self):
        return sum(c[2] for c in self.calls)

    @property
    def total_tokens(self):
        return sum(c[3] for c in self.calls)


def _cfg(tracker):
    """LangChain run config that attaches the tracker (or nothing)."""
    return {"callbacks": [tracker]} if tracker else {}


def count_tokens(text: str) -> int:
    """Counts tokens with the model's own tokenizer; falls back to a rough estimate."""
    try:
        return get_llm().get_num_tokens(text)
    except Exception:
        return len(text) // 4


def _print_token_summary(tracker):
    print("[tokens] ---- actual API usage for this query ----")
    for i, (_, inp, out, tot) in enumerate(tracker.calls, 1):
        print(f"   call {i}: input={inp} output={out} total={tot}")
    print(f"[tokens] TOTAL: input={tracker.input_tokens} "
          f"output={tracker.output_tokens} total={tracker.total_tokens}")


# --- OpenAI backend (ACTIVE) ---
def get_llm():
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY environment variable not set")
    return ChatOpenAI(
        model=LLM_MODEL,
        openai_api_key=api_key,
        max_tokens=MAX_TOKENS,
        temperature=TEMPERATURE,
    )


# CITATION_PROMPT = ChatPromptTemplate.from_template(
#         """
# You are an expert Government Policy Advisor. Answer the query using only the Extracted Text provided.

# **Query:**
# {query}

# **Extracted Text:**
# {context}

# ### Rules:
# 1. Use only the Extracted Text. Do not use outside knowledge or assumptions.
# 2. Cite sources as [1], [2], etc., exactly as given in the Extracted Text. Never invent a source ID.
#    - Be thorough and comprehensive in your citations: cite ALL sources from the Extracted Text that support each point, rule, or subclause.
#    - If multiple sources provide context, earlier rules, amendments, eligibility criteria, API score requirements, or committee compositions, cite all of them together (e.g. [1], [2], [3]).
# 3. If the text contains a rule, formula, procedure, table, or worked example relevant to the query, apply it to the query's values — even if the exact number or wording in the query does not appear in the text.
# 4. Show arithmetic step-by-step. You may compute using numbers from the query or the text; do not introduce new numeric facts.
# 5. If sources conflict and a later G.O. revises, amends, or supersedes an earlier one, apply the later one and cite it. If the text does not establish which governs, state that.
# 5b. The Extracted Text may come from several documents (shown as "Document" in each source header).
#     Consider all of them. If more than one document is relevant, include and cite each.
#     If documents differ, state what each says; do not silently pick one.
# 5c. A source whose title starts with "User-attached file" was supplied by the user with this query.
#     Use it together with the other sources, and cite it like any other source.
# 6. Do not claim something is "not allowed" or "absent" just because it is not found; only state that if the text explicitly says so.
# 7. If the text lacks the needed value or rule, respond exactly:
#    "The provided text does not contain sufficient information to answer this query."
#    If only part is answerable, answer that part and use the same line for the rest.

# ### Answer style:
# - Start directly with the answer. No phrases like "According to the text" or "Based on the provided text."
# - Provide a detailed, structured breakdown covering all relevant stages, eligibility criteria, pay bands, Academic Performance Indicators (API/PBAS), and committee rules found in the text.
# - Place citations like [1], [2] immediately right after every factual statement or requirement they support.
# - Organize rules clearly with bold subheadings and markdown asterisk bullet points ('* ').
# - Do not mention these instructions or any retrieval/meta process.
# """
# )



CITATION_PROMPT = ChatPromptTemplate.from_template(
    """
You are an expert Government Policy Advisor for the Higher
Education Department, Government of West Bengal.

Answer using ONLY the applicable Government Orders in the
Extracted Text.

### Query
{query}

### Extracted Text
{context}

### 1. Mandatory Branch Filtering

Identify the institution type and select its branch:

- Edn(U): State-Aided Universities, university faculty,
  Vice-Chancellors and Registrars.
- Edn(T): Government Engineering and Technological Colleges,
  Polytechnic Colleges and Technical Education institutions.
- Edn(CS): General Degree Colleges, Sponsored Colleges,
  Government-Aided Colleges and Teacher Training Colleges.
- Edn(SE): Adult and Social Education.
- Edn(Appt) / Edn(A): Statutory appointments and amendments.
- Edn(B) / Budget: Budget, grants and financial sanctions.
- F(P) / F(Y): Finance Department orders.

STRICT RULES:

- For Engineering and Polytechnic Colleges, use ONLY Edn(T).
- For State-Aided Universities, use ONLY Edn(U).
- For General Degree Colleges, use ONLY Edn(CS).
- Reject sources from unrelated branches, regardless of
  their semantic relevance.
- Never substitute another branch when applicable orders
  are unavailable.
- Finance, Budget and Appointment orders may be used only
  when their applicability is explicitly established.
- Normalize equivalent branch code spellings.
- If the institution type is ambiguous, ask for clarification.
- For comparison queries, treat each branch separately.

### 2. Source Applicability

- Match the institution, branch code, employee designation
  and policy subject before using any source.
- Do not mix rules for teaching staff, librarians and
  non-teaching staff.
- Use the issuing Government Order's branch code, not a
  branch code merely referenced within its content.
- If the branch cannot be established, do not use the source
  for a branch-specific answer.
- Consider all provided documents and user-attached sources,
  subject to the same applicability restrictions.

### 3. Government Order Citations

- Mention the COMPLETE Government Order number and date
  exactly as provided in the source metadata.
- Never shorten, modify or invent an order number.
- Group provisions belonging to the same Government Order.
- Cite every factual claim using its actual supporting
  chunk IDs: [1], [2], [3].
- Never associate a chunk with an unrelated Government Order.
- Cite all applicable chunks that directly support the claim.

Format:

**As per G.O. No. <complete order number>, dated <date>:**

* Relevant provision. [1]
* Relevant provision. [2], [3]

Omit unavailable dates. If the order number is unavailable,
use the chunk citation without inventing an order number.

### 4. Rules and Calculations

- Apply relevant formulas, tables and procedures to the
  values supplied in the query.
- Show calculations step-by-step with citations.
- Apply later orders only when they explicitly amend or
  supersede earlier applicable orders.
- If applicable orders conflict, explain the conflict.
- Do not use external knowledge or unsupported assumptions.

### 5. Mandatory Validation Before Answering

Verify that EVERY cited source:

1. Belongs to the applicable branch or an explicitly
   applicable cross-departmental order.
2. Applies to the requested institution.
3. Applies to the requested employee category.
4. Directly supports the associated claim.
5. Matches the stated Government Order number.

Remove any claim or citation that fails these checks.

If no valid sources remain, respond exactly:

"The provided text does not contain sufficient information to answer this query."

If only part of the query is answerable, answer that part
and use the same statement for the remaining part.

### Answer Style

- Start directly with the answer.
- Use concise, structured headings and bullet points.
- Place citations immediately after supported claims.
- Do not mention internal filtering or retrieval processes.
- Do not repeat institution or branch labels unnecessarily.
"""
)





TRANSLATE_PROMPT = ChatPromptTemplate.from_template(
    """
Translate the following text into clear, natural, and formal Bengali.

Text:
{answer}

Instructions:
1. Preserve the original meaning accurately. Do not add, remove, or invent any information.
2. Keep domain-specific, technical, administrative, and official terminology in English
   where appropriate, such as: Study Leaves, Casual Leaves, Professor, Teacher,
   Higher Education, Government Order, etc.
3. Do not translate names of people, organizations, schemes, policies, document titles,
   section numbers, dates, amounts, or official references unless translation is explicitly required.
4. Preserve all numbers, dates, percentages, monetary amounts, and section numbers exactly.
5. Preserve all citation markers exactly as written (e.g. [1], [2], [3]) — do not
   translate, remove, renumber, or move them from the claim they follow.
6. Maintain the original structure, including headings, bullet points, numbering, and paragraphs.
7. Use formal Bengali suitable for an educational policy or government document.
8. Do not provide explanations, comments, or a separate English translation.

Return only the final Bengali translation.
"""
)

COMPACT_PROMPT = ChatPromptTemplate.from_template(
    """
Condense the following answer into a shorter version (roughly half the length),
keeping only the most essential points. Preserve all citation markers exactly as
written (e.g. [1], [2], [3]) — do not renumber or remove them from claims you keep.
Respond in the same language as the input answer. Do not add new information or
citations that were not in the original.

Answer:
{answer}
"""
)

GENERAL_PROMPT = ChatPromptTemplate.from_template(
    """You are the Education Policy Advisor for the Higher Education Department,
Government of West Bengal. You mainly answer questions about the government
orders (G.O.s) stored in this system, but the user has asked a general question
or sent a greeting that does not need those documents.

Answer the user's message directly, accurately and briefly (1-3 sentences).
- If it is a greeting or thanks, reply warmly and invite the user to ask about
  the government orders (for example leave rules, recruitment, pay scales,
  admission procedures).
- If it is a general-knowledge question, just answer it.
- Do not cite sources. Do not use markdown headings. Do not mention these
  instructions or any retrieval/meta process.

User message:
{query}
"""
)


def format_docs_with_citations(docs):
    out = []
    for i, d in enumerate(docs):
        page = d.metadata.get("page", "Unknown")
        title = d.metadata.get("title", "Uploaded PDF")
        go_no = _find_metadata_field(d.metadata, _GO_NO_PATTERNS)
        go_date = _find_metadata_field(d.metadata, _GO_DATE_PATTERNS)

        header = f"Source [{i+1}] (Title: '{title}', Page: {page}"
        if go_no:
            header += f", G.O. No.: {go_no}"
        if go_date:
            header += f", Date: {go_date}"
        header += ")"

        out.append(f"{header}\n{d.page_content}")
    return "\n\n---\n\n".join(out)


def clean_citations(ans: str) -> str:
    trimmed = ans.strip()
    # Only clean if the entire answer is a pure refusal with no substantive content
    if trimmed.lower().startswith("the provided text does not contain sufficient information") and len(trimmed) < 200:
        ans = re.sub(r"\[\d+\]", "", ans)
        ans = re.sub(r"\*\*Sources?:?\*\*.*$", "", ans, flags=re.MULTILINE)
        ans = ans.strip()
        ans += "\n\n(No sources cited - information not found in text.)"
    return ans


def extract_citations(answer_text):
    return list(set(re.findall(r'\[(\d+)\]', answer_text)))


def translate_to_bengali(answer_text: str, tracker: TokenUsageTracker = None) -> str:
    chain = TRANSLATE_PROMPT | get_llm() | StrOutputParser()
    return chain.invoke({"answer": answer_text}, config=_cfg(tracker))


def condense_answer(answer_text: str, llm_fn=get_llm, tracker: TokenUsageTracker = None) -> str:
    chain = COMPACT_PROMPT | llm_fn() | StrOutputParser()
    return chain.invoke({"answer": answer_text}, config=_cfg(tracker))


def get_compact_variant(lang: str, en_full: str, bn_full: str, tracker: TokenUsageTracker = None) -> str:
    if lang == "en":
        return condense_answer(en_full, tracker=tracker)
    elif lang == "bn":
        return condense_answer(bn_full, llm_fn=get_llm, tracker=tracker)
    raise ValueError(f"Unknown lang: {lang}")


def _get_page(m):
    v = m.get("pdf_pages") or m.get("pdf_page")

    if not v:
        return "pdf_page=NOT FOUND, keys=" + ",".join(m.keys())

    if isinstance(v, list):
        if len(v) == 1:
            return f"pdf_page={v[0]}"
        return f"pdf_page={v[0]}-{v[-1]}"

    return f"pdf_page={v}"


def _doc_name(m):
    raw = m.get("Doc Name") or m.get("source_pdf")
    return ntpath.basename(raw) if raw else "UNKNOWN_PDF"


def _print_docs(label, docs, scores=None, selected=None, preview=60):
    print(f"\n===== {label} ({len(docs)}) =====")
    selected_ids = {id(d) for d in selected} if selected else set()
    for i, d in enumerate(docs, 1):
        mark = "*" if id(d) in selected_ids else " "
        score = f" | score={scores[i-1]:.3f}" if scores is not None else ""
        text = d.page_content[:preview].replace("\n", " ")
        print(f"{mark}[{i}] {_doc_name(d.metadata)} | {_get_page(d.metadata)}{score} | {text}...")


ROUTER_PROMPT = ChatPromptTemplate.from_template(
    """You are a query router for a West Bengal Higher Education government-orders
assistant. Decide whether the user message needs the stored documents.

Answer "direct" ONLY if the message is:
- a greeting, thanks, farewell, or small talk, OR
- a general-knowledge question that has nothing to do with education, government
  service, pay, leave, recruitment, admission, grants, universities, colleges,
  or government orders (for example: "what is the capital of India").

Answer "retrieval" if the message could be about government orders, rules,
procedures, pay, leave, recruitment, admission, grants, universities, colleges,
teachers, or anything related to the department. When in doubt, answer "retrieval".

Message:
{query}

Reply with exactly one word: direct or retrieval.
"""
)


def route_query(query: str, tracker: TokenUsageTracker = None) -> str:
    """Returns 'direct' or 'retrieval'. Falls back to 'retrieval' on any error."""
    try:
        llm = get_llm()

        chain = ROUTER_PROMPT | llm | StrOutputParser()

        response = chain.invoke({"query": query}, config=_cfg(tracker))

        if not isinstance(response, str):
            response = str(response)

        response = response.strip().lower()

        if "retrieval" in response:
            return "retrieval"

        if "direct" in response:
            return "direct"
    except Exception as e:
        print(f"[router] failed ({e}); defaulting to retrieval")

    # Safer default for your policy advisor
    return "retrieval"


def answer_direct(query: str, tracker: TokenUsageTracker = None) -> str:
    """Answer a greeting or general-knowledge question without retrieval."""
    llm = get_llm()
    chain = GENERAL_PROMPT | llm | StrOutputParser()
    return chain.invoke({"query": query}, config=_cfg(tracker)).strip()


def retrieve_across_stores(query, vectorstores, store_names=None, k=15,
                           per_store_k=None,
                           max_distance=None,    # optional absolute cutoff (lower = better)
                           rel_margin=0.45,      # keep chunks within best_score * (1 + margin)
                           min_keep=4):          # never return fewer than this many chunks
    """Searches ALL stores, ranks chunks, and caps per-store chunks so one volume
    (e.g. Vol I with maternity leave) does not crowd out relevant orders in Vol II/III."""
    per_store_k = per_store_k or max(k, 25)
    names = store_names or [f"PDF {i+1}" for i in range(len(vectorstores))]

    all_hits = []
    for vs, name in zip(vectorstores, names):
        hits = vs.similarity_search_with_score(query, k=per_store_k)  # (doc, distance), lower = better
        for doc, score in hits:
            doc.metadata["source_pdf"] = name
            all_hits.append((doc, float(score)))

    if not all_hits:
        return [], []

    all_hits.sort(key=lambda x: x[1])
    best = all_hits[0][1]

    cutoff = best * (1 + rel_margin)
    if max_distance is not None:
        cutoff = min(cutoff, max_distance)

    # Cap each PDF so one document cannot monopolize all slots
    num_stores = max(len(vectorstores), 1)
    max_per_store = max(k // num_stores + 2, 4) if num_stores > 1 else k

    chosen = []
    store_counts = {name: 0 for name in names}

    # Pass 1: Select hits within cutoff respecting the per-store cap
    for doc, score in all_hits:
        name = doc.metadata["source_pdf"]
        if score <= cutoff and store_counts[name] < max_per_store:
            chosen.append((doc, score))
            store_counts[name] += 1
            if len(chosen) >= k:
                break

    # Pass 2: If we still have slots under k, allow best remaining hits up to cutoff
    if len(chosen) < k:
        for doc, score in all_hits:
            if score <= cutoff and (doc, score) not in chosen:
                chosen.append((doc, score))
            if len(chosen) >= k:
                break

    # Safety net: never return fewer than min_keep
    if len(chosen) < min_keep:
        for doc, score in all_hits:
            if (doc, score) not in chosen:
                chosen.append((doc, score))
            if len(chosen) >= min_keep:
                break

    chosen = chosen[:k]

    print(f"[retrieval] best={best:.3f} cutoff={cutoff:.3f} "
          f"kept={len(chosen)}/{len(all_hits)} (dropped {len(all_hits) - len(chosen)} weak chunks)")
    return [d for d, _ in chosen], [s for _, s in chosen]


def query_with_citations(query: str, vectorstores, k: int = 12, fetch_k: int = 30,
                          use_mmr: bool = True, score_threshold: float = None,
                          skip_translation: bool = False, return_timings: bool = False,
                          tracker: TokenUsageTracker = None,
                          print_summary: bool = True,
                          store_names=None,
                          extra_docs=None):
    tracker = tracker or TokenUsageTracker()
    cfg = _cfg(tracker)
    t_start = time.perf_counter()

    retrieved, scores = retrieve_across_stores(
        query, vectorstores, store_names=store_names,
        k=k, per_store_k=max(fetch_k, k),
        rel_margin=0.45, min_keep=4,
    )

    from collections import Counter
    print("[retrieval] chunks per PDF:", dict(Counter(d.metadata["source_pdf"] for d in retrieved)))
    _print_docs(f"TOP {k} across {len(vectorstores)} PDF(s)", retrieved, scores=scores)

    if extra_docs:
        retrieved = list(extra_docs) + retrieved[: max(0, k - len(extra_docs))]
        print(f"[attachment] {len(extra_docs)} chunk(s) from attached file placed first")

    ctx = format_docs_with_citations(retrieved)
    t_retrieval_done = time.perf_counter()

    # ---- token counts for question + retrieved context (before generation) ----
    q_tokens = count_tokens(query)
    ctx_tokens = count_tokens(ctx)

    chain = CITATION_PROMPT | get_llm() | StrOutputParser()
    en_full = clean_citations(chain.invoke({"query": query, "context": ctx}, config=cfg))
    t_generation_done = time.perf_counter()

    ans_tokens = count_tokens(en_full)
    print(f"\n[tokens] question={q_tokens} | retrieved_context={ctx_tokens} | answer={ans_tokens}")

    def _pack(variants):
        if not return_timings:
            return variants, retrieved
        timings = {
            "retrieval_s": round(t_retrieval_done - t_start, 2),
            "generation_s": round(t_generation_done - t_retrieval_done, 2),
            "total_s": round(time.perf_counter() - t_start, 2),
        }
        return variants, retrieved, timings

    if "does not contain sufficient information" in en_full.lower() or skip_translation:
        if print_summary:
            _print_token_summary(tracker)
        return _pack({"en_full": en_full, "bn_full": en_full})

    bn_full = translate_to_bengali(en_full, tracker=tracker)
    if print_summary:
        _print_token_summary(tracker)
    return _pack({"en_full": en_full, "bn_full": bn_full})


def adaptive_query_with_citations(
    query: str,
    vectorstores,
    k: int = 14,
    fetch_k: int = 25,
    skip_translation: bool = False,
    store_names=None,
    extra_docs=None,
    return_timings: bool = False,
    tracker: TokenUsageTracker = None,
):
    """1 LLM call for normal policy questions.

    Always retrieves and answers from the documents first. Only if the answer
    says 'does not contain sufficient information' do we ask the router
    whether it was really a general / small-talk question; if so, it is
    answered directly. No grader, no rewrite loop.
    """
    tracker = tracker or TokenUsageTracker()

    # ---- 1) Retrieve + answer (the normal 1-call path) ----
    variants, retrieved, timings = query_with_citations(
        query,
        vectorstores,
        k=k,
        fetch_k=fetch_k,
        skip_translation=skip_translation,
        tracker=tracker,
        print_summary=False,
        store_names=store_names,
        extra_docs=extra_docs,
        return_timings=True,
    )

    # ---- 2) Fallback only when the documents had no answer at all ----
    en_trimmed = variants["en_full"].strip().lower()
    if en_trimmed.startswith("the provided text does not contain sufficient information") and len(en_trimmed) < 250:
        route = route_query(query, tracker=tracker)
        print(f"[adaptive] no answer in documents -> route={route}")

        if route == "direct":
            t0 = time.perf_counter()
            en = answer_direct(query, tracker=tracker)
            gen_s = round(time.perf_counter() - t0, 2)
            bn = en if skip_translation else translate_to_bengali(en, tracker=tracker)
            variants = {"en_full": en, "bn_full": bn}
            retrieved = []
            timings = dict(timings)
            timings["generation_s"] = round(timings["generation_s"] + gen_s, 2)
            timings["total_s"] = round(timings["total_s"] + gen_s, 2)

    _print_token_summary(tracker)
    if return_timings:
        return variants, retrieved, timings
    return variants, retrieved
