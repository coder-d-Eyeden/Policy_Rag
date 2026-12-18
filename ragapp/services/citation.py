import ntpath          # handles Windows-style paths stored in chunk metadata
import os
import re
import unicodedata

import pymupdf as fitz  # PyMuPDF
from django.conf import settings

from .government_orders import _find_metadata_field, _GO_NO_PATTERNS, _GO_DATE_PATTERNS

_BAD_CHARS = re.compile(
    r'[\ufffd\x00-\x08\x0b-\x1f\x7f-\x9f\ue000-\uf8ff\u00ad\u200b-\u200d\u2060\ufeff]'
)


def clean_text(t: str) -> str:
    t = unicodedata.normalize('NFKC', t or '')
    t = _BAD_CHARS.sub('', t)
    t = re.sub(r'\s+', ' ', t)
    return re.sub(r'\s+([.,;:])', r'\1', t).strip()


def make_snippet(chunk_text, span_words, limit=250):
    """Use the full span the answer drew from. Fall back to the chunk start."""
    source = ' '.join(span_words) if span_words else chunk_text
    return clean_text(source)[:limit]


# ---------------------------------------------------------------------
# PDF text matching + highlight coordinates
# ---------------------------------------------------------------------
def get_lines_used(chunk_text, answer_text):
    """No longer used by build_citation_data; kept for compatibility."""
    lines_used = []
    for line in chunk_text.split('\n'):
        line_stripped = line.strip()
        if not line_stripped:
            continue
        words = line_stripped.split()
        if len(words) > 2:
            for j in range(len(words) - 2):
                phrase = ' '.join(words[j:j + 3])
                if phrase.lower() in answer_text.lower():
                    lines_used.append(line_stripped)
                    break
    return lines_used


def _key(word):
    return re.sub(r"\W+", "", word.lower())


_SENT_END = re.compile(r'[.!?\u0964]["\')\]]*$')   # . ! ? and the Bengali danda


def _expand_to_sentence(words, s, e, max_extend=40):
    """Grow [s, e] outward to the start of the first sentence and the end of the last one."""
    lo = max(0, s - max_extend)
    while s > lo and not _SENT_END.search(words[s - 1]):
        s -= 1
    hi = min(len(words) - 1, e + max_extend)
    while e < hi and not _SENT_END.search(words[e]):
        e += 1
    return s, e


def get_cited_span(chunk_text, answer_text, cited_id, max_gap=40, expand=True):
    """Returns the full contiguous region of the chunk that the answer used
    (first matched word -> last matched word, widened to whole sentences)."""
    sentences = re.split(r"(?<=[.!?\u0964])\s+|\n+", answer_text)
    tag = re.compile(r"\[[^\]]*\b" + re.escape(str(cited_id)) + r"\b[^\]]*\]")
    mine = [s for s in sentences if tag.search(s)]
    source = " ".join(mine) if mine else answer_text
    source = re.sub(r"\[[^\]]*\]", " ", source)

    ans_keys = [k for k in (_key(w) for w in source.split()) if k]
    words = chunk_text.split()
    keys = [_key(w) for w in words]

    for n in (3, 2):
        grams = {tuple(ans_keys[i:i + n]) for i in range(len(ans_keys) - n + 1)}
        hit = [False] * len(words)
        for i in range(len(words) - n + 1):
            w = keys[i:i + n]
            if all(w) and tuple(w) in grams:
                for j in range(i, i + n):
                    hit[j] = True

        idx = [i for i, h in enumerate(hit) if h]
        if not idx:
            continue

        # merge hits into regions; a larger gap keeps the whole used passage together
        clusters = [[idx[0]]]
        for i in idx[1:]:
            if i - clusters[-1][-1] - 1 <= max_gap:
                clusters[-1].append(i)
            else:
                clusters.append([i])
        best = max(clusters, key=len)            # region with the most matched words
        if n == 2 and len(best) < 4:
            continue

        s, e = best[0], best[-1]
        if expand:
            s, e = _expand_to_sentence(words, s, e)
        return words[s:e + 1]
    return []


def _find_seq(keys, seq, start=0):
    n = len(seq)
    for i in range(start, len(keys) - n + 1):
        if keys[i:i + n] == seq:
            return i
    return -1


