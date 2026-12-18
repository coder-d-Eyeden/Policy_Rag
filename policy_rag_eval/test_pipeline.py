"""Offline tests of real retrieval + generator contract; no external calls."""
import json
from pathlib import Path
import unittest
from ragapp.services.policy_rag.indexer import branch_code,chunks
from ragapp.services.policy_rag.retriever import Retriever,route
from ragapp.services.policy_rag.generator import Generator,NO_INFO,prepare_sources,validate
from ragapp.services.policy_rag.pipeline import PolicyPipeline

INDEX=Path("policy_index/chunks.jsonl")
GOLD=Path("policy_rag_eval/gold.jsonl")
CAS=json.loads(GOLD.read_text(encoding="utf-8").splitlines()[0])["query"]

class UnitTests(unittest.TestCase):
    def test_branch_normalization(self):
        for value,code in [("920-Edn(C.S.)/5P-52/98","Edn(CS)"),("371(2)Edn (T)/5P-3/99","Edn(T)"),("799-F(Y)","F(Y)"),("ED-275/2013","Unknown")]:
            self.assertEqual(branch_code(value),code)
    def test_route(self):
        for q,code in [("Government Engineering and Technological College","Edn(T)"),("State-aided universities","Edn(U)"),
                       ("government-aided general degree colleges","Edn(CS)"),("government general degree college","Edn(A)")]:
            self.assertEqual(route(q)["branch"],code)
        self.assertEqual(route("Government college rules")["status"],"clarify")
        self.assertEqual(route("Compare state-aided universities and government engineering colleges")["status"],"multi_scope")
    def test_chunk_overlap(self):
        p=list(chunks(" ".join(map(str,range(400)))))
        self.assertEqual(p[1][0],155)
        self.assertTrue(p[-1][-1].endswith("399"))

@unittest.skipUnless(INDEX.is_file(),"Build policy index first")
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r=Retriever(INDEX)
    def test_cas_strict_scope_and_both_pages(self):
        routing,hits=self.r.search(CAS,5,"expanded")
        self.assertEqual(routing["branch"],"Edn(T)")
        self.assertTrue(all(h["branch_code"]=="Edn(T)" for h in hits))
        self.assertEqual({h["pdf_page"] for h in hits[:2]},{186,187})
        text=" ".join(s["text"] for s in prepare_sources(hits[:2]))
        self.assertIn("Ph.D. degree would be exempted from one",text)
        self.assertIn("Screening Committee",text)
        self.assertIn("nominee of the Director of Technical Education",text)
    def test_selection_boundary(self):
        scope,hits=self.r.search(CAS,5,"expanded",files={"compendium_vol_I.pdf"})
        self.assertTrue(all(h["file"]=="compendium_vol_I.pdf" for h in hits))
        self.assertNotIn(186,[h["pdf_page"] for h in hits if h["volume"]=="II"])
    def test_pipeline_quote_and_full_number(self):
        called=[]
        def fake(system,user):
            data=json.loads(user)
            called.append(data)
            pg=next(s for s in data["sources"] if s["volume"]=="II" and s["pdf_page"]==187)
            quote="those with Ph.D. degree would be exempted from one refresher course)"
            self.assertIn(quote,pg["text"])
            return json.dumps({"claims":[{"claim":"Ph.D. holders are exempt from one refresher course.",
                "evidence":[{"source_id":pg["source_id"],"quote":quote}]}]})
        z=PolicyPipeline(self.r,Generator(fake)).run(CAS)
        self.assertEqual(z["status"],"answered")
        self.assertIn("371(2)Edn(T)/5P-3/99",z["answer"])
        self.assertEqual(len(z["claims"]),1)
        self.assertEqual(z["validation_errors"],[])
        self.assertTrue(all(s["branch_code"]=="Edn(T)" for s in called[0]["sources"]))
    def test_reject_invented_source(self):
        fake=lambda *_: json.dumps({"claims":[{"claim":"An unsupported claim","evidence":[{"source_id":999,"quote":"some plausible sentence with enough words"}]}]})
        z=PolicyPipeline(self.r,Generator(fake)).run(CAS)
        self.assertEqual(z["answer"],NO_INFO)
        self.assertTrue(z["validation_errors"])
    def test_reject_nonexistent_quote(self):
        fake=lambda *_: json.dumps({"claims":[{"claim":"An unsupported claim","evidence":[{"source_id":1,"quote":"unicorn foxes swim under Saturn rings"}]}]})
        z=PolicyPipeline(self.r,Generator(fake)).run(CAS)
        self.assertEqual(z["answer"],NO_INFO)
        self.assertTrue(z["validation_errors"])
    def test_negative_bypasses_backend(self):
        def forbidden(*args): self.fail("Generator must not be called")
        pipe=PolicyPipeline(self.r,Generator(forbidden))
        for t in Path("policy_rag_eval/negative_cases.jsonl").read_text().splitlines():
            c=json.loads(t)
            self.assertEqual(pipe.run(c["query"])["status"],c["expected_status"])
    def test_scope_guard_when_unfiltered(self):
        def forbidden(*args): self.fail("Generator must not be called for mixed branches")
        z=PolicyPipeline(self.r,Generator(forbidden)).run(CAS,mode="baseline")
        self.assertEqual(z["status"],"invalid_scope")
    def test_invalid_model_output(self):
        z=PolicyPipeline(self.r,Generator(lambda *_:"not JSON")).run(CAS)
        self.assertEqual(z["status"],"invalid_generation")
    def test_no_hits_bypasses_backend(self):
        def forbidden(*args): self.fail("Generator must not be called")
        z=PolicyPipeline(self.r,Generator(forbidden)).run(CAS,branch="Edn(NotReal)")
        self.assertEqual(z["status"],"insufficient")

if __name__=="__main__":unittest.main()
