"""Build an order-aware, page-grounded corpus from the three compendia."""
import argparse
import collections
import hashlib
import json
import re
from pathlib import Path

import pymupdf

LAYOUT = {"I": (15, 7), "II": (25, 7), "III": (13, 7)}  # PDF page offset, first TOC index (0-based)
BRANCH = re.compile(r"\bedn\s*[.\-]?\s*\(\s*(a\s*p\s*p\s*t|c\s*\.?\s*s\.?|s\s*\.?\s*e\.?|[utab])\s*\)", re.I)
FINANCE = re.compile(r"\bF\s*\(\s*([PY])\s*\)", re.I)

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def branch_code(order):
    # Derive ONLY from the issuing order number, never references in the body.
    m = BRANCH.search(order)
    if m:
        return "Edn(" + re.sub(r"[^a-z]", "", m[1].lower()).upper().replace("APPT", "Appt") + ")"
    m = FINANCE.search(order)
    if m:
        return f"F({m[1].upper()})"
    return "Unknown"

def page_text(page):
    text = page.get_text()
    lines = text.splitlines()
    if lines and re.fullmatch(r"\s*\d+\s*", lines[0]):
        lines.pop(0)
    lines = [x for x in lines if clean(x).lower() != "compendium" and not re.match(r"important govt\.? orders, notifications, circulars", clean(x), re.I)]
    return clean(" ".join(lines))

def chunks(text, size=200, overlap=45):
    words = text.split()
    for start in range(0, len(words), size-overlap):
        yield start, " ".join(words[start:start+size])
        if start+size >= len(words):
            break

def parse_toc(doc, volume):
    offset, first = LAYOUT[volume]
    orders, rejected = [], []
    for i in range(first, offset):
        for table in doc[i].find_tables().tables:
            for row in table.extract():
                if len(row) != 5:
                    continue
                serial, title, order, date, pages = map(clean, row)
                if not re.fullmatch(r"\d+[a-z]?[.)]?", serial, re.I):
                    continue
                m = re.fullmatch(r"(\d+)\s*(?:[-–—]\s*(\d+))?", pages)
                if not m or not title or not order:
                    rejected.append({"toc_pdf_page": i+1, "row": row})
                    continue
                a,b = int(m[1]),int(m[2] or m[1])
                if not 1 <= a <= b <= len(doc)-offset:
                    rejected.append({"toc_pdf_page": i+1, "row": row})
                    continue
                oid = f"{volume}:{a}-{b}:{hashlib.sha1(order.encode()).hexdigest()[:8]}"
                orders.append(dict(order_id=oid, volume=volume, file=f"compendium_vol_{volume}.pdf",
                    toc_pdf_page=i+1, title=title, go_no=order, go_date=date, branch_code=branch_code(order),
                    attribution_status="toc_catalog_only",
                    printed_start=a, printed_end=b, pdf_start=a+offset, pdf_end=b+offset))
    # Volume III's final TOC row groups three distinct printed orders.
    # The source pages were inspected: isolate them so continuation pages are
    # never labeled with the K-3 order number.
    if volume == "III":
        amended = []
        for o in orders:
            if (o["pdf_start"], o["pdf_end"]) == (454,458):
                o = {**o, "pdf_end":454, "printed_end":441}
                amended.append(o)
                for start,end,no,date,title in [
                    (455,456,"65-Edn(B)/5B-15/2017","11-07-2017","Financial assistance to full-time M.Phil. and Ph.D. research scholars who qualified NET-LS"),
                    (457,458,"52-Edn(B)/5B-15/2017","07/06/2017","Scheme for non-NET Fellowship to full-time M.Phil. and Ph.D. scholars in state-funded higher education institutions")
                ]:
                    # For exact issuer identity use the source header only when checked.
                    # The second order's suffix/date are deliberately left unverified.
                    header = clean(doc[start-1].get_text()[:500])
                    candidate = re.search(r"No\.\s*([0-9]+\s*-\s*Edn\s*\(B\)\s*/[^\s,]+)",header,re.I)
                    verified_no = candidate[1] if candidate else ""
                    amended.append({**o,"order_id":f"III:manual:{start}-{end}", "title":title,
                        "go_no":verified_no,"go_date": date if verified_no else "", "branch_code":"Edn(B)",
                        "printed_start":start-13,"printed_end":end-13,"pdf_start":start,"pdf_end":end,
                        "attribution_status":"manual_header_reviewed"})
            else:
                amended.append(o)
        orders=amended
    return orders,rejected

