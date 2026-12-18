import base64
import math
import pymupdf as fitz
from langchain_core.documents import Document
from langchain_core.messages import HumanMessage

from .rag_utils import get_llm, get_embeddings

MAX_UPLOAD_MB = 10
MAX_OCR_PAGES = 8            # cap on scanned PDF pages sent to multimodal OCR
CHUNK_CHARS = 1500
MAX_ATTACH_CHUNKS = 5        # chunks passed to the answer prompt
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MIME = {".png": "image/png", ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg", ".webp": "image/webp"}

OCR_PROMPT = (
    "Transcribe all text in this image exactly as written (English and Bengali). "
    "Keep tables as plain text rows. Output only the text. "
    "If there is no readable text, output one short line starting with 'IMAGE DESCRIPTION:'."
)


def _ocr(img_bytes: bytes, mime: str, tracker=None) -> str:
    b64 = base64.b64encode(img_bytes).decode()
    msg = HumanMessage(content=[
        {"type": "text", "text": OCR_PROMPT},
        {"type": "image_url", "image_url": f"data:{mime};base64,{b64}"},
    ])
    cfg = {"callbacks": [tracker]} if tracker else {}
    out = get_llm().invoke([msg], config=cfg)
    return out.content if isinstance(out.content, str) else str(out.content)


def _split(text: str, size=CHUNK_CHARS):
    parts, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > size and cur:
            parts.append(cur.strip())
            cur = ""
        cur += para + "\n"
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _cosine(a, b):
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _top_chunks(chunks, query, n):
    """Only used when the attachment is large: pick the n most relevant chunks."""
    emb = get_embeddings()
    q = emb.embed_query(query)
    vecs = emb.embed_documents([c.page_content for c in chunks])
    ranked = sorted(zip(chunks, vecs), key=lambda cv: _cosine(q, cv[1]), reverse=True)[:n]
    keep = {id(c) for c, _ in ranked}
    return [c for c in chunks if id(c) in keep]      # keep original order


def extract_attachment(uploaded_file, query, tracker=None):
    """Returns a list of Documents built from a PDF or image upload.
    Raises ValueError with a user-friendly message on bad input."""
    name = uploaded_file.name
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if uploaded_file.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError(f"Attachment is larger than {MAX_UPLOAD_MB} MB.")
    if ext != ".pdf" and ext not in IMAGE_EXTS:
        raise ValueError("Attach a PDF, PNG, JPG or WEBP file.")

    data = uploaded_file.read()
    pages = []                                        # (page_number, text)

    if ext == ".pdf":
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            ocr_used = 0
            for i, page in enumerate(doc, 1):
                text = page.get_text().strip()
                if len(text) < 30 and ocr_used < MAX_OCR_PAGES:   # scanned page
                    png = page.get_pixmap(dpi=150).tobytes("png")
                    text = _ocr(png, "image/png", tracker)
                    ocr_used += 1
                if text:
                    pages.append((i, text))
        finally:
            doc.close()
    else:
        text = _ocr(data, MIME[ext], tracker)
        if text.strip():
            pages.append((1, text))

    if not pages:
        raise ValueError("No readable text found in the attachment.")

    chunks = []
    for pno, text in pages:
        for part in _split(text):
            chunks.append(Document(
                page_content=part,
                metadata={
                    "is_attachment": True,
                    "file_name": name,
                    "page": pno,
                    "title": f"User-attached file: {name}",
                    "source_pdf": f"Attached: {name}",
                },
            ))

    if len(chunks) > MAX_ATTACH_CHUNKS:
        chunks = _top_chunks(chunks, query, MAX_ATTACH_CHUNKS)
    return chunks
