"""Optional Chromium end-to-end regression, using only the synthetic test catalogue.

Run after installing playwright and its Chromium browser:
    python -m unittest discover -s tests -p browser_selection.py -v
"""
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
        browser=pw.chromium.launch()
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


if __name__=="__main__":
    unittest.main()
