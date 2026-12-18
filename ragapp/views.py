import gc
import os
import shutil
import stat
import time

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import models
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from ragapp.models import GovernmentOrder
from ragapp.services.attachments import extract_attachment
from ragapp.services.citation import renumber_citations
from ragapp.services.formatting import format_answer_html
from ragapp.services.government_orders import save_government_orders
from ragapp.services.ingestion import (
    PROTECTED_PDFS,
    _get_vectorstore,
    _list_pdf_files,
    _load_pending,
    _save_pending,
    _sweep_pending,
    extract_pdf_content,
    extract_pdf_content_simple,
    get_vs_dir,
)
from ragapp.services.pdf_processing import (
    build_vectorstore_new,
    chunk_documents_new,
)
from ragapp.services.rag_utils import (
    TokenUsageTracker,
    _print_token_summary,
    adaptive_query_with_citations,
    get_compact_variant,
    translate_to_bengali,
)

NO_INFO_MARKER = "does not contain sufficient information"


@require_POST
def upload_pdf(request):
    if os.getenv("ALLOW_UPLOADS") != "True":
        messages.error(request, "Uploads are disabled on this deployment.")
        return redirect("index")

    file = request.FILES.get("pdf_file")
    if not file:
        messages.error(request, "No file selected.")
        return redirect("index")
    if not file.name.lower().endswith(".pdf"):
        messages.error(request, "Only PDF files are accepted.")
        return redirect("index")

    try:
        table_start_page = int(request.POST.get("table_start_page"))
        table_end_page = int(request.POST.get("table_end_page"))
        starting_page = int(request.POST.get("starting_page"))
    except (TypeError, ValueError):
        messages.error(request, "Table start/end page and content start page must be numbers.")
        return redirect("index")

    os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
    pdf_name = file.name
    pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
    vs_dir = get_vs_dir(pdf_path)
    vs_existed = os.path.isdir(vs_dir)

    try:
        if not os.path.isfile(pdf_path):
            with open(pdf_path, "wb+") as dest:
                for chunk in file.chunks():
                    dest.write(chunk)

        output = extract_pdf_content(pdf_path, table_start_page, table_end_page, starting_page)
        save_government_orders(output, pdf_name)

        if not os.path.isdir(vs_dir) or os.path.exists(os.path.join(vs_dir, ".incomplete")):
            chunks = chunk_documents_new(output)
            os.makedirs(vs_dir, exist_ok=True)
            build_vectorstore_new(chunks, persist_dir=vs_dir)
            messages.success(request, f"'{pdf_name}' was added to the knowledge base.")
        else:
            messages.info(request, f"'{pdf_name}' is already in the knowledge base.")
    except Exception as e:
        if not vs_existed:
            shutil.rmtree(vs_dir, ignore_errors=True)
        messages.error(request, f"Could not process the file: {e}")
        return redirect("index")

    # add it to the current selection and show it in the viewer
    selected = request.session.get("pdf_names", [])
    if pdf_name not in selected:
        selected.append(pdf_name)
    request.session["pdf_names"] = selected
    request.session["active_pdf_name"] = pdf_name
    request.session.modified = True
    return redirect("index")


