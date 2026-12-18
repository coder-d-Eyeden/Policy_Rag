"""
evaluate_ragas.py

Usage:
    python evaluate_ragas.py --dataset eval_questions.json --pdf compendium_vol_I.pdf

Scores every question in the dataset against your live RAG pipeline using
Ragas's Faithfulness and AnswerCorrectness metrics.

- Results are written incrementally as JSONL (one line per question,
  flushed immediately) so a mid-run crash (e.g. free-tier quota exhausted)
  only loses the current in-flight question, not everything scored so far.
- Re-running with the same --dataset/--pdf automatically skips questions
  already present in the output file (resume support).
- Transient errors (rate limits) are retried with backoff before giving up.
- Questions the system REFUSES to answer (detected from its own output,
  not from any manual label) are excluded from Faithfulness/AnswerCorrectness
  scoring, since those metrics are meaningless against a refusal sentence.
  No "should_answer" field or manual dataset labeling required.

Uses ragas's LangchainLLMWrapper/LangchainEmbeddingsWrapper pattern (not
llm_factory) to avoid the instructor<->google-genai SDK compatibility
issues that pattern currently has — this wraps langchain_google_genai's
ChatGoogleGenerativeAI directly, the same library your Django app uses.

Dataset format (JSON array):
[
  {
    "question_id": "Q92",
    "question": "How will the pay of an employee ... be fixed?",
    "answer": "In such cases two increments will be available only when ..."
  },
  ...
]
"answer" is the ground-truth/reference answer used only for
AnswerCorrectness — it is NOT what the model generates.
"""

import os
import json
import argparse
import asyncio
import re
import time

# --- Django setup, so we can import rag_utils / ragapp.views ---------------
import django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rag_ui.settings")  # adjust if your settings module path differs
django.setup()

from django.conf import settings
from dotenv import load_dotenv
load_dotenv()

from langchain_chroma import Chroma
from langchain_community.embeddings import HuggingFaceEmbeddings

from rag_utils import query_with_citations, EMBED_MODEL
from ragapp.views import get_vs_dir  # reuses your existing PDF -> vectorstore path logic

# --- Ragas setup (legacy LangchainLLMWrapper pattern — avoids instructor) --
from ragas.llms import LangchainLLMWrapper
from ragas.embeddings import LangchainEmbeddingsWrapper
from ragas.metrics import Faithfulness, AnswerCorrectness
from ragas.dataset_schema import SingleTurnSample
from langchain_google_genai import ChatGoogleGenerativeAI, GoogleGenerativeAIEmbeddings


REFUSAL_PHRASE = "does not contain sufficient information"


def strip_citation_markers(text: str) -> str:
    """[1], [2] etc. are your own citation UI markers, not part of the
    answer's actual content — strip them before scoring so they don't
    confuse the judge LLM's claim extraction."""
    return re.sub(r"\[\d+\]", "", text).strip()


