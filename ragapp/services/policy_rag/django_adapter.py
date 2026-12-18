"""Opt-in adapter retaining the project's Document/citation-viewer contract."""
from functools import lru_cache
from pathlib import Path
from django.conf import settings
from langchain_core.documents import Document
from .retriever import Retriever
from .generator import Generator
from .pipeline import PolicyPipeline

SUPPORTED={"compendium_vol_I.pdf","compendium_vol_II.pdf","compendium_vol_III.pdf"}

@lru_cache(maxsize=2)
def _retriever(path, mtime_ns):
    return Retriever(path)

def run_policy_v2(query,pdf_names,tracker=None,k=5):
    # Import legacy LLM adapter only here; independent modules need no Django or LangChain.
    from ..rag_utils import get_llm, _cfg
    files=set(pdf_names)
    if not files or files-SUPPORTED:
        raise ValueError("Policy RAG v2 requires a selection of the three original compendia.")
    index=Path(settings.BASE_DIR)/"policy_index"/"chunks.jsonl"
    if not index.is_file():
        raise FileNotFoundError("Build the v2 index: python -m ragapp.services.policy_rag.indexer")
    def backend(system,user):
        response=get_llm().invoke([("system",system),("human",user)],config=_cfg(tracker))
        return response.content
    pipe=PolicyPipeline(_retriever(str(index),index.stat().st_mtime_ns),Generator(backend))
    result=pipe.run(query,k=k,files=files)
    quotes={}
    for claim in result["claims"]:
        for e in claim["evidence"]:
            quotes.setdefault(e["source_id"],e["quote"])
    docs=[]
    for source in result["sources"]:
        # Index-aligned list: existing renumber_citations translates [n] to a PDF card.
        metadata={"source_pdf":source["file"],"title":source["title"],
                  "page":source["pdf_page"],"chunk_pages":str(source["pdf_page"]),
                  "chunk_book_pages":str(source["printed_page"]),
                  "book_page":source["printed_page"],"G.O. No":source["go_no"],
                  "branch_code":source["branch_code"],
                  "verified_evidence_quote":quotes.get(source["source_id"],"")}
        if not source["metadata_note"]: metadata["Date"]=source["go_date"]
        docs.append(Document(page_content=source["text"],metadata=metadata))
    return {"en_full":result["answer"],"bn_full":result["answer"]},docs
