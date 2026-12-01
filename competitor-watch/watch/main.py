"""Web UI: configure your company, competitors, topics, schedule and delivery; run the watch and read reports."""

from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy import desc, func, select

from watch import llm, runner, scheduler
from watch.db import Company, Competitor, Run, Settings, Source, Topic, init_db, session
from watch.render import render_markdown

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

HERE = Path(__file__).parent
TOPIC_SOURCES = {"web": "Whole web", "competitor_sites": "Competitor sites only", "news": "News"}

# Optional sign-in. Set both to require HTTP Basic auth on every page.
UI_USERNAME = os.environ.get("UI_USERNAME", "")
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")
_basic = HTTPBasic(auto_error=False)


def require_login(request: Request, creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if not (UI_USERNAME and UI_PASSWORD) or request.url.path == "/healthz":
        return
    ok = (
        creds is not None
        and secrets.compare_digest(creds.username.encode(), UI_USERNAME.encode())
        and secrets.compare_digest(creds.password.encode(), UI_PASSWORD.encode())
    )
    if not ok:
        raise HTTPException(401, "Sign in required", headers={"WWW-Authenticate": "Basic"})


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    _fail_interrupted_runs()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="Competitor Watch", lifespan=lifespan, dependencies=[Depends(require_login)])
# Extra origins allowed to submit forms, for a reverse proxy that rewrites the Host header.
# Comma-separated, e.g. https://watch.example.com
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@app.middleware("http")
async def reject_cross_site_posts(request: Request, call_next):
    """CSRF protection: a form post must come from this app's own pages.

    Browsers send Origin (or at least Referer) on cross-site form posts, and send saved Basic-auth
    credentials with them, so without this check any website could change settings or run a
    connection test that sends the saved API key to an address of its choosing.
    """
    if request.method not in SAFE_METHODS:
        source = request.headers.get("origin") or request.headers.get("referer")
        if source is not None and not _same_origin(request, source):
            return PlainTextResponse("Cross-site request blocked.", status_code=403)
    return await call_next(request)


def _same_origin(request: Request, source: str) -> bool:
    from urllib.parse import urlsplit

    if source == "null":
        return False
    parts = urlsplit(source)
    origin = f"{parts.scheme}://{parts.netloc}"
    return parts.netloc == request.headers.get("host", "") or origin in ALLOWED_ORIGINS


app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["md"] = lambda text: Markup(render_markdown(text))
templates.env.globals["TOPIC_SOURCES"] = TOPIC_SOURCES


def _fail_interrupted_runs() -> None:
    """A run still marked running at startup was cut off by a restart."""
    with session() as s:
        for run in s.scalars(select(Run).where(Run.status == "running")):
            run.status = "failed"
            run.error = "Interrupted: the app restarted during this run."
        s.commit()


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("flash", request.query_params.get("msg", ""))
    ctx.setdefault("error", request.query_params.get("err", ""))
    return templates.TemplateResponse(request, name, ctx)


