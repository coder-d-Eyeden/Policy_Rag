"""Connect independent retrieval and answer generation stages."""
import argparse
import json
import re
import time
from .retriever import Retriever
from .generator import Generator, OpenAIBackend, NO_INFO, prepare_sources

# Historical archive published in 2019. This guard applies only to an explicit
# request for a current/post-archive event, deadline, total, or status.
def outside_period(query):
    # Avoid misclassifying historical questions referencing recent dates as context.
    return bool(re.search(r"\b20(?:2[0-9]|[3-9][0-9])\b",query) and re.search(r"\b(?:current|deadline|applications approved|distributed|financial year|as of|latest)\b",query,re.I))

class PolicyPipeline:
    def __init__(self,retriever,generator=None):
        self.retriever=retriever
        self.generator=generator
    def run(self,query,k=5,mode="expanded",branch=None,files=None,retrieval_only=False):
        t=time.perf_counter()
        if not query.strip(): raise ValueError("Query must not be blank")
        if outside_period(query):
            return {"status":"out_of_scope_period","answer":NO_INFO+" The archive does not establish current/post-2019 figures or deadlines.",
                    "routing":None,"hits":[],"sources":[],"claims":[],"validation_errors":[],"retrieval_ms":0,"generation_ms":0}
        routing,hits=self.retriever.search(query,k,mode,branch_override=branch,files=files)
        r_ms=round((time.perf_counter()-t)*1000,2)
        base={"routing":routing,"hits":hits,"retrieval_ms":r_ms,"generation_ms":0}
        if routing["status"] in ("clarify","multi_scope"):
            return {**base,"status":"clarification","answer":routing["reason"],"sources":[],"claims":[],"validation_errors":[]}
        if not hits:
            return {**base,"status":"insufficient","answer":NO_INFO,"sources":[],"claims":[],"validation_errors":[]}
        if retrieval_only or self.generator is None:
            return {**base,"status":"retrieved","answer":None,"sources":prepare_sources(hits),"claims":[],"validation_errors":[]}
        # Defense in depth: never generate against incompatible branch labels.
        if routing["branch"] and any(h["branch_code"]!=routing["branch"] for h in hits):
            return {**base,"status":"invalid_scope","answer":NO_INFO,"sources":[],"claims":[],"validation_errors":["retriever returned an incompatible branch"]}
        t=time.perf_counter()
        result=self.generator.generate(query,hits,routing)
        return {**base,**result,"generation_ms":round((time.perf_counter()-t)*1000,2)}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("query")
    p.add_argument("--index",default="policy_index/chunks.jsonl")
    p.add_argument("--live",action="store_true",help="Calls configured LLM API; may incur charges")
    p.add_argument("--branch")
    p.add_argument("--mode",choices=["baseline","title","filtered","expanded","phrase"],default="expanded")
    p.add_argument("-k",type=int,default=5)
    a=p.parse_args()
    pipe=PolicyPipeline(Retriever(a.index),Generator(OpenAIBackend()) if a.live else None)
    print(json.dumps(pipe.run(a.query,a.k,a.mode,a.branch),ensure_ascii=False,indent=2))
if __name__=="__main__":main()
