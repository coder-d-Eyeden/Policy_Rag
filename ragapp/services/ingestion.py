import json
import os
import shutil
from functools import lru_cache

import pymupdf as fitz
from django.conf import settings

from .government_orders import save_government_orders
from .pdf_processing import build_vectorstore_new, chunk_documents_new, get_embeddings

# PDFs that must never be deletable (pre-loaded compendiums).
PROTECTED_PDFS = (
    "compendium_vol_I.pdf",
    "compendium_vol_II.pdf",
    "compendium_vol_III.pdf",
)

# Pre-loaded compendium paths (used by management commands and evaluation scripts).
pdf_path1 = os.path.join(settings.BASE_DIR, "others", "documents", "compendium_vol_I.pdf")
pdf_path2 = os.path.join(settings.BASE_DIR, "others", "documents", "compendium_vol_II.pdf")
pdf_path3 = os.path.join(settings.BASE_DIR, "others", "documents", "compendium_vol_III.pdf")

# Persistent queue of vectorstore folders we could not delete during a
# request (Windows/Chroma file lock). Swept on every index() load.
PENDING_FILE = os.path.join(settings.BASE_DIR, "vectorstores", ".pending_deletions.json")


def _load_pending():
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_pending(paths):
    try:
        os.makedirs(os.path.dirname(PENDING_FILE), exist_ok=True)
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(paths, f)
    except Exception as e:
        print(f"[pending] save failed: {e}")


def _sweep_pending():
    """Called on every index() load. Tries to delete folders queued during
    a previous request. After a runserver restart the Chroma mmap is gone,
    so rmtree succeeds."""
    pending = _load_pending()
    if not pending:
        return
    still = []
    for p in pending:
        if not os.path.isdir(p):
            continue
        try:
            shutil.rmtree(p)
            print(f"[pending] swept {p}")
        except Exception as e:
            print(f"[pending] still locked: {p} ({e})")
            still.append(p)
    if not still:
        try:
            os.remove(PENDING_FILE)
        except Exception:
            pass
    else:
        _save_pending(still)


@lru_cache(maxsize=1)
def _get_embeddings():
    return get_embeddings()


@lru_cache(maxsize=8)
def _get_vectorstore(vs_dir):
    from langchain_chroma import Chroma
    if not os.path.isdir(vs_dir):
        raise FileNotFoundError(f"vectorstore not found: {vs_dir}")
    return Chroma(persist_directory=vs_dir, embedding_function=_get_embeddings())


def _list_pdf_files():
    """PDFs available in MEDIA_ROOT, for the sidebar."""
    if not os.path.isdir(settings.MEDIA_ROOT):
        return []
    return sorted(
        f for f in os.listdir(settings.MEDIA_ROOT)
        if f.lower().endswith(".pdf")
    )


def get_vs_dir(pdf_path, base_dir=None):
    """
    Mirrors process_pdf's naming convention: a PDF at
    BASE_DIR/others/documents/report.pdf gets its vectorstore at
    BASE_DIR/vectorstores/vs_others/documents/report.pdf
    """
    base_dir = base_dir or settings.BASE_DIR
    rel_path = os.path.relpath(pdf_path, base_dir)
    parts = rel_path.split(os.sep)
    parts[0] = f'vs_{parts[0]}'          # only the top-level folder gets the vs_ prefix
    return os.path.join(base_dir, 'vectorstores', *parts)


def extract_pdf_content_simple(pdf_path):
    """Plain page-by-page extraction, no table parsing. Returns the same
    `output` shape as `extract_pdf_content` so `chunk_documents_new()`
    works unchanged — just one entry for the whole PDF."""
    doc = fitz.open(pdf_path)
    try:
        page_contents = []
        for i, page in enumerate(doc):
            text = page.get_text()
            if text and text.strip():
                page_contents.append({
                    "pdf_page_index": i,
                    "pdf_page": i + 1,
                    "book_page": None,
                    "text": text,
                })
    finally:
        doc.close()

    if not page_contents:
        return []

    content = "\n".join(p["text"] for p in page_contents)
    return [{
        "Content": content,
        "Meta_data": {
            "Doc Name": pdf_path,
            "new_id": 1,
            "pdf_pages": [p["pdf_page"] for p in page_contents],
        },
        "Page_contents": page_contents,
    }]


def extract_pdf_content(
    pdf_path,
    table_start_page,
    table_end_page,
    starting_page
):
    doc = fitz.open(pdf_path)

    extracted_dict = []
    j = 1

    # Extract tables
    for page_num in range(table_start_page, table_end_page + 1):
        page = doc[page_num]

        tables = page.find_tables()

        for table in tables.tables:
            data = table.extract()

            if not data:
                continue

            heading = data[0]
            rows = data[1:]

            for row in rows:
                row_dict = {}

                for i in range(len(heading)):
                    row_dict["Doc Name"] = pdf_path
                    row_dict["new_id"] = j
                    row_dict[heading[i]] = row[i]

                extracted_dict.append(row_dict)
                j += 1

    # Convert table Page No. into actual PDF page indices
    list_page = []

    for item in extracted_dict:
        page_no = str(item.get("Page No.", "")).strip()

        pages = page_no.split("-")

        book_pages = [
            int(x.strip())
            for x in pages
            if x.strip().isdigit()
        ]

        pdf_page_indices = [
            starting_page + book_page - 1
            for book_page in book_pages
        ]

        list_page.append(pdf_page_indices)

        # Store explicit page information
        item["book_page"] = book_pages[0] if book_pages else None
        item["pdf_page_index"] = (
            pdf_page_indices[0]
            if pdf_page_indices
            else None
        )

        # Store all book pages for this Government Order
        item["book_pages"] = book_pages

    # Extract content page-by-page
    output = []

    for i in range(len(list_page)):

        if not list_page[i]:
            continue

        # Get book pages belonging to THIS Government Order
        current_book_pages = extracted_dict[i].get(
            "book_pages",
            []
        )
        start_book_page = current_book_pages[0] if current_book_pages else None

        if len(list_page[i]) == 1:
            start_page = end_page = list_page[i][0]
        else:
            start_page = list_page[i][0]
            end_page = list_page[i][1]

        page_contents = []

        for page_index in range(start_page, end_page + 1):

            if 0 <= page_index < len(doc):

                page_text = doc[page_index].get_text()

                page_position = page_index - start_page

                if start_book_page is not None:
                    current_book_page = start_book_page + page_position
                else:
                    current_book_page = None

                page_contents.append({
                    "pdf_page_index": page_index,
                    "pdf_page": page_index + 1,
                    "book_page": current_book_page,
                    "text": page_text
                })

        content = "\n".join(
            page["text"]
            for page in page_contents
        )

        metadata = extracted_dict[i].copy()

        metadata["pdf_pages"] = [
            page["pdf_page"]
            for page in page_contents
        ]

        output.append({
            "Content": content,
            "Meta_data": metadata,
            "Page_contents": page_contents
        })

    doc.close()

    return output


def process_pdf(pdf_path, table_start_page, table_end_page, starting_page):
    output = extract_pdf_content(pdf_path, table_start_page, table_end_page, starting_page)
    save_government_orders(output, os.path.basename(pdf_path))

    vs_dir = get_vs_dir(pdf_path)
    if not os.path.isdir(vs_dir):
        chunks = chunk_documents_new(output)
        os.makedirs(vs_dir, exist_ok=True)
        build_vectorstore_new(chunks, persist_dir=vs_dir)
    print(f"Processed PDF '{pdf_path}' and populated repository.")