def build(data_dir, out):
    out.mkdir(parents=True,exist_ok=True)
    corpus, catalogs, audit = [], [], []
    for volume,(offset,_) in LAYOUT.items():
        path = data_dir / f"compendium_vol_{volume}.pdf"
        with pymupdf.open(path) as doc:
            orders,rejected = parse_toc(doc,volume)
            for order in orders:
                if volume == "II" and order["pdf_start"] == 186:
                    order["attribution_status"]="catalog_date_conflict"
                    order["metadata_note"]="Contents and forwarding endorsements show 2005; first-page extracted header reads 2000. Verify the printed date."
            page_owners = collections.defaultdict(list)
            for order in orders:
                for p in range(order["pdf_start"],order["pdf_end"]+1):
                    page_owners[p].append(order["order_id"])
            overlaps = [p for p, ids in page_owners.items() if len(ids)>1]
            gaps = [p for p in range(offset+1,len(doc)+1) if p not in page_owners]
            blank = []
            mismatches = []
            for p in range(offset+1,len(doc)+1):
                t=doc[p-1].get_text().splitlines()
                if not t or not re.fullmatch(r"\d+",t[0].strip()) or int(t[0]) != p-offset:
                    mismatches.append(p)
            for order in orders:
                for p in range(order["pdf_start"],order["pdf_end"]+1):
                    # Ambiguous shared pages cannot safely be attributed to a single order.
                    if p in overlaps or p in mismatches:
                        continue
                    t=page_text(doc[p-1])
                    if not t:
                        blank.append(p)
                        continue
                    for start, passage in chunks(t):
                        corpus.append({**order,"chunk_id":f'{order["order_id"]}:p{p}:w{start}',"pdf_page":p,
                                       "printed_page":p-offset,"word_start":start,"text":passage})
            # Retain unassigned text as discovery-only evidence; do not give it a branch.
            for p in gaps:
                if p in mismatches: continue
                t=page_text(doc[p-1])
                if not t: continue
                order=dict(order_id=f"{volume}:unassigned:{p}",volume=volume,file=path.name,
                    toc_pdf_page=None,title="Unassigned compendium page",go_no="",go_date="",
                    branch_code="Unknown", attribution_status="unassigned",
                    printed_start=p-offset,printed_end=p-offset,pdf_start=p,pdf_end=p)
                for start,passage in chunks(t):
                    corpus.append({**order,"chunk_id":f'{order["order_id"]}:p{p}:w{start}',
                                  "pdf_page":p,"printed_page":p-offset,"word_start":start,"text":passage})
            catalogs.extend(orders)
            audit.append(dict(volume=volume,pdf_pages=len(doc),body_pages=len(doc)-offset,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                orders=len(orders),covered_pages=len(page_owners),gap_pages=gaps,overlap_pages=overlaps,
                page_number_mismatches=mismatches,blank_pages=sorted(set(blank)),rejected_toc_rows=rejected,
                branch_counts=dict(collections.Counter(o["branch_code"] for o in orders))))
    for name,rows in [("orders.jsonl",catalogs),("chunks.jsonl",corpus)]:
        (out/name).write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),encoding="utf-8")
    (out/"audit.json").write_text(json.dumps(audit,indent=2,ensure_ascii=False),encoding="utf-8")
    print(f"{len(catalogs)} order records; {len(corpus)} chunks")
    for a in audit:
        print(a["volume"],"orders:",a["orders"],"gaps:",len(a["gap_pages"]),"overlaps:",len(a["overlap_pages"]),
              "page number mismatches:",len(a["page_number_mismatches"]),"rejected:",len(a["rejected_toc_rows"]))
if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--data",type=Path,default=Path("others/documents"))
    p.add_argument("--out",type=Path,default=Path("policy_index"))
    a=p.parse_args();build(a.data,a.out)