# ---------------------------------------------------------------------
# Simple upload: no index table, no page numbers, no repository.
# Just extract text page-by-page, chunk, embed. Made for arbitrary PDFs.
# ---------------------------------------------------------------------
@require_POST
def upload_pdf_simple(request):
    if os.getenv("ALLOW_UPLOADS") != "True":
        messages.error(request, "Uploads are disabled on this deployment.")
        return redirect("index")

    file = request.FILES.get("pdf_file")
    if not file:
        messages.error(request, "No file selected.")
        return redirect("index")
    if not file.name.lower().endswith(".pdf"):
        messages.error(request, "Only PDF files are accepted.")
        return redirect("index")

    os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
    pdf_name = file.name
    pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
    vs_dir = get_vs_dir(pdf_path)
    vs_existed = os.path.isdir(vs_dir)

    try:
        if not os.path.isfile(pdf_path):
            with open(pdf_path, "wb+") as dest:
                for chunk in file.chunks():
                    dest.write(chunk)

        if not os.path.isdir(vs_dir) or os.path.exists(os.path.join(vs_dir, ".incomplete")):
            output = extract_pdf_content_simple(pdf_path)
            if not output:
                messages.error(request, "No extractable text found in this PDF.")
                return redirect("index")

            chunks = chunk_documents_new(output)
            os.makedirs(vs_dir, exist_ok=True)
            build_vectorstore_new(chunks, persist_dir=vs_dir)
            messages.success(request, f"'{pdf_name}' added to the knowledge base.")
        else:
            messages.info(request, f"'{pdf_name}' is already in the knowledge base.")
    except Exception as e:
        if not vs_existed:
            shutil.rmtree(vs_dir, ignore_errors=True)
        messages.error(request, f"Could not process the file: {e}")
        return redirect("index")

    selected = request.session.get("pdf_names", [])
    if pdf_name not in selected:
        selected.append(pdf_name)
    request.session["pdf_names"] = selected
    request.session["active_pdf_name"] = pdf_name
    request.session.modified = True
    return redirect("index")


# ---------------------------------------------------------------------
# Delete a PDF: file on disk + vectorstore + repository rows + session.
# Protected PDFs (PROTECTED_PDFS) are refused.
# ---------------------------------------------------------------------
@require_POST
def delete_pdf(request, pdf_name):
    if os.getenv("ALLOW_UPLOADS") != "True":
        messages.error(request, "Deletion is disabled on this deployment.")
        return redirect("index")

    if pdf_name in PROTECTED_PDFS:
        messages.error(request, f"'{pdf_name}' is a pre-loaded document and cannot be deleted.")
        return redirect("index")

    pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
    vs_dir = get_vs_dir(pdf_path)

    real_root = os.path.realpath(settings.MEDIA_ROOT)
    real_pdf = os.path.realpath(pdf_path)
    if not real_pdf.startswith(real_root + os.sep) or not os.path.isfile(real_pdf):
        messages.error(request, f"PDF '{pdf_name}' not found.")
        return redirect("index")

    print(f"[delete] pdf   = {real_pdf}")
    print(f"[delete] vs    = {vs_dir}   exists = {os.path.isdir(vs_dir)}")

    # --- 1) best-effort release of the Chroma client ---
    if os.path.isdir(vs_dir):
        try:
            vs = _get_vectorstore(vs_dir)
            client = getattr(vs, "_client", None)
            system = getattr(client, "_system", None) if client else None
            if system is not None and hasattr(system, "stop"):
                try:
                    system.stop()
                    print("[delete] client stopped")
                except Exception as e:
                    print(f"[delete] client stop warning: {e}")
            try:
                vs.delete_collection()
                print("[delete] collection deleted")
            except Exception as e:
                print(f"[delete] delete_collection warning: {e}")
        except Exception as e:
            print(f"[delete] open-for-delete warning: {e}")

    try:
        _get_vectorstore.cache_clear()
    except Exception:
        pass
    gc.collect()
    time.sleep(0.3)

    # --- 2) try to remove the folder now; queue it if locked ---
    vs_removed = not os.path.isdir(vs_dir)
    if not vs_removed:
        def _onerror(func, path, exc_info):
            try:
                os.chmod(path, stat.S_IWRITE)
                func(path)
            except Exception:
                pass

        try:
            shutil.rmtree(vs_dir, onerror=_onerror)
        except Exception as e:
            print(f"[delete] rmtree warning: {e}")

        vs_removed = not os.path.isdir(vs_dir)

        if not vs_removed:
            try:
                pending = _load_pending()
                if vs_dir not in pending:
                    pending.append(vs_dir)
                    _save_pending(pending)
                print(f"[delete] queued for next sweep: {vs_dir}")
            except Exception as e:
                print(f"[delete] queue failed: {e}")

    # --- 3) opportunistic sweep of any older queued folders ---
    _sweep_pending()

    # --- 4) repository rows ---
    try:
        GovernmentOrder.objects.filter(source_pdf=pdf_name).delete()
    except Exception as e:
        print(f"[delete] repository warning: {e}")

    # --- 5) PDF file ---
    pdf_error = None
    for attempt in range(6):
        try:
            os.remove(real_pdf)
            pdf_error = None
            break
        except Exception as e:
            pdf_error = e
            gc.collect()
            time.sleep(0.4 * (attempt + 1))
    if pdf_error:
        print(f"[delete] PDF remove failed after retries: {pdf_error}")

    # --- 6) session cleanup ---
    selected = request.session.get("pdf_names", [])
    if pdf_name in selected:
        selected.remove(pdf_name)
    request.session["pdf_names"] = selected

    if request.session.get("active_pdf_name") == pdf_name:
        request.session["active_pdf_name"] = selected[0] if selected else None

    request.session.pop("jump_page", None)
    request.session.modified = True

    # --- 7) status message ---
    if pdf_error:
        messages.warning(
            request,
            f"'{pdf_name}' removed from the index, but the PDF file is still "
            f"open elsewhere (close the PDF tab and retry to free the disk).",
        )
    elif not vs_removed:
        messages.success(
            request,
            f"'{pdf_name}' deleted. Its vectorstore folder will be cleaned "
            f"up on the next server restart (Windows file lock).",
        )
    else:
        messages.success(request, f"'{pdf_name}' deleted.")
    return redirect("index")


