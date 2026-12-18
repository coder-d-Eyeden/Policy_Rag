"""Run retrieval-only benchmark on known relevant PDF pages; no model calls.
Add --live to separately evaluate a real generator via your configured API.
"""
import argparse
import csv
import json
from pathlib import Path
from statistics import mean
from time import perf_counter
from ragapp.services.policy_rag.retriever import Retriever
from ragapp.services.policy_rag.pipeline import PolicyPipeline
from ragapp.services.policy_rag.generator import Generator, OpenAIBackend

def read_jsonl(p): return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]
def write_json(p,value): Path(p).write_text(json.dumps(value,indent=2,ensure_ascii=False),encoding="utf-8")
def write_csv(p,rows):
    with Path(p).open("w",encoding="utf-8",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
def main():
    p=argparse.ArgumentParser()
    p.add_argument("--index",default="policy_index/chunks.jsonl")
    p.add_argument("--gold",default="policy_rag_eval/gold.jsonl")
    p.add_argument("--negative",default="policy_rag_eval/negative_cases.jsonl")
    p.add_argument("--out",default="policy_rag_eval/results")
    p.add_argument("--live",action="store_true",help="Calls configured API; may incur charges.")
    a=p.parse_args()
    out=Path(a.out);out.mkdir(parents=True,exist_ok=True)
    r=Retriever(a.index);cases=read_jsonl(a.gold)
    rows=[];details=[]
    modes=("baseline","title","filtered","expanded","phrase")
    for mode in modes:
        for case in cases:
            gold=set(map(tuple,case["gold_pages"]))
            start=perf_counter();route,hits=r.search(case["query"],10,mode)
            ms=(perf_counter()-start)*1000
            keys=[(h["volume"],h["pdf_page"]) for h in hits]; branch=case["expected_branch"]
            ranks=[i+1 for i,x in enumerate(keys) if x in gold]
            row=dict(mode=mode,id=case["id"],expected_branch=branch or "",predicted_branch=route["branch"] or "",
                route_status=route["status"],hit_at_1=int(1 in ranks),
                hit_at_5=int(any(i<=5 for i in ranks)),
                recall_at_5=len(gold.intersection(keys[:5]))/len(gold),
                recall_at_10=len(gold.intersection(keys[:10]))/len(gold),
                known_page_precision_at_5=len(gold.intersection(keys[:5]))/max(1,len(keys[:5])),
                reciprocal_rank_at_10=1/min(ranks) if ranks else 0,
                branch_precision_at_5=(sum(h["branch_code"]==branch for h in hits[:5])/len(hits[:5]) if hits[:5] else 0) if branch else None,
                latency_ms=round(ms,2),top5="; ".join(f'{x["volume"]}:{x["pdf_page"]} ({x["branch_code"]})' for x in hits[:5]))
            rows.append(row)
            details.append({"case_id":case["id"],"mode":mode,"routing":route,"gold":case["gold_pages"],"hits":[{k:h[k] for k in ("chunk_id","order_id","go_no","volume","pdf_page","branch_code","score")} for h in hits]})
    metrics=["hit_at_1","hit_at_5","recall_at_5","recall_at_10","known_page_precision_at_5","reciprocal_rank_at_10","branch_precision_at_5","latency_ms"]
    summary={}
    for mode in modes:
        subset=[x for x in rows if x["mode"]==mode]
        summary[mode]={m:round(mean(x[m] for x in subset if x[m] is not None),4) for m in metrics}
    write_json(out/"retrieval_summary.json",{"n_positive_queries":len(cases),"n_explicit_branch_queries":sum(bool(c["expected_branch"]) for c in cases),"metrics":summary})
    write_json(out/"ranked_results.json",details)
    write_csv(out/"retrieval_per_query.csv",rows)
    pipe=PolicyPipeline(r)
    negatives=[]
    for c in read_jsonl(a.negative):
        z=pipe.run(c["query"])
        negatives.append({"id":c["id"],"expected":c["expected_status"],"observed":z["status"],"pass":z["status"]==c["expected_status"]})
    write_csv(out/"negative_route_checks.csv",negatives)
    print(json.dumps(summary,indent=2))
    if a.live:
        pipe=PolicyPipeline(r,Generator(OpenAIBackend()))
        live=[]
        for c in cases+read_jsonl(a.negative):
            try:
                z=pipe.run(c["query"])
                gold=set(map(tuple,c.get("gold_pages",[])))
                source_by_id={s["source_id"]:s for s in z["sources"]}
                cited={e["source_id"] for cl in z["claims"] for e in cl["evidence"]}
                cited_pages={(source_by_id[i]["volume"],source_by_id[i]["pdf_page"]) for i in cited}
                live.append(dict(id=c["id"],query=c["query"],answer=z["answer"],status=z["status"],
                    citation_quote_validation_errors=z["validation_errors"],validated_claim_count=len(z["claims"]),
                    known_cited_page_recall=len(gold&cited_pages)/len(gold) if gold else None,
                    citation_gold_overlap=len(gold&cited_pages)/len(cited_pages) if gold and cited_pages else None,
                    expected_status=c.get("expected_status"),generation_ms=z["generation_ms"],
                    claims=z["claims"],manual_correctness=None,manual_faithfulness=None))
            except Exception as e:
                # Do not log provider exception bodies or credentials.
                live.append({"id":c["id"],"status":"api_error","error_type":type(e).__name__})
        write_json(out/"live_generation_results.json",live)
        print("Saved live results; manual correctness/faithfulness fields remain ungraded.")
if __name__=="__main__":main()