def _find_span_in_keys(keys, span_keys, max_gap=40):
    """Locate span_keys inside keys. Returns (start, end) indexes or None."""
    n = len(span_keys)

    # 1) exact: first few words ... last few words
    start = -1
    for L in (4, 3, 2):
        start = _find_seq(keys, span_keys[:min(L, n)], 0)
        if start != -1:
            break
    if start != -1:
        for L in (4, 3, 2):
            seq = span_keys[-min(L, n):]
            pos = _find_seq(keys, seq, start)
            if pos != -1:
                end = pos + len(seq) - 1
                if start <= end <= start + 3 * n + 20:
                    return start, end
                break

    # 2) fuzzy fallback: the text differs slightly between get_text() and
    #    get_text("words") (hyphenation, ligatures, odd ordering), so use
    #    n-gram hits and take the strongest cluster
    for g in (3, 2):
        if n < g:
            continue
        grams = {tuple(span_keys[i:i + g]) for i in range(n - g + 1)}
        idx = sorted({j for i in range(len(keys) - g + 1)
                      if tuple(keys[i:i + g]) in grams
                      for j in range(i, i + g)})
        if not idx:
            continue
        clusters = [[idx[0]]]
        for i in idx[1:]:
            if i - clusters[-1][-1] - 1 <= max_gap:
                clusters[-1].append(i)
            else:
                clusters.append([i])
        best = max(clusters, key=len)
        if g == 2 and len(best) < 4:
            continue
        return best[0], best[-1]
    return None


def get_highlights(pdf_path, page_nums, span_words):
    """Find span_words across ALL the chunk's pages.
    Returns [{"page": p, "rects": [...]}, ...], one entry per page it touches."""
    span_keys = [k for k in (_key(w) for w in span_words) if k]
    pages = sorted(set(page_nums))
    if len(span_keys) < 2 or not pages:
        return []

    doc = fitz.open(pdf_path)
    try:
        words, keys, sizes = [], [], {}
        for p in pages:
            if not (1 <= p <= len(doc)):
                continue
            page = doc[p - 1]
            sizes[p] = (page.rect.width, page.rect.height)
            for w in page.get_text("words"):
                k = _key(w[4])
                if k:
                    words.append((p, w))
                    keys.append(k)

        found = _find_span_in_keys(keys, span_keys)
        if not found:
            return []
        s, e = found

        per_page = {}   # page -> {(block, line): [x0, y0, x1, y1]}
        for p, w in words[s:e + 1]:
            x0, y0, x1, y1 = w[:4]
            lines = per_page.setdefault(p, {})
            key = (w[5], w[6])
            if key in lines:
                a = lines[key]
                lines[key] = [min(a[0], x0), min(a[1], y0), max(a[2], x1), max(a[3], y1)]
            else:
                lines[key] = [x0, y0, x1, y1]

        out = []
        for p in sorted(per_page):
            pw, ph = sizes[p]
            out.append({
                "page": p,
                "rects": [{"x0": a[0] / pw, "y0": a[1] / ph, "x1": a[2] / pw, "y1": a[3] / ph}
                          for a in per_page[p].values()],
            })
        return out
    finally:
        doc.close()


MIN_SPAN_WORDS = 8        # a span shorter than this is treated as "no real match"
FALLBACK_WORDS = 45       # about 4-5 lines of the chunk's start get highlighted


def _fallback_span(chunk_text):
    return chunk_text.split()[:FALLBACK_WORDS]