def _last_query_cache_key(request):
    """Builds a cache key tied to this user's session, so each browser
    session's last answer is cached independently."""
    if not request.session.session_key:
        request.session.save()  # ensures a session_key exists to key off of
    return f"last_query_{request.session.session_key}"


def _ensure_default_selection(request):
    """First visit: select every PDF that has a vectorstore, so the chat works immediately."""
    if "pdf_names" not in request.session:
        ready = [
            f for f in _list_pdf_files()
            if os.path.isdir(get_vs_dir(os.path.join(settings.MEDIA_ROOT, f)))
        ]
        request.session["pdf_names"] = ready
        request.session["active_pdf_name"] = ready[0] if ready else None
        request.session.modified = True


def index(request):
    _sweep_pending()                # clean up any folders queued for deletion
    _ensure_default_selection(request)
    pdf_files = _list_pdf_files()
    context = {
        "vectorstore_ready": bool(pdf_files),
        "selected_pdf_names": request.session.get("pdf_names", []),
        "active_pdf_name": request.session.get("active_pdf_name"),
        "pdf_url": settings.MEDIA_URL + request.session["active_pdf_name"]
                   if request.session.get("active_pdf_name") else None,
        "jump_page": request.session.pop("jump_page", None),
        "pdf_files": pdf_files,
        "deletable_pdf_names": [f for f in pdf_files if f not in PROTECTED_PDFS],
        "media_url": settings.MEDIA_URL,
    }
    return render(request, "ragapp/index.html", context)


