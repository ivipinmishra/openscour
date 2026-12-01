"""Database connection and tables. Everything the UI configures, and every run's results, lives in Postgres."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql+psycopg://watch:watch@localhost:5432/competitor_watch")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Company(Base):
    """Your own company: what the competitors are compared against. A single row."""

    __tablename__ = "company"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    website: Mapped[str] = mapped_column(String(500), default="")
    products: Mapped[str] = mapped_column(Text, default="")
    pricing: Mapped[str] = mapped_column(Text, default="")
    current_offers: Mapped[str] = mapped_column(Text, default="")
    positioning: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Competitor(Base):
    __tablename__ = "competitor"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    website: Mapped[str] = mapped_column(String(500), default="")
    # One domain per line, e.g. rivalco.com. Searches with source "competitor sites" are limited to these.
    domains: Mapped[str] = mapped_column(Text, default="")
    # One URL per line: pricing, promotions or release-notes pages read directly on every run.
    watch_pages: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    def domain_list(self) -> list[str]:
        return _lines(self.domains)

    def watch_page_list(self) -> list[str]:
        return _lines(self.watch_pages)


class Topic(Base):
    """What to look for about every competitor, e.g. new releases, pricing, promotions."""

    __tablename__ = "topic"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    # {competitor} is replaced by the competitor's name.
    query_template: Mapped[str] = mapped_column(String(400))
    # competitor_sites: only the competitor's domains; web: the whole web; news: news results.
    source: Mapped[str] = mapped_column(String(20), default="web")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Settings(Base):
    """Schedule, search, analysis and delivery settings. A single row."""

    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Schedule
    schedule_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    frequency: Mapped[str] = mapped_column(String(20), default="daily")  # hourly | daily | weekly
    run_hour: Mapped[int] = mapped_column(Integer, default=8)
    run_minute: Mapped[int] = mapped_column(Integer, default=0)
    run_day_of_week: Mapped[str] = mapped_column(String(3), default="mon")
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    # Search
    openscour_url: Mapped[str] = mapped_column(String(500), default="http://localhost:8000")
    time_range: Mapped[str] = mapped_column(String(10), default="week")  # day | week | month | year
    search_depth: Mapped[str] = mapped_column(String(10), default="advanced")
    results_per_query: Mapped[int] = mapped_column(Integer, default=5)
    max_sources_per_competitor: Mapped[int] = mapped_column(Integer, default=15)
    language: Mapped[str] = mapped_column(String(10), default="")
    # Analysis
    llm_provider: Mapped[str] = mapped_column(String(20), default="anthropic")  # see watch.llm.PROVIDERS
    # Encrypted with APP_SECRET_KEY; never stored or shown in plain text.
    llm_api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    # OpenAI-compatible APIs only, e.g. https://api.openai.com/v1
    llm_base_url: Mapped[str] = mapped_column(String(500), default="")
    llm_model: Mapped[str] = mapped_column(String(100), default="claude-opus-5-5")
    aws_region: Mapped[str] = mapped_column(String(30), default="us-east-1")
    analysis_instructions: Mapped[str] = mapped_column(Text, default="")
    # Delivery
    app_base_url: Mapped[str] = mapped_column(String(500), default="http://localhost:8080")
    slack_webhook_url: Mapped[str] = mapped_column(String(500), default="")
    email_to: Mapped[str] = mapped_column(Text, default="")
    email_from: Mapped[str] = mapped_column(String(200), default="")
    smtp_host: Mapped[str] = mapped_column(String(200), default="")
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    smtp_username: Mapped[str] = mapped_column(String(200), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Run(Base):
    __tablename__ = "run"

    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String(20))  # manual | scheduled
    status: Mapped[str] = mapped_column(String(20), default="running")  # running | succeeded | failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    log: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    report: Mapped[str] = mapped_column(Text, default="")
    sources_count: Mapped[int] = mapped_column(Integer, default=0)
    new_sources_count: Mapped[int] = mapped_column(Integer, default=0)

    sources: Mapped[list[Source]] = relationship(back_populates="run", cascade="all, delete-orphan")


class Source(Base):
    """A passage found during a run. Kept so later runs can tell which findings are new."""

    __tablename__ = "source"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), index=True)
    competitor_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitor.id", ondelete="SET NULL"), nullable=True, index=True
    )
    competitor_name: Mapped[str] = mapped_column(String(200))
    topic: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    published_date: Mapped[str] = mapped_column(String(50), default="")
    is_new: Mapped[bool] = mapped_column(Boolean, default=True)

    run: Mapped[Run] = relationship(back_populates="sources")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


DEFAULT_TOPICS = [
    ("New releases", "{competitor} new product release launch announcement", "web"),
    ("Pricing", "{competitor} pricing plans price change", "competitor_sites"),
    ("Promotions and offers", "{competitor} promotion discount offer deal", "web"),
    ("News", "{competitor}", "news"),
]


# Columns added after the first release. create_all() only creates missing tables, not columns.
_ADDED_COLUMNS = [
    ("settings", "llm_api_key_encrypted", "TEXT NOT NULL DEFAULT ''"),
    ("settings", "llm_base_url", "VARCHAR(500) NOT NULL DEFAULT ''"),
]


def _add_missing_columns() -> None:
    with engine.begin() as conn:
        for table, column, ddl in _ADDED_COLUMNS:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}"))


@contextmanager
def session() -> Iterator[Session]:
    with SessionLocal() as s:
        yield s


def init_db() -> None:
    """Create tables and the single-row records on first start."""
    Base.metadata.create_all(engine)
    _add_missing_columns()
    with session() as s:
        if s.get(Company, 1) is None:
            s.add(Company(id=1))
        if s.get(Settings, 1) is None:
            s.add(
                Settings(
                    id=1,
                    openscour_url=os.environ.get("OPENSCOUR_BASE_URL", "http://localhost:8000"),
                    app_base_url=os.environ.get("APP_BASE_URL", "http://localhost:8080"),
                )
            )
        if s.scalar(select(Topic.id).limit(1)) is None:
            s.add_all(Topic(name=n, query_template=q, source=src) for n, q, src in DEFAULT_TOPICS)
        s.commit()
