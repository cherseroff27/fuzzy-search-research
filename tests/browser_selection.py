"""Optional Chromium end-to-end regression, using only the synthetic test catalogue.

Run after installing playwright and its Chromium browser:
    python -m unittest discover -s tests -p browser_selection.py -v
"""
import os
import unittest

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from test_annotation import Base
from fuzzy_search_research.annotation_web import create_app


class SelectionBrowserTests(Base):
    def setUp(self):
        super().setUp()
        self.judge(pid="p2")
        for pid in self.ws.pools["B1B-P001"]:
            self.judge(pid=pid,nid="B1B-P001",label="not_relevant")
        self.store.review("B1B-P001","pool_reviewed","Тестовый пул проверен.")
        self.completed_before=self.store.summary("B1B-P001")
        self.completed_history=self.store.history("B1B-P001")
        self.history_before=self.store.history("B2-P001")
        client=TestClient(create_app(self.ws,self.store),base_url="http://127.0.0.1:8765")
        self.addCleanup(client.close)
        self.writes=[]
        self.errors=[]
        pw=sync_playwright().start()
        self.addCleanup(pw.stop)
        browser=pw.chromium.launch(**({"executable_path": os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE"]} if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") else {}))
        self.addCleanup(browser.close)
        self.page=browser.new_page(viewport={"width":1500,"height":1200})
        self.page.on("pageerror",lambda err:self.errors.append(str(err)))

        def route_request(route):
            request=route.request
            if request.method not in ("GET","HEAD"):
                self.writes.append(request.url)
            response=client.request(request.method,request.url,headers=request.headers,content=request.post_data_buffer)
            route.fulfill(status=response.status_code,headers=dict(response.headers),body=response.content)

        self.page.route("http://127.0.0.1:8765/**",route_request)
        self.page.goto("http://127.0.0.1:8765/")
        self.page.locator("#catalog-tab").click()
        self.page.locator("#label-filter").select_option("all")
        self.page.locator("#filters button").click()
        expect(self.page.locator("#candidate-list tr")).to_have_count(3)
        expect(self.page.locator("#candidate-list input[type=checkbox]")).to_have_count(2)
        self.page.evaluate("""() => {
          const top=document.querySelector('#candidate-list').getBoundingClientRect().top;
          window.scrollBy(0,top-420);
        }""")
        # Make sure Chromium laid out the entire small fixture below the sticky panel.
        expect(self.page.locator("#candidate-list")).to_be_visible()

    def selected_ids(self):
        return set(self.page.locator("#candidate-list input:checked").evaluate_all(
            "(inputs) => inputs.map(input => input.closest('tr').dataset.pid)"))

    def row_box(self,pid):
        return self.page.locator(f'tr[data-pid="{pid}"]').bounding_box()

    def drag(self,from_pid,to_pid,ctrl=False,cancel=False):
        a,b=self.row_box(from_pid),self.row_box(to_pid)
        x=a["x"]+9
        if ctrl:
            self.page.keyboard.down("Control")
        self.page.mouse.move(x,a["y"]+a["height"]/2)
        self.page.mouse.down()
        self.page.mouse.move(x+36,b["y"]+b["height"]/2,steps=8)
        expect(self.page.locator("#selection-marquee")).to_be_visible()
        if cancel:
            self.page.keyboard.press("Escape")
        self.page.mouse.up()
        if ctrl:
            self.page.keyboard.up("Control")
        expect(self.page.locator("#selection-marquee")).to_be_hidden()

    def test_click_cell_drag_add_cancel_and_preserve_reviews(self):
        # The click is at the cell's edge, deliberately outside the tiny checkbox.
        cell=self.page.locator('tr[data-pid="p1"] td.check-cell')
        cell.click(position={"x":4,"y":4})
        self.assertEqual(self.selected_ids(),{"p1"})
        cell.click(position={"x":4,"y":4})
        self.assertEqual(self.selected_ids(),set())
        # Native checkbox still toggles exactly once.
        self.page.locator('tr[data-pid="p1"] input').click()
        self.assertEqual(self.selected_ids(),{"p1"})
        # Drag across every row, including a previously judged row.
        rows=self.page.locator("#candidate-list tr").evaluate_all("(rows) => rows.map(row=>row.dataset.pid)")
        self.drag(rows[0],rows[-1])
        self.assertEqual(self.selected_ids(),{"p1","p3"})
        self.drag("p1","p1")
        self.assertEqual(self.selected_ids(),{"p1"})
        self.drag("p3","p3",ctrl=True)
        self.assertEqual(self.selected_ids(),{"p1","p3"})
        self.drag("p3","p3",cancel=True)
        self.assertEqual(self.selected_ids(),{"p1","p3"})
        self.assertEqual(self.writes,[])
        self.assertEqual(self.store.history("B2-P001"),self.history_before)
        # Changing need drops transient selection; reviewed need remains intact.
        self.page.locator("#need-list button").filter(has_text="B1B-P001").click()
        expect(self.page.locator("#need-id")).to_contain_text("B1B-P001")
        expect(self.page.locator("#candidate-total")).to_have_text("0 позиций")
        self.assertEqual(self.selected_ids(),set())
        self.assertEqual(self.store.summary("B1B-P001"),self.completed_before)
        self.assertEqual(self.store.history("B1B-P001"),self.completed_history)
        self.assertEqual(self.writes,[])
        self.assertEqual(self.errors,[])



