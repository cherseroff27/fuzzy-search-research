"""Loopback-only FastAPI interface for expert judgement, no remote API calls."""
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .annotation_data import Workspace
from .annotation_store import AnnotationStore, ConflictError
from .client import ResearchError

ASSETS = Path(__file__).with_name("web")


class Judgment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: Literal["relevant", "not_relevant", "unknown", "unjudged"]
    preference: Literal["not_assessed", "met", "not_met", "unknown"] = "not_assessed"
    evidence_type: Literal["catalog", "expert", "verified_external", "insufficient", ""] = ""
    rationale: str = Field(default="", max_length=4000)
    expected_revision: int = Field(ge=0)


class BatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    product_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)


class BatchJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: list[BatchItem] = Field(min_length=1, max_length=100)
    label: Literal["relevant", "not_relevant", "unknown"]
    preference: Literal["not_assessed", "met", "not_met", "unknown"] = "not_assessed"
    evidence_type: Literal["catalog", "expert", "verified_external", "insufficient"]
    rationale: str = Field(min_length=1, max_length=4000)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: Literal["in_progress", "pool_reviewed", "catalog_exhaustive"]
    rationale: str = Field(min_length=1, max_length=4000)


def create_app(ws: Workspace, store: AnnotationStore, comparison_run=None, comparison_archive=None) -> FastAPI:
    app = FastAPI(title="Fuzzy Search Research — Annotation", version=__version__,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            expected = f"http://{request.headers.get('host')}"
            if request.headers.get("x-annotation-client") != "local" or (origin and origin != expected):
                return JSONResponse({"detail": "Запрос изменения отклонён."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(ResearchError)
    def research_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409 if isinstance(exc, ConflictError) else 400)

    @app.exception_handler(KeyError)
    def missing(request, exc):
        return JSONResponse({"detail": exc.args[0]}, status_code=404)

    @app.get("/")
    def index():
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    # Separate GET-only demonstration. The annotation page/API never expose rankings.
    comparison = None
    if ws.stage == "validation" and (comparison_run is not None or comparison_archive is not None):
        raise ResearchError("Сравнение отключено в независимой разметке.")
    if comparison_run is not None or comparison_archive is not None:
        try:
            from .comparison import Comparison
        except ImportError:
            raise ResearchError('Установите зависимости: python -m pip install -e ".[experiment]"') from None
        comparison = Comparison(ws, comparison_run, comparison_archive)

    def get_comparison():
        nonlocal comparison
        if ws.stage == "validation":
            raise KeyError("Сравнение отключено в независимой разметке.")
        if comparison is None:
            try:
                from .comparison import Comparison
            except ImportError:
                raise ResearchError('Установите зависимости: python -m pip install -e ".[experiment]"') from None
            comparison = Comparison(ws)
        return comparison

    @app.get("/compare")
    def compare_page():
        if ws.stage == "validation":
            raise KeyError("Сравнение отключено в независимой разметке.")
        return FileResponse(ASSETS / "compare.html", media_type="text/html")

    @app.get("/compare.js")
    def compare_js():
        return FileResponse(ASSETS / "compare.js", media_type="application/javascript")

    @app.get("/api/compare")
    def compare_overview():
        return get_comparison().overview()

    @app.get("/api/compare/frozen/{qid}")
    def compare_frozen(qid: str):
        return get_comparison().frozen(qid)

    @app.get("/api/compare/live")
    def compare_live(q: str = Query(min_length=1, max_length=200)):
        return get_comparison().live(q)

    @app.get("/app.js")
    def js():
        return FileResponse(ASSETS / "app.js", media_type="application/javascript")

    @app.get("/style.css")
    def css():
        return FileResponse(ASSETS / "style.css", media_type="text/css")

    @app.get("/api/overview")
    def overview():
        summaries = {r["need_id"]: r for r in store.overview()}
        return {
            "version": __version__, "stage": ws.stage, "snapshot_sha256": ws.snapshot_hash,
            "dataset_sha256": ws.dataset_hash, "products": len(ws.products),
            "queries": sum(map(len, ws.queries.values())), "groups": ws.groups,
            "needs": [{"need_id": nid, "need_source": need["need_source"],
                       "information_need": need["information_need"], **summaries[nid]}
                      for nid, need in ws.needs.items()],
        }

    @app.get("/api/needs/{nid}")
    def need(nid: str):
        store.validate(nid)
        return {"need": ws.needs[nid], "queries": ws.queries[nid], "summary": store.summary(nid)}

    @app.get("/api/needs/{nid}/candidates")
    def candidates(nid: str, mode: Literal["pool", "catalog"] = "pool",
                   query: str = Query("", max_length=200), group: str = Query("", max_length=500),
                   label: Literal["all", "relevant", "not_relevant", "unknown", "unjudged"] = "all",
                   offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
        return store.list_candidates(nid, mode, query, group, label, offset, limit)

    @app.post("/api/needs/{nid}/quick-judgments")
    def quick_judgments(nid: str, body: BatchJudgment):
        return store.judge_many(nid, **body.model_dump())

    @app.post("/api/needs/{nid}/quick-judgments/{batch_id}/undo")
    def quick_undo(nid: str, batch_id: str):
        return store.undo_batch(nid, batch_id)

    @app.put("/api/needs/{nid}/judgments/{pid}")
    def judgment(nid: str, pid: str, body: Judgment):
        return {"judgment": store.judge(nid, pid, **body.model_dump()), "summary": store.summary(nid)}

    @app.post("/api/needs/{nid}/pins/{pid}")
    def pin(nid: str, pid: str):
        return {**store.pin(nid, pid), "summary": store.summary(nid)}

    @app.put("/api/needs/{nid}/review")
    def review(nid: str, body: Review):
        return store.review(nid, **body.model_dump())

    @app.get("/api/needs/{nid}/history")
    def history(nid: str):
        return {"events": store.history(nid)}

    @app.get("/api/export")
    def export():
        return Response(store.export(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{ws.stage}_annotations.zip"'})

    return app
