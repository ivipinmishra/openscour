"""The LLM that analyzes each run: Claude API, Amazon Bedrock, or any OpenAI-compatible API.

The API key can be entered on the Settings page, where it is stored encrypted with APP_SECRET_KEY,
or provided in the environment (ANTHROPIC_API_KEY / OPENAI_API_KEY). A key saved in the UI wins.
"""

from __future__ import annotations

import os

import anthropic
import httpx
from cryptography.fernet import Fernet, InvalidToken

from watch.db import Settings

PROVIDERS = {
    "anthropic": "Claude API",
    "bedrock": "Amazon Bedrock",
    "openai_compatible": "OpenAI-compatible API (OpenAI, Azure, Groq, Ollama, …)",
}
ENV_KEY = {"anthropic": "ANTHROPIC_API_KEY", "openai_compatible": "OPENAI_API_KEY"}
DEFAULT_MODEL = {"anthropic": "claude-opus-5-5", "bedrock": "claude-opus-5-5", "openai_compatible": "gpt-5"}


class LLMError(Exception):
    pass


# A cut-off report must fail the run: a successful run marks its sources as seen,
# so anything the report didn't get to would never be flagged as new again.
TRUNCATED = (
    "The model hit its output limit and the report was cut off. Lower 'Max sources per competitor' "
    "or the number of competitors/topics in Settings, or choose a model with a larger output limit."
)


# ---------- Key storage ----------


def _fernet() -> Fernet | None:
    secret = os.environ.get("APP_SECRET_KEY", "").strip()
    if not secret:
        return None
    try:
        return Fernet(secret.encode())
    except ValueError as e:
        raise LLMError("APP_SECRET_KEY is not a valid key. Generate one with the command in .env.example.") from e


def can_store_keys() -> bool:
    try:
        return _fernet() is not None
    except LLMError:
        return False


def encrypt(key: str) -> str:
    f = _fernet()
    if f is None:
        raise LLMError("Set APP_SECRET_KEY in .env to save API keys in the app.")
    return f.encrypt(key.encode()).decode()


def _decrypt(token: str) -> str:
    f = _fernet()
    if f is None:
        raise LLMError("A saved API key exists but APP_SECRET_KEY is not set, so it can't be read.")
    try:
        return f.decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise LLMError("The saved API key can't be decrypted: APP_SECRET_KEY changed. Enter the key again.") from e


def api_key(cfg: Settings) -> str:
    if cfg.llm_api_key_encrypted:
        return _decrypt(cfg.llm_api_key_encrypted)
    return os.environ.get(ENV_KEY.get(cfg.llm_provider, ""), "")


def key_status(cfg: Settings) -> str:
    """A short, safe description of where the key comes from, for the Settings page."""
    if cfg.llm_provider == "bedrock":
        return "Bedrock uses the server's AWS credentials; no API key needed."
    if cfg.llm_api_key_encrypted:
        try:
            k = _decrypt(cfg.llm_api_key_encrypted)
            return f"Saved in the app (ends with …{k[-4:]})."
        except LLMError as e:
            return str(e)
    env = ENV_KEY.get(cfg.llm_provider, "")
    if env and os.environ.get(env):
        return f"Using {env} from the environment."
    if cfg.llm_provider == "openai_compatible":
        return "No API key: fine for a local endpoint such as Ollama; hosted APIs need one."
    return "No API key yet."


def check_ready(cfg: Settings) -> None:
    """Raise LLMError if a run would fail for lack of credentials, before any searching is done."""
    if cfg.llm_provider == "bedrock":
        return
    if cfg.llm_provider == "openai_compatible":
        # The key is optional here: local servers such as Ollama don't use one.
        if not cfg.llm_base_url.strip():
            raise LLMError("Set the API base URL for the OpenAI-compatible provider in Settings.")
        api_key(cfg)  # still surfaces an undecryptable saved key
        return
    if not api_key(cfg):
        raise LLMError(f"No API key for {PROVIDERS.get(cfg.llm_provider, cfg.llm_provider)}. Add it in Settings.")


# ---------- Calls ----------


def complete(cfg: Settings, system: str, user: str, max_tokens: int = 16000) -> str:
    check_ready(cfg)
    if cfg.llm_provider == "openai_compatible":
        text = _openai_compatible(cfg, system, user, max_tokens)
    else:
        text = _claude(cfg, system, user, max_tokens)
    # An empty reply is not a report: failing the run keeps its sources counted as new.
    if not text.strip():
        raise LLMError("The model returned an empty response.")
    return text


def test_connection(cfg: Settings) -> str:
    reply = complete(cfg, "Reply with exactly: OK", "Connection test.", max_tokens=4000)
    return reply.strip()[:100] or "(empty reply)"


def _claude(cfg: Settings, system: str, user: str, max_tokens: int) -> str:
    model = cfg.llm_model.strip() or DEFAULT_MODEL[cfg.llm_provider]
    if cfg.llm_provider == "bedrock":
        client: anthropic.Anthropic = anthropic.AnthropicBedrockMantle(aws_region=cfg.aws_region)  # type: ignore[assignment]
        if not model.startswith("anthropic."):
            model = f"anthropic.{model}"
    else:
        client = anthropic.Anthropic(api_key=api_key(cfg))
    try:
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            output_config={"effort": "medium"},
            messages=[{"role": "user", "content": user}],
        )
    except anthropic.AuthenticationError as e:
        raise LLMError("The API key was rejected. Check it in Settings.") from e
    except anthropic.APIError as e:
        raise LLMError(f"Claude request failed: {e}") from e
    if response.stop_reason == "refusal":
        raise LLMError("The model declined the request.")
    if response.stop_reason == "max_tokens":
        raise LLMError(TRUNCATED)
    return "".join(b.text for b in response.content if b.type == "text").strip()


def _openai_compatible(cfg: Settings, system: str, user: str, max_tokens: int) -> str:
    url = cfg.llm_base_url.strip().rstrip("/") + "/chat/completions"
    body = {
        "model": cfg.llm_model.strip() or DEFAULT_MODEL["openai_compatible"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_completion_tokens": max_tokens,
    }
    key = api_key(cfg)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        resp = httpx.post(url, json=body, headers=headers, timeout=300)
    except httpx.HTTPError as e:
        raise LLMError(f"Could not reach {url}: {e}") from e
    if resp.status_code in (401, 403):
        if key:
            raise LLMError("The API key was rejected. Check it in Settings.")
        raise LLMError("This endpoint needs an API key; add it in Settings.")
    if resp.status_code >= 400:
        raise LLMError(f"LLM request failed ({resp.status_code}): {resp.text[:300]}")
    try:
        choice = resp.json()["choices"][0]
        message = choice["message"]
        content = (message.get("content") or "").strip()
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise LLMError(f"Unexpected response from {url}") from e
    if message.get("refusal"):
        raise LLMError(f"The model declined the request: {str(message['refusal'])[:200]}")
    if choice.get("finish_reason") == "length":
        raise LLMError(TRUNCATED)
    if choice.get("finish_reason") == "content_filter":
        raise LLMError("The model's content filter stopped the response.")
    return content
