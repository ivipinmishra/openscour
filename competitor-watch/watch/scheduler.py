"""Runs the watch on the schedule set on the Settings page. Rescheduled whenever settings are saved."""

from __future__ import annotations

import logging
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from watch.db import Settings, session
from watch.runner import run_scheduled

log = logging.getLogger(__name__)

JOB_ID = "competitor-watch"
scheduler = BackgroundScheduler()


def trigger_for(cfg: Settings) -> CronTrigger:
    tz = cfg.timezone or "UTC"
    if cfg.frequency == "hourly":
        return CronTrigger(minute=cfg.run_minute, timezone=tz)
    if cfg.frequency == "weekly":
        return CronTrigger(day_of_week=cfg.run_day_of_week, hour=cfg.run_hour, minute=cfg.run_minute, timezone=tz)
    return CronTrigger(hour=cfg.run_hour, minute=cfg.run_minute, timezone=tz)


def apply_schedule() -> None:
    with session() as s:
        cfg = s.get(Settings, 1)
    if scheduler.get_job(JOB_ID):
        scheduler.remove_job(JOB_ID)
    if cfg and cfg.schedule_enabled:
        scheduler.add_job(run_scheduled, trigger_for(cfg), id=JOB_ID, max_instances=1, coalesce=True)
        log.info("scheduled: next run at %s", next_run_time())
    else:
        log.info("schedule off")


def next_run_time() -> datetime | None:
    job = scheduler.get_job(JOB_ID)
    return job.next_run_time if job else None


def start() -> None:
    if not scheduler.running:
        scheduler.start()
    apply_schedule()


def stop() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