def build_citation_data(cited_sources, retrieved_docs, answer, page_offset=0):
    citation_data = []

    for cited in sorted(cited_sources, key=lambda x: int(x)):
        idx = int(cited) - 1
        if not (0 <= idx < len(retrieved_docs)):
            continue

        doc = retrieved_docs[idx]

        if doc.metadata.get("is_attachment"):
            citation_data.append({
                "id": cited,
                "page": doc.metadata.get("page", 1),
                "page_label": f"Attached file, p.{doc.metadata.get('page', 1)}",
                "book_page": None,
                "rects": [],
                "highlights": [],
                "snippet": clean_text(doc.page_content)[:700],
                "approx": True,
                "go_no": None,
                "go_date": None,
                "pdf_name": doc.metadata.get("file_name"),
                "pdf_url": None,            # nothing to open in the viewer
            })
            continue

        # Resolve the PDF from this machine's MEDIA_ROOT.
        # Chunk metadata may hold a Windows path from the machine that built the
        # vector store. ntpath.basename strips it correctly on Windows AND Linux
        # (os.path.basename would return the whole "C:\Users\..." string on Linux).
        raw_pdf_path = doc.metadata.get("Doc Name") or doc.metadata.get("source_pdf")
        source_pdf_name = ntpath.basename(raw_pdf_path) if raw_pdf_path else None
        source_pdf_path = (os.path.join(settings.MEDIA_ROOT, source_pdf_name)
                           if source_pdf_name else None)
        if source_pdf_path and not os.path.isfile(source_pdf_path):
            print(f"[citation {cited}] PDF not found on disk: {source_pdf_path}")
            source_pdf_path = None   # skips highlighting instead of crashing
        source_pdf_url = settings.MEDIA_URL + source_pdf_name if source_pdf_name else None

        chunk_pages_raw = doc.metadata.get("chunk_pages", "")
        chunk_pages = [
            int(p.strip()) for p in chunk_pages_raw.split(",") if p.strip().isdigit()
        ] if isinstance(chunk_pages_raw, str) else []

        chunk_book_pages_raw = doc.metadata.get("chunk_book_pages", "")
        book_page_map = {}
        if isinstance(chunk_book_pages_raw, str) and chunk_book_pages_raw:
            bp_values = chunk_book_pages_raw.split(",")
            for pdf_p, bp in zip(chunk_pages, bp_values):
                if bp.strip().isdigit():
                    book_page_map[pdf_p] = int(bp.strip())

        if not chunk_pages:
            old_page = doc.metadata.get("page")
            if isinstance(old_page, int):
                chunk_pages = [old_page]
        if not chunk_pages:
            continue

        verified_quote = doc.metadata.get("verified_evidence_quote")
        span_words = verified_quote.split() if verified_quote else get_cited_span(doc.page_content, answer, cited)
        approx = False

        highlights = []
        if source_pdf_path and len(span_words) >= MIN_SPAN_WORDS:
            highlights = get_highlights(source_pdf_path, chunk_pages, span_words)

        # Fallback: paraphrased answer, or the exact span could not be placed.
        # Highlight the WHOLE retrieved chunk (so it spans all its pages);
        # if that can't be placed, fall back to just its first few lines.
        if not highlights:
            approx = True
            if source_pdf_path:
                full_words = doc.page_content.split()
                highlights = get_highlights(source_pdf_path, chunk_pages, full_words)
                if not highlights:
                    span_words = _fallback_span(doc.page_content)
                    highlights = get_highlights(source_pdf_path, chunk_pages, span_words)

        if highlights:
            selected_page = highlights[0]["page"]
            selected_rects = highlights[0]["rects"]
        else:
            selected_page = chunk_pages[0]
            selected_rects = []
            print(f"[citation {cited}] no highlight even with fallback | pages={chunk_pages}")

        hl_pages = [h["page"] for h in highlights]
        if len(hl_pages) > 1:
            page_label = f"{hl_pages[0]}–{hl_pages[-1]}"
        else:
            page_label = str(selected_page)

        book_page = book_page_map.get(selected_page)
        if book_page is None:
            book_page = doc.metadata.get("book_page")
        if book_page is None:
            book_page = selected_page - page_offset

        go_no = _find_metadata_field(doc.metadata, _GO_NO_PATTERNS)
        go_date_raw = _find_metadata_field(doc.metadata, _GO_DATE_PATTERNS)

        citation_data.append({
            "id": cited,
            "page": selected_page,          # first highlighted page
            "page_label": page_label,       # e.g. "45–46"
            "book_page": book_page,
            "rects": selected_rects,        # kept for backward compatibility
            "highlights": highlights,       # one entry per page
            "snippet": (clean_text(doc.page_content)[:700] if approx
                        else make_snippet(doc.page_content, span_words)),
            "approx": approx,
            "go_no": go_no,
            "go_date": go_date_raw,
            "pdf_name": source_pdf_name,
            "pdf_url": source_pdf_url,
        })

    return citation_data


def renumber_citations(answer_text, retrieved_docs):
    """
    Renumbers citations in answer_text sequentially (1, 2, 3...) based on their
    order of appearance in the text, and updates citation_data so frontend cards
    and in-text links always appear in clean 1, 2, 3 order.
    """
    found = re.findall(r'\[(\d+)\]', answer_text)
    ordered_unique = []
    seen = set()
    for num in found:
        if num not in seen:
            seen.add(num)
            ordered_unique.append(num)

    valid_old_ids = [old_id for old_id in ordered_unique if 0 <= int(old_id) - 1 < len(retrieved_docs)]
    raw_citation_data = build_citation_data(valid_old_ids, retrieved_docs, answer_text)

    mapping = {old_id: str(i + 1) for i, old_id in enumerate(valid_old_ids)}

    def repl(m):
        old_id = m.group(1)
        return f"[{mapping.get(old_id, old_id)}]"

    renumbered_text = re.sub(r'\[(\d+)\]', repl, answer_text)

    for item in raw_citation_data:
        old_id = str(item["id"])
        if old_id in mapping:
            item["id"] = mapping[old_id]

    raw_citation_data.sort(key=lambda x: int(x["id"]) if str(x["id"]).isdigit() else 999)

    return renumbered_text, raw_citation_data
