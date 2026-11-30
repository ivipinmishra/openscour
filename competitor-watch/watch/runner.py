"""One watch run: search every competitor for every topic, read watch pages, analyze with Claude, deliver."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass

import httpx
from sqlalchemy import select

from watch import llm, notify
from watch.db import Company, Competitor, Run, Settings, Source, Topic, now, session

log = logging.getLogger(__name__)

# One run at a time: overlapping runs would double the load on the search engines.
_run_lock = threading.Lock()

# Pause between searches, so a run doesn't look like a burst to the search engines.
SEARCH_PAUSE_SECONDS = float(os.environ.get("SEARCH_PAUSE_SECONDS", "1.5"))
RETRY_PAUSE_SECONDS = 10.0

SYSTEM_PROMPT = """You are a competitive intelligence analyst. You compare competitors' latest releases, \
pricing, promotions and offers with our company's, and recommend quick, concrete actions.

Use only the numbered sources for facts about competitors, and cite them inline like [3]. \
Sources marked NEW were not seen in earlier runs; focus on them. If the sources show nothing \
meaningful for a competitor, say so in one line rather than padding. Never invent prices, dates or offers.

Write the report in Markdown with these sections:
## Executive summary
3-5 bullets: the most important changes and what they mean for us.
## What changed, by competitor
For each competitor: new releases, pricing changes, promotions and offers, with dates when known.
## Comparison with us
A table: competitor | their move | our current position | gap or advantage.
## Threats and opportunities
## Recommended actions
A numbered list, most urgent first. For each: the action, why (with citations), suggested owner \
(e.g. Marketing, Sales, Product, Pricing) and urgency (today / this week / this month)."""


@dataclass
class Found:
    competitor_id: int
    competitor_name: str
    topic: str
    title: str
    url: str
    content: str
    published_date: str
    # New for this competitor: the same URL can be new for one competitor and old for another.
    is_new: bool = True


class RunAlreadyActive(Exception):
    pass


class CollectionFailed(Exception):
    """Every request to OpenScour failed: an outage, not a quiet week."""


@dataclass
class Collected:
    found: list[Found]
    requests: int = 0  # searches and watched-page reads sent to OpenScour
    failed: int = 0


def start_run_in_background(trigger: str) -> int:
    """Create a run record and execute it on a thread. Raises RunAlreadyActive if one is running."""
    if not _run_lock.acquire(blocking=False):
        raise RunAlreadyActive()
    try:
        with session() as s:
            run = Run(trigger=trigger)
            s.add(run)
            s.commit()
            run_id = run.id
    except Exception:
        _run_lock.release()
        raise
    threading.Thread(target=_execute_locked, args=(run_id,), daemon=True, name=f"run-{run_id}").start()
    return run_id


def run_scheduled() -> None:
    try:
        start_run_in_background("scheduled")
    except RunAlreadyActive:
        log.warning("scheduled run skipped: another run is still active")


def is_running() -> bool:
    return _run_lock.locked()


def _execute_locked(run_id: int) -> None:
    try:
        execute(run_id)
    finally:
        _run_lock.release()


def execute(run_id: int) -> None:
    lines: list[str] = []

    def note(msg: str) -> None:
        log.info("run %s: %s", run_id, msg)
        lines.append(f"{now():%H:%M:%S} {msg}")
        with session() as s:
            run = s.get(Run, run_id)
            if run:
                run.log = "\n".join(lines)
                s.commit()

    try:
        with session() as s:
            cfg = s.get(Settings, 1)
            company = s.get(Company, 1)
            competitors = list(s.scalars(select(Competitor).where(Competitor.enabled).order_by(Competitor.name)))
            topics = list(s.scalars(select(Topic).where(Topic.enabled).order_by(Topic.id)))
        assert cfg is not None and company is not None

        if not competitors:
            raise ValueError("No enabled competitors. Add one on the Competitors page.")
        if not topics:
            raise ValueError("No enabled topics. Add one on the Topics page.")

        # Fail before searching, so a missing key doesn't spend search-engine quota.
        llm.check_ready(cfg)

        note(f"{len(competitors)} competitors, {len(topics)} topics")
        collected = _collect(cfg, competitors, topics, note)
        found = collected.found
        if collected.requests and collected.failed == collected.requests:
            raise CollectionFailed(
                f"All {collected.requests} requests to OpenScour failed, so nothing was searched. "
                f"Check that it is running at {cfg.openscour_url} and that its search engines are answering "
                "(/health/ready), then run again."
            )
        warning = (
            f"> **Incomplete data:** {collected.failed} of {collected.requests} searches or watched pages failed "
            "(see the run log), so some competitor activity may be missing from this report.\n\n"
            if collected.failed
            else ""
        )
        _mark_new(found)
        new_count = sum(f.is_new for f in found)
        note(f"{len(found)} sources, {new_count} new since earlier runs")

        # Save the findings before the analysis, so they are kept even if the analysis fails.
        with session() as s:
            run = s.get(Run, run_id)
            assert run is not None
            # A competitor deleted while this run was searching: keep its findings, unlinked.
            ids = {f.competitor_id for f in found}
            existing = set(s.scalars(select(Competitor.id).where(Competitor.id.in_(ids)))) if ids else set()
            run.sources = [
                Source(
                    competitor_id=f.competitor_id if f.competitor_id in existing else None,
                    competitor_name=f.competitor_name,
                    topic=f.topic,
                    title=f.title,
                    url=f.url,
                    content=f.content,
                    published_date=f.published_date,
                    is_new=f.is_new,
                )
                for f in found
            ]
            run.sources_count = len(found)
            run.new_sources_count = new_count
            s.commit()

        if not found:
            report = (
                "No sources were found for any competitor. Check that OpenScour is reachable "
                "and its search engines are answering (`/health/ready`)."
            )
        else:
            note(f"analyzing with {cfg.llm_provider} / {cfg.llm_model}")
            report = _analyze(cfg, company, competitors, found)

        with session() as s:
            run = s.get(Run, run_id)
            assert run is not None
            run.report = warning + report
            run.status = "succeeded"
            run.finished_at = now()
            s.commit()
        note("report saved")

        for err in notify.deliver(cfg, run_id, warning + report, len(found), new_count):
            note(f"delivery failed: {err}")
        note("done")
    except Exception as e:
        log.exception("run %s failed", run_id)
        lines.append(f"{now():%H:%M:%S} failed: {e}")
        with session() as s:
            run = s.get(Run, run_id)
            if run:
                run.status = "failed"
                run.error = f"{type(e).__name__}: {e}"
                run.log = "\n".join(lines)
                run.finished_at = now()
                s.commit()


def _collect(cfg: Settings, competitors: list[Competitor], topics: list[Topic], note) -> Collected:
    headers = {}
    if key := os.environ.get("OPENSCOUR_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    base = cfg.openscour_url.rstrip("/")
    out = Collected(found=[])

    with httpx.Client(base_url=base, headers=headers, timeout=90) as client:
        for comp in competitors:
            per_comp: dict[str, Found] = {}

            for topic in topics:
                body = _search_body(cfg, comp, topic)
                if body is None:
                    note(f"{comp.name} / {topic.name}: skipped (no domains set for 'competitor sites')")
                    continue
                out.requests += 1
                try:
                    results = _search_with_retry(client, body)
                except (httpx.HTTPError, ValueError) as e:
                    out.failed += 1
                    note(f"{comp.name} / {topic.name}: search failed ({e})")
                    continue
                note(f"{comp.name} / {topic.name}: {len(results)} results")
                for r in results:
                    if r["url"] not in per_comp:
                        per_comp[r["url"]] = Found(
                            comp.id, comp.name, topic.name, r.get("title", ""), r["url"],
                            r.get("content", ""), r.get("published_date") or "",
                        )  # fmt: skip
                time.sleep(SEARCH_PAUSE_SECONDS)

            if pages := comp.watch_page_list():
                pages = pages[:20]
                query = _extract_query(topics)
                # Each watched page counts on its own, so one unreadable page shows up as incomplete data.
                out.requests += len(pages)
                try:
                    resp = client.post("/extract", json={"urls": pages, "query": query, "chunks_per_source": 4})
                    resp.raise_for_status()
                    data = resp.json()
                    for r in data.get("results", []):
                        # Watch pages are read on every run; they replace any search hit for the same URL.
                        per_comp[r["url"]] = Found(
                            comp.id, comp.name, "Watched page", r["url"], r["url"], r.get("raw_content", ""), ""
                        )
                    failed_pages = data.get("failed_results", [])
                    out.failed += len(failed_pages)
                    for r in failed_pages:
                        note(f"{comp.name}: could not read {r['url']} ({r['error']})")
                    note(f"{comp.name}: read {len(data.get('results', []))} watched pages")
                except (httpx.HTTPError, ValueError) as e:
                    out.failed += len(pages)
                    note(f"{comp.name}: reading watched pages failed ({e})")

            # Watched pages first, then search hits in the order found.
            ordered = sorted(per_comp.values(), key=lambda f: f.topic != "Watched page")
            out.found.extend(ordered[: cfg.max_sources_per_competitor])

    return out


# OpenScour rejects queries longer than this.
MAX_QUERY_CHARS = 400


def _extract_query(topics: list[Topic]) -> str:
    """Topic names joined into one relevance query for watched pages, kept within OpenScour's limit."""
    query = ""
    for name in (t.name.strip() for t in topics):
        candidate = f"{query} {name}".strip()
        if len(candidate) > MAX_QUERY_CHARS:
            break
        query = candidate
    # A single topic name longer than the limit on its own: cut it at a word boundary.
    if not query and topics:
        query = topics[0].name.strip()[:MAX_QUERY_CHARS].rsplit(" ", 1)[0]
    return query


