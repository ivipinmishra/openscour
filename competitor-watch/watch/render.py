"""Markdown to safe HTML. Reports are written by an LLM from web pages, so their HTML is never trusted."""

import markdown
import nh3


def render_markdown(text: str | None) -> str:
    html = markdown.markdown(text or "", extensions=["tables", "sane_lists"])
    return nh3.clean(html, url_schemes={"http", "https", "mailto"}, link_rel="noopener noreferrer nofollow")
