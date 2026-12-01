# Competitor Watch

A web app on top of OpenScour that watches your competitors' latest releases, pricing, promotions and offers on a schedule, compares them with yours using Claude, and sends a report with recommended actions. Everything is configured in the web UI and stored in Postgres.

## Start it

1. Start OpenScour from the repository root: `docker compose up -d`. It creates the `openscour` Docker network, which this app joins to reach the API at `http://api:8000`.
2. In this folder, copy `.env.example` to `.env` and set `APP_SECRET_KEY` (the command to generate one is in the file).
3. Start the app and its database:

   ```bash
   docker compose up -d --build
   ```

4. Open http://localhost:8080.

## Configure it in the UI

| Page | What you set |
|---|---|
| **Our company** | Products, pricing, current offers and positioning: what competitors are compared against |
| **Competitors** | Name, domains, and pages to watch directly (pricing, promotions, changelog). Pause or delete any time |
| **Topics** | What to search for about each competitor. `{competitor}` in the query is replaced by the name; each topic searches the whole web, only the competitor's sites, or news |
| **Settings** | Schedule (hourly, daily or weekly, in your time zone), how far back to look, search depth, the LLM (provider, model and API key, with a connection test), extra analyst instructions, and delivery to Slack and email |
| **Reports** | Every run with its report, run log and the sources found. **Run now** starts one immediately |

Changes take effect on the next run; saving Settings reschedules immediately.

## What a run does

1. Searches OpenScour for every enabled competitor × topic, then reads each competitor's watched pages.
2. Stores every source in Postgres and marks the ones not seen in earlier runs as **new**.
3. Sends your company profile and the sources to Claude, which writes: executive summary, what changed by competitor, a comparison table with you, threats and opportunities, and prioritized actions with owners and urgency, all cited.
4. Saves the report and posts the summary to Slack and/or emails the full report.

## The LLM

Choose the provider on the Settings page: **Claude API**, **Amazon Bedrock** (uses the server's AWS credentials), or any **OpenAI-compatible API** (OpenAI, Azure OpenAI, Groq, a local Ollama, …) with its base URL. Paste the API key there and press **Save and test LLM connection**.

The key is encrypted with `APP_SECRET_KEY` before it is stored in Postgres, and is never shown again (only its last 4 characters). If `APP_SECRET_KEY` changes, enter the key again. You can instead provide `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in `.env`; a key saved in the UI takes precedence.

## Secrets

Other secrets stay in `.env`, never in the database: `APP_SECRET_KEY`, `OPENSCOUR_API_KEY`, `SMTP_PASSWORD`, `POSTGRES_PASSWORD`. Set `UI_USERNAME` and `UI_PASSWORD` to require sign-in. Form submissions from other websites are rejected (Origin/Referer check); behind a reverse proxy that rewrites the Host header, list the public address in `ALLOWED_ORIGINS`, e.g. `https://watch.example.com`. Ports are bound to 127.0.0.1; put the app behind HTTPS and set a UI password before exposing it.

## Notes

- Runs one at a time, in a single process (the scheduler lives in the app), so don't run several replicas.
- Public search engines rate-limit heavy use. Keep the competitor × topic count reasonable, rely on watched pages for the important pages, and see "Known limitations" in the OpenScour README.
- Database: `postgresql://watch:<password>@localhost:5433/competitor_watch`. Tables are created on first start.