class ComparisonBrowserTests(Base):
    def test_comparison_modes_and_navigation_without_writes(self):
        from pathlib import Path
        from fuzzy_search_research.pilot_experiment import run_pilot
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid, label="relevant" if pid=="p1" else "not_relevant")
        self.store.review("B2-P001","pool_reviewed","Тест.")
        archive=self.root/"export.zip";archive.write_bytes(self.store.export())
        run=Path(run_pilot(self.ws,archive,["B1B-P001"],self.root/"results",1)["run"])
        client=TestClient(create_app(self.ws,self.store,run,archive),base_url="http://127.0.0.1:8765")
        self.addCleanup(client.close)
        writes=[];errors=[]
        with sync_playwright() as pw:
            browser=pw.chromium.launch(**({"executable_path": os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE"]} if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") else {}))
            try:
                page=browser.new_page(viewport={"width":1500,"height":1200})
                page.on("pageerror",lambda err:errors.append(str(err)))
                def route_request(route):
                    req=route.request
                    if req.method not in ("GET","HEAD"):writes.append(req.url)
                    response=client.request(req.method, req.url, headers=req.headers, content=req.post_data_buffer)
                    route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
                page.route("http://127.0.0.1:8765/**",route_request)
                page.goto("http://127.0.0.1:8765/")
                page.get_by_role("link",name="Сравнение алгоритмов").click()
                expect(page.locator("#comparison-title")).to_have_text("стакан 100")
                expect(page.locator("#compare-head th")).to_have_count(4)
                expect(page.locator("#compare-body .hit-relevant").first).to_be_visible()
                page.locator("#select-all-methods").click()
                expect(page.locator("#compare-head th")).to_have_count(8)
                page.locator("#query-filter").fill("B2-P001")
                expect(page.locator("#query-select option")).to_have_count(1)
                expect(page.locator("#comparison-context")).to_contain_text("B2-P001")
                page.locator("#live-tab").click()
                page.locator("#live-query").fill("салфетка")
                page.locator("#live-submit").click()
                expect(page.locator("#comparison-title")).to_have_text("салфетка")
                page.locator("#select-main-methods").click()
                expect(page.locator("#compare-head th")).to_have_count(5)
                expect(page.locator("#compare-head")).to_contain_text("Гибрид RRF")
                expect(page.locator("#compare-body .status")).to_have_count(0)
                page.locator("#show-scores").check()
                expect(page.locator("#compare-body")).to_contain_text("Балл:")
                page.get_by_role("link",name="Вернуться к разметке").click()
                expect(page.locator("h1")).to_have_text("Разметка релевантности")
                self.assertEqual(writes,[])
                self.assertEqual(errors,[])
            finally:
                browser.close()


class ValidationBrowserTests(Base):
    def test_blind_mode_and_finish(self):
        from fuzzy_search_research.annotation_store import AnnotationStore
        self.ws.stage="validation"
        self.ws.pool_version="validation-test"
        self.ws.fingerprint="synthetic-validation"
        store=AnnotationStore(self.root/"validation.sqlite3",self.ws)
        nid="B2-P001"
        for pid in self.ws.pools[nid]:
            store.judge(nid,pid,"not_relevant","not_assessed","catalog","Синтетический тест",0)
        client=TestClient(create_app(self.ws,store),base_url="http://127.0.0.1:8765")
        self.addCleanup(client.close)
        errors=[]
        with sync_playwright() as pw:
            browser=pw.chromium.launch(**({"executable_path":os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE"]} if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") else {}))
            try:
                page=browser.new_page(viewport={"width":1500,"height":1200})
                page.on("pageerror",lambda err:errors.append(str(err)))
                def route_request(route):
                    req=route.request
                    response=client.request(req.method,req.url,headers=req.headers,content=req.post_data_buffer)
                    route.fulfill(status=response.status_code,headers=dict(response.headers),body=response.content)
                page.route("http://127.0.0.1:8765/**",route_request)
                page.goto("http://127.0.0.1:8765/")
                expect(page.locator("#need-id")).to_contain_text(nid)
                expect(page.locator("#compare-link")).to_be_hidden()
                expect(page.locator("#catalog-tab")).to_be_hidden()
                expect(page.locator("#finish-validation")).to_be_enabled()
                page.locator("#finish-validation").click()
                expect(page.locator("#need-id")).to_contain_text("B1B-P001")
                expect(page.locator("#finish-validation")).to_be_disabled()
                self.assertEqual(store.summary(nid)["review_state"],"pool_reviewed")
                self.assertEqual(errors,[])
            finally:
                browser.close()


if __name__=="__main__":
    unittest.main()
