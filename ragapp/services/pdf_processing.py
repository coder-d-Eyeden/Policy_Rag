import os
import time

from pypdf import PdfReader
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_openai import OpenAIEmbeddings


CHUNK_SIZE = 5_000
OVERLAP = 200
EMBED_MODEL = "text-embedding-3-small"

EMBED_TOKENS_PER_MIN = int(os.getenv("EMBED_TOKENS_PER_MIN", "25000"))
EMBED_BATCH_SIZE = 10
EMBED_MAX_RETRIES = 6

INCOMPLETE_MARKER = ".incomplete"


def get_embeddings():
    """Single place that creates the embeddings object (used by the app,
    the build scripts and the eval script)."""
    return OpenAIEmbeddings(
        model=EMBED_MODEL,
        openai_api_key=os.getenv("OPENAI_API_KEY"),
    )


# ---------------------------------------------------------------------
# Resumable, rate-limited vectorstore building
# ---------------------------------------------------------------------
def _add_with_retry(vs, docs, ids):
    for attempt in range(1, EMBED_MAX_RETRIES + 1):
        try:
            vs.add_documents(docs, ids=ids)
            return
        except Exception as e:
            msg = str(e)
            low = msg.lower().replace("_", "").replace(" ", "")
            is_rate_limit = "429" in msg or "resourceexhausted" in low or "quota" in low
            if not is_rate_limit:
                raise
            if "perday" in low:
                raise RuntimeError(
                    "Daily embedding quota reached. Progress is saved - run the "
                    "build again later (e.g. tomorrow) and it will resume."
                ) from e
            if attempt == EMBED_MAX_RETRIES:
                raise
            print(f"    rate limited (attempt {attempt}/{EMBED_MAX_RETRIES}) - waiting 60s...")
            time.sleep(60)


def _add_in_batches(vs, documents, ids):
    """Embeds only the chunks that are not stored yet, so an interrupted
    build can be resumed by simply running it again."""
    existing = set(vs.get(include=[])["ids"])
    todo = [(d, i) for d, i in zip(documents, ids) if i not in existing]
    total = len(documents)
    done = total - len(todo)
    if done:
        print(f"  resuming: {done}/{total} chunks already embedded")

    for start in range(0, len(todo), EMBED_BATCH_SIZE):
        batch = todo[start:start + EMBED_BATCH_SIZE]
        docs = [d for d, _ in batch]
        batch_ids = [i for _, i in batch]

        _add_with_retry(vs, docs, batch_ids)

        done += len(batch)
        print(f"  embedded {done}/{total}")

        if done < total:
            est_tokens = sum(len(d.page_content) for d in docs) // 3
            time.sleep(est_tokens / EMBED_TOKENS_PER_MIN * 60)


def _build_store(documents, persist_dir: str):
    os.makedirs(persist_dir, exist_ok=True)
    marker = os.path.join(persist_dir, INCOMPLETE_MARKER)
    open(marker, "w").close()

    prefix = os.path.basename(os.path.normpath(persist_dir))
    ids = [f"{prefix}-{i}" for i in range(len(documents))]

    vs = Chroma(persist_directory=persist_dir, embedding_function=get_embeddings())
    _add_in_batches(vs, documents, ids)

    os.remove(marker)
    return vs


# ---------------------------------------------------------------------
# PDF extraction and chunking
# ---------------------------------------------------------------------
def extract_pages(pdf_path: str):
    reader = PdfReader(pdf_path)
    docs = []
    for i, page in enumerate(reader.pages):
        txt = page.extract_text()
        if txt:
            docs.append({"text": txt, "page": i + 1})
    return docs


def chunk_documents(docs):
    chunks = []
    for doc in docs:
        txt = doc["text"]
        start = 0
        while start < len(txt):
            end = start + CHUNK_SIZE
            chunks.append({"text": txt[start:end], "page no": doc["page"]})
            start += CHUNK_SIZE - OVERLAP
    return chunks


def build_vectorstore(chunks, persist_dir: str):
    documents = [
        Document(
            page_content=c["text"],
            metadata={"title": "Uploaded PDF", "page": c["page no"]},
        )
        for c in chunks
    ]
    return _build_store(documents, persist_dir)


def chunk_documents_new(output):
    chunks = []
    chunk_size = 6000
    overlap = 500

    for item in output:
        txt = item["Content"]
        metadata = item["Meta_data"].copy()
        page_contents = item.get("Page_contents", [])

        start = 0
        chunk_no = 1

        while start < len(txt):
            end = start + chunk_size
            chunk = txt[start:end].strip()

            if chunk:
                chunk_metadata = metadata.copy()
                chunk_metadata["chunk"] = chunk_no

                chunk_pages = []
                chunk_book_pages = []
                current_position = 0

                for page_data in page_contents:
                    page_text = page_data["text"]
                    page_start = current_position
                    page_end = current_position + len(page_text)

                    if page_end > start and page_start < end:
                        chunk_pages.append(page_data["pdf_page"])
                        chunk_book_pages.append(page_data.get("book_page"))

                    current_position = page_end + 1

                chunk_metadata["chunk_pages"] = ",".join(str(p) for p in chunk_pages)
                chunk_metadata["chunk_book_pages"] = ",".join(
                    "" if bp is None else str(bp) for bp in chunk_book_pages
                )

                chunks.append({"text": chunk, "metadata": chunk_metadata})

            start += chunk_size - overlap
            chunk_no += 1

    return chunks


def build_vectorstore_new(chunks, persist_dir: str):
    documents = [
        Document(page_content=c["text"], metadata=c["metadata"])
        for c in chunks
    ]
    return _build_store(documents, persist_dir)
