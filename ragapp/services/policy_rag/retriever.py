"""Independent CPU-only BM25 retriever. No text-generation model."""
import argparse
import collections
import json
import math
import re
import time
from pathlib import Path

TOKEN = re.compile(r"[a-z0-9]+")
STOP = set("a an and are as at be by can could do does for from had has have how i if in into is it me my of on or our s should so than that the their them then there these they this to up was were what when where which who will with would you your west bengal".split())

def tokens(text):
    return [w for w in TOKEN.findall(text.lower()) if w not in STOP]

def phrases(text):
    ts=tokens(text)
    return ["_".join(ts[i:i+2]) for i in range(len(ts)-1)]

def route(query):
    q=re.sub(r"\s+"," ",query.lower().replace("-", " "))
    candidates=[]
    for code in ("U","T","CS","SE","A","Appt","B"):
        if re.search(r"\bedn\s*\(\s*"+code.lower()+r"\s*\)",q):
            candidates.append("Edn("+code+")")
    # Explicit, relatively high precision institution patterns only.
    if re.search(r"\b(?:engineering\b.{0,40}\bcolleges?|polytechnic\b|technical\s+(?:education|colleges?)|technological\s+colleges?|engg\b)",q):
        candidates.append("Edn(T)")
    if re.search(r"\b(?:state aided universit(?:y|ies)|university (?:faculty|teachers?|professors?|registrars?)|vice chancellors?)\b",q):
        candidates.append("Edn(U)")
    if re.search(r"\b(?:government aided|govt\.? aided|sponsored|non government)\s+(?:general degree\s+)?colleges?\b|\b(?:b\.?ed\.?|teacher training)\s+colleges?\b",q):
        candidates.append("Edn(CS)")
    if re.search(r"\b(?:government|govt\.?)\s+general degree colleges?\b",q):
        candidates.append("Edn(A)")
    elif re.search(r"\bgeneral degree colleges?\b",q) and "Edn(CS)" not in candidates:
        candidates.append("Edn(CS)")
    if re.search(r"\b(?:adult education|social education)\b",q):
        candidates.append("Edn(SE)")
    candidates=list(dict.fromkeys(candidates))
    if len(candidates)>1:
        return {"branch":None,"status":"multi_scope","reason":"Multiple institution types; separate scopes before strict filtering."}
    if candidates:
        return {"branch":candidates[0],"status":"resolved","reason":"Explicit institution phrase."}
    if re.search(r"\b(?:government|govt\.?)\s+colleges?\b",q):
        return {"branch":None,"status":"clarify","reason":"Specify engineering, polytechnic, government general degree, or government-aided college."}
    return {"branch":None,"status":"unresolved","reason":"No unambiguous branch; discovery-only search."}

class BM25:
    def __init__(self, texts, k1=1.5, b=0.75, tokenize=tokens):
        self.k1,self.b=k1,b
        self.tokenize=tokenize
        self.counts=[collections.Counter(tokenize(t)) for t in texts]
        self.lengths=[sum(c.values()) for c in self.counts]
        self.avgdl=sum(self.lengths)/max(1,len(self.lengths)) or 1
        df=collections.Counter()
        for c in self.counts: df.update(c.keys())
        n=len(self.counts)
        self.idf={t:math.log(1+(n-f+0.5)/(f+0.5)) for t,f in df.items()}
        self.postings=collections.defaultdict(list)
        for i,c in enumerate(self.counts):
            for t,f in c.items(): self.postings[t].append((i,f))
    def scores(self,q,allowed=None):
        out=collections.defaultdict(float)
        for t in set(self.tokenize(q)):
            for i,f in self.postings.get(t,()):
                if allowed is not None and i not in allowed: continue
                out[i]+=self.idf[t]*f*(self.k1+1)/(f+self.k1*(1-self.b+self.b*self.lengths[i]/self.avgdl))
        return out

class Retriever:
    def __init__(self,index):
        self.docs=[json.loads(x) for x in Path(index).read_text(encoding="utf-8").splitlines() if x.strip()]
        self.body=BM25([d["text"] for d in self.docs])
        self.title=BM25([d["title"]+" "+d["go_no"] for d in self.docs])
        self.phrase_body=BM25([d["text"] for d in self.docs],tokenize=phrases)
        self.by_branch=collections.defaultdict(set)
        self.by_page=collections.defaultdict(list)
        for i,d in enumerate(self.docs):
            self.by_branch[d["branch_code"]].add(i)
            self.by_page[(d["order_id"],d["pdf_page"])].append(d)
    def search(self,query,k=5,mode="expanded",branch_override=None,files=None):
        if k < 1: raise ValueError("k must be positive")
        if mode not in {"baseline","title","filtered","expanded","phrase"}: raise ValueError(mode)
        routing=route(query)
        branch=branch_override or routing["branch"]
        if branch_override: routing={"branch":branch,"status":"explicit_override","reason":"Caller supplied branch."}
        if mode in {"filtered","expanded","phrase"} and routing["status"] in {"clarify","multi_scope"}:
            return routing,[]
        allowed=self.by_branch.get(branch,set()) if mode in {"filtered","expanded","phrase"} and branch else None
        if files is not None:
            selected={i for i,d in enumerate(self.docs) if d["file"] in files}
            allowed=selected if allowed is None else allowed & selected
        scores=self.body.scores(query,allowed)
        if mode!="baseline":
            for i,s in self.title.scores(query,allowed).items():
                scores[i]+=0.65*s
        if mode=="phrase":
            for i,s in self.phrase_body.scores(query,allowed).items():
                scores[i]+=1.0*s
        # Rank distinct pages: retain the best matching chunk per page/order.
        seen=set(); hits=[]
        for i,s in sorted(scores.items(),key=lambda x:(-x[1],self.docs[x[0]]["chunk_id"])):
            d=self.docs[i]; key=(d["order_id"],d["pdf_page"])
            if key in seen: continue
            seen.add(key);hits.append({**d,"score":round(s,5)})
            if len(hits)>=max(k,1) and mode not in {"expanded","phrase"}: break
        if mode in {"expanded","phrase"} and hits:
            # Promote the highest-scoring immediate neighboring page of the best hit.
            # Keep the same order boundary, and preserve total result budget.
            best=hits[0]
            neighbor=next((h for h in hits[1:] if h["order_id"]==best["order_id"] and abs(h["pdf_page"]-best["pdf_page"])==1),None)
            if neighbor is not None:
                hits.remove(neighbor);hits.insert(1,neighbor)
            hits=hits[:k]
        for h in hits:
            # Return ALL chunks belonging to the retrieved page, ordered by location.
            # Ranking by one passage alone can miss another required clause on that page.
            h["evidence_chunks"]=[{"chunk_id":d["chunk_id"],"word_start":d["word_start"],"text":d["text"]} for d in sorted(self.by_page[(h["order_id"],h["pdf_page"])],key=lambda d:d["word_start"])]
        return routing,hits

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("query")
    p.add_argument("--index",default="policy_index/chunks.jsonl")
    p.add_argument("--mode",choices=["baseline","title","filtered","expanded","phrase"],default="expanded")
    p.add_argument("--branch",help="Explicit branch override, e.g. Edn(T)")
    p.add_argument("-k",type=int,default=5)
    a=p.parse_args();r=Retriever(a.index);start=time.perf_counter();routing,hits=r.search(a.query,a.k,a.mode,a.branch)
    print(json.dumps({"routing":routing,"elapsed_ms":round(1000*(time.perf_counter()-start),1),"hits":hits},indent=2,ensure_ascii=False))