def _search_with_retry(client: httpx.Client, body: dict) -> list[dict]:
    """Search, retrying once after a pause when the search engines are rate-limiting (502/429/503)."""
    for attempt in range(2):
        resp = client.post("/search", json=body)
        if resp.status_code in (429, 502, 503) and attempt == 0:
            time.sleep(RETRY_PAUSE_SECONDS)
            continue
        resp.raise_for_status()
        return resp.json().get("results", [])
    return []


def _search_body(cfg: Settings, comp: Competitor, topic: Topic) -> dict | None:
    body: dict = {
        "query": topic.query_template.replace("{competitor}", comp.name)[:MAX_QUERY_CHARS],
        "search_depth": cfg.search_depth,
        "max_results": cfg.results_per_query,
        "topic": "news" if topic.source == "news" else "general",
    }
    if cfg.time_range:
        body["time_range"] = cfg.time_range
    if cfg.language:
        body["language"] = cfg.language
    if topic.source == "competitor_sites":
        domains = comp.domain_list()
        if not domains:
            return None
        body["include_domains"] = domains
    return body


def _mark_new(found: list[Found]) -> None:
    """Set is_new on each finding: its URL wasn't seen for that same competitor in any earlier successful run."""
    if not found:
        return
    with session() as s:
        seen = set(
            s.execute(
                select(Source.competitor_id, Source.url)
                .join(Run)
                .where(Run.status == "succeeded", Source.url.in_({f.url for f in found}))
            ).all()
        )
    for f in found:
        f.is_new = (f.competitor_id, f.url) not in seen