def query(request):
    if request.method != "POST":
        return redirect("index")

    query_text = request.POST.get("query", "").strip()
    if not query_text:
        messages.error(request, "Please enter a query.")
        return redirect("index")

    tracker = TokenUsageTracker()
    extra_docs = []
    attachment = request.FILES.get("attachment")
    if attachment and os.getenv("POLICY_RAG_V2", "").lower() in ("1", "true", "yes"):
        messages.error(request, "Policy RAG v2 currently supports the original compendia only. Remove the attachment or disable v2.")
        return redirect("index")
    if attachment:
        try:
            extra_docs = extract_attachment(attachment, query_text, tracker=tracker)
        except ValueError as e:
            messages.error(request, str(e))
            return redirect("index")
        except Exception as e:
            print(f"[attachment] failed: {e}")
            messages.error(request, "Could not read the attachment. Please try another file.")
            return redirect("index")

    pdf_names = request.session.get("pdf_names", [])
    if not pdf_names and not extra_docs:
        messages.error(request, "Select at least one PDF or attach a file first.")
        return redirect("index")

    try:
        if os.getenv("POLICY_RAG_V2", "").lower() in ("1", "true", "yes"):
            from ragapp.services.policy_rag.django_adapter import run_policy_v2
            variants, retrieved_docs = run_policy_v2(query_text, pdf_names, tracker=tracker)
        else:
            vectorstores = []
            for pdf_name in pdf_names:
                pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
                vectorstores.append(_get_vectorstore(get_vs_dir(pdf_path)))
            variants, retrieved_docs = adaptive_query_with_citations(
                query_text, vectorstores, skip_translation=True,
                store_names=pdf_names, extra_docs=extra_docs, tracker=tracker,
            )
    except Exception as e:
        print(f"[query] failed: {e}")
        messages.error(request, "The service is busy right now. Please try again in a minute.")
        return redirect("index")

    en_full, citation_data = renumber_citations(variants["en_full"], retrieved_docs)
    unverified_sources = []

    answer_variants_html = {
        "en_full": format_answer_html(en_full, citation_data),
    }

    # "No information" answers don't need translating, so reuse the English text.
    bn_initial = en_full if NO_INFO_MARKER in en_full.lower() else None

    cache.set(
        _last_query_cache_key(request),
        {"en_full": en_full, "bn_full": bn_initial, "citation_data": citation_data},
        timeout=1800,
    )

    all_files = _list_pdf_files()
    context = {
        "vectorstore_ready": True,
        "selected_pdf_names": pdf_names,
        "active_pdf_name": request.session.get("active_pdf_name"),
        "pdf_url": settings.MEDIA_URL + request.session["active_pdf_name"]
                   if request.session.get("active_pdf_name") else None,
        "media_url": settings.MEDIA_URL,
        "pdf_urls": {name: settings.MEDIA_URL + name for name in pdf_names},
        "pdf_files": all_files,
        "deletable_pdf_names": [f for f in all_files if f not in PROTECTED_PDFS],
        "jump_page": None,
        "answer_variants": answer_variants_html,
        "query": query_text,
        "citation_data": citation_data,
        "unverified_sources": unverified_sources,
    }
    return render(request, "ragapp/index.html", context)


def _get_or_create_bengali(request, cached):
    """Translate to Bengali on first use, then store it in the cache so
    later requests (language toggle, compact-bn) reuse it."""
    if not cached.get("bn_full"):
        tracker = TokenUsageTracker()
        cached["bn_full"] = translate_to_bengali(cached["en_full"], tracker=tracker)
        print("[tokens] Bengali translation (on demand):")
        _print_token_summary(tracker)
        cache.set(_last_query_cache_key(request), cached, timeout=1800)
    return cached["bn_full"]