def load_already_done(out_path: str) -> set:
    """Reads question_ids already present in a previous (possibly
    interrupted) run's output file, so a rerun skips them instead of
    re-scoring and re-paying for questions already completed."""
    done = set()
    if os.path.exists(out_path):
        with open(out_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    done.add(row.get("question_id"))
                except json.JSONDecodeError:
                    continue  # last line may be a partial write from a crash — ignore it
    return done


async def score_with_retry(scorer_call, *, max_retries=5, base_delay=8):
    """
    Retries on failure (rate limits, transient API errors) with exponential
    backoff. Free-tier Gemini rate limits are usually per-minute, so a
    ~20-100s wait is often enough for the quota window to reset. This is
    NOT a fix for a fully exhausted DAILY quota — in that case all retries
    will fail and the caller stops cleanly, to be resumed the next day.
    """
    for attempt in range(1, max_retries + 1):
        try:
            return await scorer_call()
        except Exception as e:
            if attempt == max_retries:
                raise
            wait = base_delay * attempt
            print(f"  [retry {attempt}/{max_retries}] {type(e).__name__}: {e} — waiting {wait}s")
            await asyncio.sleep(wait)


async def run_evaluation(dataset_path: str, pdf_name: str, sleep_between: float = 2.0,
                          judge_model: str = "gemini-2.0-flash"):
    with open(dataset_path, "r", encoding="utf-8") as f:
        eval_items = json.load(f)

    out_path = os.path.splitext(dataset_path)[0] + "_ragas_results.jsonl"
    already_done = load_already_done(out_path)
    if already_done:
        print(f"Resuming — {len(already_done)} questions already scored, will skip those.")

    # --- Load the vectorstore for the PDF this eval set corresponds to ---
    pdf_path = os.path.join(settings.MEDIA_ROOT, pdf_name)
    vs_dir = get_vs_dir(pdf_path)
    embeddings = HuggingFaceEmbeddings(model_name=EMBED_MODEL)
    vectorstore = Chroma(persist_directory=vs_dir, embedding_function=embeddings)

    # --- Ragas judge LLM + embeddings (Gemini via langchain_google_genai,
    #     same library your Django app already uses — avoids instructor) ---
    google_api_key = os.environ.get("GOOGLE_API_KEY")
    if not google_api_key:
        raise RuntimeError("GOOGLE_API_KEY environment variable not set")

    judge_chat_llm = ChatGoogleGenerativeAI(model=judge_model, google_api_key=google_api_key, temperature=0)
    judge_embed_model = GoogleGenerativeAIEmbeddings(model="models/embedding-001", google_api_key=google_api_key)

    judge_llm = LangchainLLMWrapper(judge_chat_llm)
    judge_embeddings = LangchainEmbeddingsWrapper(judge_embed_model)

    faithfulness_scorer = Faithfulness(llm=judge_llm)
    correctness_scorer = AnswerCorrectness(llm=judge_llm, embeddings=judge_embeddings)

    # Open in append mode — each completed question is written and flushed
    # immediately, so progress survives a crash on any later question.
    with open(out_path, "a", encoding="utf-8") as out_f:
        for item in eval_items:
            qid = item.get("question_id", "")
            if qid in already_done:
                continue

            question = item["question"]
            reference = item.get("answer", "")
            # print(f"\n[{qid}] Running: {question[:100]}{'...' if len(question) > 100 else ''}")

            try:
                # --- Run your ACTUAL RAG pipeline ---
                variants, retrieved_docs = query_with_citations(question, vectorstore)
                response = strip_citation_markers(variants["en_full"])
                retrieved_contexts = [doc.page_content for doc in retrieved_docs]
                print(f"  Answer: {response[:200]}{'...' if len(response) > 200 else ''}")


                refused = REFUSAL_PHRASE in response.lower()

                if refused:
                    # System declined to answer — nothing substantive to
                    # check Faithfulness/AnswerCorrectness against, so skip
                    # the Ragas calls entirely rather than scoring a
                    # meaningless case. Detected automatically from the
                    # model's own output, no manual dataset labeling needed.
                    row = {
                        "question_id": qid,
                        "question": question,
                        "response": response,
                        "refused": True,
                        "faithfulness": None,
                        "answer_correctness": None,
                    }
                else:
                    faithfulness_sample = SingleTurnSample(
                        user_input=question,
                        response=response,
                        retrieved_contexts=retrieved_contexts,
                    )
                    correctness_sample = SingleTurnSample(
                        user_input=question,
                        response=response,
                        reference=reference,
                    )

                    faithfulness_score = await score_with_retry(
                        lambda: faithfulness_scorer.single_turn_ascore(faithfulness_sample)
                    )
                    # correctness_score = await score_with_retry(
                    #     lambda: correctness_scorer.single_turn_ascore(correctness_sample)
                    # )
                    correctness_score = None
                    row = {
                        "question_id": qid,
                        "question": question,
                        "response": response,
                        "refused": False,
                        "faithfulness": faithfulness_score,
                        "answer_correctness": correctness_score,
                    }

                out_f.write(json.dumps(row, ensure_ascii=False) + "\n")
                out_f.flush()  # force it to disk NOW, don't wait for buffering

                print(f"{qid}: refused={row['refused']}  "
                      f"faithfulness={row['faithfulness']}  "
                      f"answer_correctness={row['answer_correctness']}")

            except Exception as e:
                # Quota genuinely exhausted (daily cap) or unrecoverable
                # error. Everything scored BEFORE this question is already
                # safely on disk (out_path) — just rerun the same command
                # later; it will resume from here automatically.
                print(f"\nSTOPPED at {qid}: {type(e).__name__}: {e}")
                print(f"Progress saved to {out_path} — rerun the same command to resume.")
                return

            time.sleep(sleep_between)  # small pacing gap to avoid tripping per-minute limits

    # --- Summarize whatever's in the output file (full run or resumed) ---
    all_rows = []
    with open(out_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                all_rows.append(json.loads(line))

    n_total = len(all_rows)
    if n_total == 0:
        print("No results to summarize.")
        return

    scored = [r for r in all_rows if r["faithfulness"] is not None]
    refused = [r for r in all_rows if r["refused"]]

    print("\n" + "=" * 50)
    print(f"Total questions:                 {n_total}")
    print(f"Refused (excluded from metrics): {len(refused)}  ({len(refused) / n_total:.1%})")
    print(f"Scored with Faithfulness/AnswerCorrectness: {len(scored)}")

    if scored:
        avg_f = sum(r["faithfulness"] for r in scored) / len(scored)
        avg_c = sum(r["answer_correctness"] for r in scored) / len(scored)
        print(f"  Average Faithfulness:       {avg_f:.3f}")
        print(f"  Average Answer Correctness: {avg_c:.3f}")
    else:
        print("  No answered questions to average — everything was refused.")

    print(f"\nFull results saved to: {out_path}")
    print("=" * 50)


        # --- Build the per-question report (question_id, question, LLM's
    # actual generated answer, and its scores) as a clean JSON array ---
    report_rows = []
    for r in all_rows:
        report_rows.append({
            "question_id": r["question_id"],
            "question": r["question"],
            "answer_llm": r["response"],
            "refused": r["refused"],
            "faithfulness": r["faithfulness"],
            "answer_correctness": r["answer_correctness"],
        })

    report_path = os.path.join(os.path.dirname(out_path) or ".", "ragas_report.json")
    with open(report_path, "w", encoding="utf-8") as report_f:
        json.dump(report_rows, report_f, ensure_ascii=False, indent=2)

    print(f"\nFull results saved to: {out_path}")
    print(f"Per-question report saved to: {report_path}")
    print("=" * 50)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", required=True, help="Path to the eval questions JSON file")
    parser.add_argument("--pdf", required=True, help="Filename of the PDF to evaluate against (e.g. compendium_vol_I.pdf)")
    parser.add_argument("--sleep", type=float, default=2.0, help="Seconds to wait between questions")
    parser.add_argument("--judge-model", default="gemini-3.6-flash", help="Gemini model used as the Ragas judge LLM")
    args = parser.parse_args()

    asyncio.run(run_evaluation(args.dataset, args.pdf, sleep_between=args.sleep, judge_model=args.judge_model))