def back(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    from urllib.parse import urlencode

    q = urlencode({k: v for k, v in {"msg": msg, "err": err}.items() if v})
    return RedirectResponse(f"{path}?{q}" if q else path, status_code=303)


# ---------- Dashboard ----------


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with session() as s:
        cfg = s.get(Settings, 1)
        company = s.get(Company, 1)
        n_comp = s.scalar(select(func.count()).select_from(Competitor).where(Competitor.enabled)) or 0
        n_topics = s.scalar(select(func.count()).select_from(Topic).where(Topic.enabled)) or 0
        runs = list(s.scalars(select(Run).order_by(desc(Run.id)).limit(10)))
        latest = s.scalar(select(Run).where(Run.status == "succeeded").order_by(desc(Run.id)).limit(1))
    return page(
        request, "dashboard.html", cfg=cfg, company=company, n_comp=n_comp, n_topics=n_topics, runs=runs,
        latest=latest, next_run=scheduler.next_run_time(), running=runner.is_running(),
    )  # fmt: skip


@app.post("/run")
def run_now():
    try:
        run_id = runner.start_run_in_background("manual")
    except runner.RunAlreadyActive:
        return back("/", err="A run is already in progress.")
    return back(f"/runs/{run_id}", msg="Run started. This page refreshes until it finishes.")


# ---------- Our company ----------


@app.get("/company", response_class=HTMLResponse)
def company_form(request: Request):
    with session() as s:
        company = s.get(Company, 1)
    return page(request, "company.html", company=company)


@app.post("/company")
def company_save(
    name: str = Form(""),
    website: str = Form(""),
    products: str = Form(""),
    pricing: str = Form(""),
    current_offers: str = Form(""),
    positioning: str = Form(""),
):
    with session() as s:
        c = s.get(Company, 1)
        assert c is not None
        c.name, c.website, c.products = name.strip(), website.strip(), products
        c.pricing, c.current_offers, c.positioning = pricing, current_offers, positioning
        s.commit()
    return back("/company", msg="Saved.")


# ---------- Competitors ----------


@app.get("/competitors", response_class=HTMLResponse)
def competitors_list(request: Request):
    with session() as s:
        items = list(s.scalars(select(Competitor).order_by(Competitor.name)))
    return page(request, "competitors.html", items=items)


@app.get("/competitors/new", response_class=HTMLResponse)
def competitor_new(request: Request):
    return page(request, "competitor_form.html", item=None)


@app.get("/competitors/{cid}", response_class=HTMLResponse)
def competitor_edit(request: Request, cid: int):
    with session() as s:
        item = s.get(Competitor, cid)
    if item is None:
        raise HTTPException(404)
    return page(request, "competitor_form.html", item=item)


@app.post("/competitors/save")
def competitor_save(
    id: int | None = Form(None),
    name: str = Form(...),
    website: str = Form(""),
    domains: str = Form(""),
    watch_pages: str = Form(""),
    notes: str = Form(""),
    enabled: bool = Form(False),
):
    if not name.strip():
        return back("/competitors/new", err="Name is required.")
    with session() as s:
        item = s.get(Competitor, id) if id else Competitor()
        if item is None:
            raise HTTPException(404)
        item.name, item.website, item.notes, item.enabled = name.strip(), website.strip(), notes, enabled
        item.domains = "\n".join(_clean_domains(domains))
        item.watch_pages = "\n".join(u.strip() for u in watch_pages.splitlines() if u.strip().startswith("http"))
        s.add(item)
        s.commit()
    return back("/competitors", msg=f"Saved {name.strip()}.")


@app.post("/competitors/{cid}/delete")
def competitor_delete(cid: int):
    with session() as s:
        item = s.get(Competitor, cid)
        if item:
            s.delete(item)
            s.commit()
    return back("/competitors", msg="Deleted.")


def _clean_domains(text: str) -> list[str]:
    out = []
    for raw in text.replace(",", "\n").splitlines():
        d = raw.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
        if d and d not in out:
            out.append(d)
    return out


# ---------- Topics ----------


@app.get("/topics", response_class=HTMLResponse)
def topics_list(request: Request):
    with session() as s:
        items = list(s.scalars(select(Topic).order_by(Topic.id)))
    return page(request, "topics.html", items=items)


@app.post("/topics/save")
def topic_save(
    id: int | None = Form(None),
    name: str = Form(...),
    query_template: str = Form(...),
    source: str = Form("web"),
    enabled: bool = Form(False),
):
    if not name.strip() or not query_template.strip():
        return back("/topics", err="Name and query are required.")
    if source not in TOPIC_SOURCES:
        return back("/topics", err="Unknown source.")
    with session() as s:
        item = s.get(Topic, id) if id else Topic()
        if item is None:
            raise HTTPException(404)
        item.name, item.query_template, item.source, item.enabled = (
            name.strip(), query_template.strip(), source, enabled,
        )  # fmt: skip
        s.add(item)
        s.commit()
    return back("/topics", msg=f"Saved topic {name.strip()}.")


@app.post("/topics/{tid}/delete")
def topic_delete(tid: int):
    with session() as s:
        item = s.get(Topic, tid)
        if item:
            s.delete(item)
            s.commit()
    return back("/topics", msg="Deleted.")


# ---------- Settings ----------


@app.get("/settings", response_class=HTMLResponse)
def settings_form(request: Request):
    with session() as s:
        cfg = s.get(Settings, 1)
    assert cfg is not None
    env = {
        "SMTP_PASSWORD": bool(os.environ.get("SMTP_PASSWORD")),
        "OPENSCOUR_API_KEY": bool(os.environ.get("OPENSCOUR_API_KEY")),
    }
    return page(
        request, "settings.html", cfg=cfg, env=env, next_run=scheduler.next_run_time(),
        providers=llm.PROVIDERS, default_models=llm.DEFAULT_MODEL,
        key_status=llm.key_status(cfg), can_store_keys=llm.can_store_keys(),
    )  # fmt: skip


@app.post("/settings")
def settings_save(
    request: Request,
    schedule_enabled: bool = Form(False),
    frequency: str = Form("daily"),
    run_hour: int = Form(8),
    run_minute: int = Form(0),
    run_day_of_week: str = Form("mon"),
    timezone: str = Form("UTC"),
    openscour_url: str = Form(...),
    time_range: str = Form("week"),
    search_depth: str = Form("advanced"),
    results_per_query: int = Form(5),
    max_sources_per_competitor: int = Form(15),
    language: str = Form(""),
    llm_provider: str = Form("anthropic"),
    llm_model: str = Form(""),
    llm_api_key: str = Form(""),
    clear_api_key: bool = Form(False),
    llm_base_url: str = Form(""),
    aws_region: str = Form("us-east-1"),
    analysis_instructions: str = Form(""),
    app_base_url: str = Form(""),
    slack_webhook_url: str = Form(""),
    email_to: str = Form(""),
    email_from: str = Form(""),
    smtp_host: str = Form(""),
    smtp_port: int = Form(587),
    smtp_username: str = Form(""),
):
    try:
        ZoneInfo(timezone.strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return back("/settings", err=f"Unknown time zone '{timezone}'. Use a name like Asia/Kolkata or UTC.")
    checks = [
        (frequency in {"hourly", "daily", "weekly"}, "frequency"),
        (run_day_of_week in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}, "day of week"),
        (0 <= run_hour <= 23 and 0 <= run_minute <= 59, "time"),
        (time_range in {"", "day", "week", "month", "year"}, "time range"),
        (search_depth in {"basic", "advanced"}, "search depth"),
        (1 <= results_per_query <= 20, "results per query (1-20)"),
        (1 <= max_sources_per_competitor <= 50, "sources per competitor (1-50)"),
        (llm_provider in llm.PROVIDERS, "LLM provider"),
        (not llm_base_url.strip() or llm_base_url.strip().startswith(("http://", "https://")), "API base URL"),
        (openscour_url.startswith(("http://", "https://")), "OpenScour URL"),
    ]
    for ok, label in checks:
        if not ok:
            return back("/settings", err=f"Invalid {label}.")

    with session() as s:
        cfg = s.get(Settings, 1)
        assert cfg is not None
        # A key is tied to the provider and endpoint it was entered for.
        endpoint_changed = cfg.llm_provider != llm_provider or cfg.llm_base_url.strip() != llm_base_url.strip()
        for key, value in dict(
            schedule_enabled=schedule_enabled, frequency=frequency, run_hour=run_hour, run_minute=run_minute,
            run_day_of_week=run_day_of_week, timezone=timezone.strip() or "UTC", openscour_url=openscour_url.strip(),
            time_range=time_range, search_depth=search_depth, results_per_query=results_per_query,
            max_sources_per_competitor=max_sources_per_competitor, language=language.strip(),
            llm_provider=llm_provider, llm_model=llm_model.strip() or llm.DEFAULT_MODEL[llm_provider],
            llm_base_url=llm_base_url.strip(), aws_region=aws_region.strip(),
            analysis_instructions=analysis_instructions, app_base_url=app_base_url.strip(),
            slack_webhook_url=slack_webhook_url.strip(), email_to=email_to, email_from=email_from.strip(),
            smtp_host=smtp_host.strip(), smtp_port=smtp_port, smtp_username=smtp_username.strip(),
        ).items():  # fmt: skip
            setattr(cfg, key, value)
        if llm_api_key.strip():
            # A key pasted now wins over "remove the saved key".
            try:
                cfg.llm_api_key_encrypted = llm.encrypt(llm_api_key.strip())
            except llm.LLMError as e:
                return back("/settings", err=str(e))
        elif clear_api_key or endpoint_changed:
            # A key belongs to one provider; never send it to another.
            cfg.llm_api_key_encrypted = ""
        s.commit()
    scheduler.apply_schedule()
    if request.query_params.get("test_llm"):
        return _test_llm()
    return back("/settings", msg="Saved. The schedule has been updated.")


def _test_llm() -> RedirectResponse:
    """Send a tiny request with the saved LLM settings, to check the key and model before a run."""
    with session() as s:
        cfg = s.get(Settings, 1)
    assert cfg is not None
    try:
        reply = llm.test_connection(cfg)
    except llm.LLMError as e:
        return back("/settings", err=f"LLM test failed: {e}")
    return back("/settings", msg=f"LLM connection works ({llm.PROVIDERS[cfg.llm_provider]}, {cfg.llm_model}): {reply}")


# ---------- Runs and reports ----------


@app.get("/runs", response_class=HTMLResponse)
def runs_list(request: Request):
    with session() as s:
        runs = list(s.scalars(select(Run).order_by(desc(Run.id)).limit(100)))
    return page(request, "runs.html", runs=runs, running=runner.is_running())


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(request: Request, run_id: int):
    with session() as s:
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404)
        sources = list(s.scalars(select(Source).where(Source.run_id == run_id).order_by(Source.id)))
    return page(request, "run.html", run=run, sources=sources)


@app.post("/runs/{run_id}/delete")
def run_delete(run_id: int):
    with session() as s:
        run = s.get(Run, run_id)
        if run and run.status != "running":
            s.delete(run)
            s.commit()
    return back("/runs", msg="Report deleted.")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


def run() -> None:
    import uvicorn

    # One worker: the scheduler lives in the process, and more workers would each run it.
    uvicorn.run(
        "watch.main:app", host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), workers=1
    )