def get_bengali(request):
    """Returns the full Bengali answer as HTML (translating if needed)."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    cached = cache.get(_last_query_cache_key(request))
    if not cached:
        return JsonResponse({"error": "no active answer — ask a question first"}, status=400)

    try:
        bn_full = _get_or_create_bengali(request, cached)
    except Exception as e:
        return JsonResponse({"error": f"Translation failed: {e}"}, status=500)

    return JsonResponse({"html": format_answer_html(bn_full, cached["citation_data"])})


def get_compact(request):
    lang = request.POST.get("lang")
    if lang not in ("en", "bn"):
        return JsonResponse({"error": "invalid lang"}, status=400)

    cached = cache.get(_last_query_cache_key(request))
    if not cached:
        return JsonResponse({"error": "no active answer — ask a question first"}, status=400)

    if lang == "bn":
        try:
            _get_or_create_bengali(request, cached)  # compact-bn needs the Bengali full text
        except Exception as e:
            return JsonResponse({"error": f"Translation failed: {e}"}, status=500)

    tracker = TokenUsageTracker()
    compact_text = get_compact_variant(
        lang, cached["en_full"], cached.get("bn_full") or "", tracker=tracker
    )
    print(f"[tokens] Compact ({lang}) (on demand):")
    _print_token_summary(tracker)
    compact_html = format_answer_html(compact_text, cached["citation_data"])

    return JsonResponse({"html": compact_html})


def reset(request):
    for key in ["pdf_names", "active_pdf_name", "jump_page"]:
        request.session.pop(key, None)
    messages.info(request, "Ready for a new PDF upload.")
    return redirect("index")


def select_pdf(request, pdf_name):
    """Adds pdf_name to the current multi-selection (if not already there)
    and makes it the active preview — used by the repository's 'View'
    links, which should add that PDF to whatever's selected and jump to
    its page, not wipe out the rest of the selection."""
    pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
    if not os.path.isfile(pdf_path):
        messages.error(request, f"PDF '{pdf_name}' not found.")
        return redirect("index")
    vs_dir = get_vs_dir(pdf_path)
    if not os.path.isdir(vs_dir):
        messages.error(request, f"No embeddings found for '{pdf_name}' — re‑upload it with the table/content page numbers.")
        return redirect("index")

    selected = request.session.get("pdf_names", [])
    if pdf_name not in selected:
        selected.append(pdf_name)
    request.session["pdf_names"] = selected
    request.session["active_pdf_name"] = pdf_name  # which one shows in the viewer
    request.session.modified = True

    jump_page = request.GET.get("page")
    if jump_page and jump_page.isdigit():
        request.session["jump_page"] = int(jump_page)
    else:
        request.session.pop("jump_page", None)

    messages.success(request, f"'{pdf_name}' added to selection.")
    return redirect("index")


def select_pdfs(request):
    """Bulk multi-select: replaces the entire selection from a checkbox
    form submit. Skips (and warns about) any checked PDF without a
    built vectorstore rather than failing the whole request."""
    if request.method != "POST":
        return redirect("index")

    chosen = request.POST.getlist("pdfs")
    valid = []
    for pdf_name in chosen:
        pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
        vs_dir = get_vs_dir(pdf_path)
        if os.path.isfile(pdf_path) and os.path.isdir(vs_dir):
            valid.append(pdf_name)
        else:
            messages.warning(request, f"Skipped '{pdf_name}' — no embeddings found.")

    request.session["pdf_names"] = valid
    if valid and request.session.get("active_pdf_name") not in valid:
        request.session["active_pdf_name"] = valid[0]
    elif not valid:
        request.session.pop("active_pdf_name", None)
    request.session.modified = True

    return redirect("index")


def deselect_pdf(request, pdf_name):
    """Removes one PDF from the current multi-selection."""
    selected = request.session.get("pdf_names", [])
    if pdf_name in selected:
        selected.remove(pdf_name)
    request.session["pdf_names"] = selected
    if request.session.get("active_pdf_name") == pdf_name:
        request.session["active_pdf_name"] = selected[0] if selected else None
    request.session.modified = True
    return redirect("index")


def repository(request):
    orders = GovernmentOrder.objects.all()

    category = request.GET.get("category", "")
    year = request.GET.get("year", "")
    source_pdf = request.GET.get("source_pdf", "")
    q = request.GET.get("q", "").strip()

    if category:
        orders = orders.filter(category=category)
    if year:
        orders = orders.filter(year=year)
    if source_pdf:
        orders = orders.filter(source_pdf=source_pdf)
    if q:
        orders = orders.filter(
            models.Q(subject__icontains=q) |
            models.Q(order_number__icontains=q) |
            models.Q(full_text__icontains=q)
        )

    categories = GovernmentOrder.objects.values_list("category", flat=True).distinct().order_by("category")
    years = GovernmentOrder.objects.exclude(year=None).values_list("year", flat=True).distinct().order_by("-year")
    source_pdfs = GovernmentOrder.objects.values_list("source_pdf", flat=True).distinct().order_by("source_pdf")

    paginator = Paginator(orders, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(request, "ragapp/repository.html", {
        "page_obj": page_obj,
        "categories": categories,
        "years": years,
        "source_pdfs": source_pdfs,
        "selected_category": category,
        "selected_year": year,
        "selected_source_pdf": source_pdf,
        "q": q,
    })