def _analyze(cfg: Settings, company: Company, competitors: list[Competitor], found: list[Found]) -> str:
    ours = (
        "\n".join(
            f"{label}: {value.strip()}"
            for label, value in [
                ("Company", company.name),
                ("Website", company.website),
                ("Products", company.products),
                ("Pricing", company.pricing),
                ("Current offers and promotions", company.current_offers),
                ("Positioning", company.positioning),
            ]
            if value and value.strip()
        )
        or "(Our company details have not been filled in.)"
    )

    blocks = []
    n = 0
    for comp in competitors:
        mine = [f for f in found if f.competitor_id == comp.id]
        header = f"### {comp.name}" + (f"\nNotes: {comp.notes.strip()}" if comp.notes.strip() else "")
        if not mine:
            blocks.append(f"{header}\n(no sources found)")
            continue
        items = []
        for f in mine:
            n += 1
            tag = "NEW" if f.is_new else "seen before"
            date = f", published {f.published_date}" if f.published_date else ""
            items.append(f"[{n}] ({f.topic}; {tag}{date}) {f.title}\nURL: {f.url}\n{f.content.strip()[:3000]}")
        blocks.append(header + "\n\n" + "\n\n".join(items))

    user = f"# Our company\n{ours}\n\n# Competitor sources\n\n" + "\n\n".join(blocks)
    if cfg.analysis_instructions.strip():
        user += f"\n\n# Additional instructions\n{cfg.analysis_instructions.strip()}"

    text = llm.complete(cfg, SYSTEM_PROMPT, user)

    sources = "\n".join(
        f"{i}. [{f.title or f.url}]({f.url}) — {f.competitor_name}, {f.topic}{' · NEW' if f.is_new else ''}"
        for i, f in enumerate(found, start=1)
    )
    return f"{text}\n\n## Sources\n\n{sources}"
