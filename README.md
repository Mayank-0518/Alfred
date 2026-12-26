# Alfred

Alfred is a Telegram bot that plans your day in your own language. Type or send a voice note in Hindi, English,
Hinglish, Tamil, Kannada or any of the 11 core Indian languages ("kal 5 baje Chinese khana hai,
Indiranagar, ₹800 tak, 2 log"). It asks what it still needs, finds places, and, **only after you tap
Book**, phones the restaurant with an AI voice agent to book the table. Every morning it sends your plan as
text and a voice note. Built for the Sarvam Year-End Hackathon.

What it does:

- Understands typed and spoken requests in Indian languages, and code-mixed speech.
- Asks follow-up questions with tap-to-answer buttons.
- Finds places with OpenStreetMap (free, no key), ranks them with Prism, and says why ("0.8 km away, chinese, open at 17:00").
- Proposes a booking with an approval card. Nothing is dialled until you tap **Book** (or clearly say yes).
- Makes one phone call per approved booking, checks the result, and adds a confirmed table to your plan. If
  anything goes wrong it gives you the restaurant's number and a **Try another place** button.
- Keeps a day plan (meals, haircuts, errands, events) and warns about clashes.
- Sends a morning plan at your chosen time, with a spoken version.
- Reads a photo of an invitation or ticket and offers to add the event (you tap to add).

Commands: `/start`, `/plan`, `/plan_time 08:00`, `/plan_off`, `/language`, `/forget`, `/help`.

## Sarvam products used, and where

| Product | Job | Code |
| --- | --- | --- |
| Sarvam 105B | Planner model; also a direct `chat.completions` call that turns photo text into a dated plan item | `scripts/deploy_agent.py`, `app/photos.py` |
| Managed Agents (Cowork) | Runs planner sessions, function tools, follow-up questions (`clarify`) and web search | `app/agent.py`, `app/tools.py`, `agents/planner.md` |
| Dictate | Voice notes to clean text (clips and jobs) | `app/sarvam.py`, `app/handlers.py` |
| Saaras v4 | Fallback transcription when Dictate is overloaded | `app/sarvam.py` |
| Sarvam Prism | Typed approvals ("haan kar do"), ranking places, checking the call outcome | `app/bookings.py`, `app/places.py` |
| Mayura / Sarvam Translate | Fixed messages in the user's language and script, cached | `app/i18n.py`, `scripts/warm_translations.py` |
| Bulbul v4 Flash | Spoken morning plan (Ogg/Opus, Telegram's native voice note) | `app/plan.py`, `app/sarvam.py` |
| Voice Agents | The single booking call, its result webhook and analytics | `app/bookings.py`, `agents/caller.md` |
| Document AI | Reads invitations, tickets and slips | `app/photos.py` |
| Token Factory (Clef) | Grades the scripted test conversations | `scripts/run_evals.py` |
| Language identification | Picks the user's language and script | `app/sarvam.py` |

## How it works

One FastAPI service and one PostgreSQL database, both in Docker. Telegram and Sarvam post to three routes
that only save an event row and return 200; a worker in the same process does the work, so nothing is lost
on a restart. PostgreSQL is also the queue. The planner can only *propose* a booking; plain code checks the
saved approval, runs the gate (limits, allowlist, opening hours) and places exactly one call.

- [agents/planner.md](agents/planner.md) and [agents/caller.md](agents/caller.md): the two agents' instructions.

```
app/main.py      routes (/telegram, /calls/{token}, /healthz), starts the worker
app/worker.py    event queue, dispatcher, clock loop (morning plans, expiry, cleanup)
app/handlers.py  commands, limits, voice notes, button taps
app/agent.py     planner sessions and turns      app/tools.py     the planner's functions
app/bookings.py  approval, gate, call, result     app/places.py    OpenStreetMap places
app/plan.py      plan items, clashes, day plan    app/photos.py    photo to plan item
app/sarvam.py    Sarvam model APIs                app/i18n.py      templates and translations
app/telegram.py  Bot API
```

## Setup

You need Docker, [uv](https://docs.astral.sh/uv/), a Telegram account, and a Sarvam account. Place search uses
OpenStreetMap, which needs no key.

### 1. Create the Telegram bot

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, pick a name and a username.
2. Copy the token it gives you (`123456:ABC...`). That is `TELEGRAM_BOT_TOKEN`.
3. Make a random webhook secret: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. That is
   `TELEGRAM_WEBHOOK_SECRET`.

### 2. Fill `.env`

```bash
cp .env.example .env
```

Fill in the values as you go through the steps below. `.env` is git-ignored; never commit it.

### 3. Sarvam dashboard

1. Sign in to the Sarvam dashboard ([indus.sarvam.ai](https://indus.sarvam.ai/key-management)), create an API key and put it in
   `SARVAM_API_KEY` (used by every model API and by Managed Agents).
2. **Privacy, before any real user:** Settings → Workspace → Data policy → Model APIs → **No retention
   (0 days)**, and Settings → Organisation → General → turn **Model training** off. Neither is retroactive.
3. For calls (optional at first): in Voice Agents → Settings, create an API key (`SARVAM_VOICE_API_KEY`) and
   copy the org and workspace IDs (`SARVAM_ORG_ID`, `SARVAM_WORKSPACE_ID`). You also need a phone number
   (KYC) or your own telephony connection.

### 4. Place search

Nothing to set up: Nominatim and Overpass (OpenStreetMap) are free and need no key. OpenStreetMap has no
ratings or prices and few phone numbers, so while `APP_ENV=dev` a place without a listed number can still be
"called": every call goes to `CALL_TEST_NUMBER` anyway. With `APP_ENV=prod` only places with a listed number
can be booked by phone.

### 5. Start the database and the app

```bash
docker compose up -d --build
curl localhost:8000/healthz        # {"ok":true}
```

The app runs the database migrations on start. `uv sync` once on the host so the scripts below can run.

### 6. A public HTTPS address

Telegram and Sarvam must reach the app over HTTPS.

- **Quick tunnel (testing):** `docker run --rm --network day-planner_default cloudflare/cloudflared:latest
  tunnel --no-autoupdate --url http://app:8000` (or `cloudflared tunnel --url http://localhost:8000` if
  installed). Copy the `https://….trycloudflare.com` address into `PUBLIC_URL`. It changes on every
  restart; re-run step 7 when it does.
- **Named tunnel (stable):** create a tunnel in Cloudflare Zero Trust pointing at `http://app:8000`, put its
  token in `TUNNEL_TOKEN` and its hostname in `PUBLIC_URL`, then `docker compose --profile tunnel up -d`.

Restart the app after changing `.env`: `docker compose up -d app`.

### 7. Point Telegram at the app

```bash
uv run python -m scripts.set_webhook
```

It sets the webhook to `PUBLIC_URL/telegram` with your secret, registers the command menu and prints the
webhook info.

### 8. Deploy the planner agent

```bash
uv run python -m scripts.deploy_agent     # prints: created: agent_id=... version=1
```

Put the printed ID in `SARVAM_AGENT_ID` and restart the app (`docker compose up -d app`). Re-run it
whenever `agents/planner.md` or the tools change; it does nothing if nothing changed.

### 9. Translate the fixed messages

```bash
uv run python -m scripts.warm_translations
```

Translates every template into the 10 other core languages (and Roman-script Hindi) once, about a minute
per language. Missing translations are otherwise done on first use.

Now message your bot `/start`. Planning, search and the morning plan work without the phone agent.

### 10. The phone agent (booking calls)

1. Create the agent from [agents/caller.md](agents/caller.md) with the Voice Agents MCP server
   (`claude mcp add --transport http sarvam-voice-agents https://mcp.sarvam.ai/voice-agents`, then
   `configure_agent` and `commit`) or in the dashboard. The file has the greeting, instructions, input and
   output variables and settings, and the exact steps.
2. Fill `SARVAM_CALL_APP_ID`, `SARVAM_CALL_APP_VERSION`, `SARVAM_CONNECTION_ID` and `SARVAM_CALL_NUMBER`.
3. Enable calls **for yourself only, ringing your own phone**:

   ```dotenv
   APP_ENV=dev                       # outside prod every call goes to CALL_TEST_NUMBER, never the restaurant
   CALLS_ENABLED=true
   CALL_USER_ALLOWLIST=123456789     # your Telegram user ID (ask @userinfobot)
   CALL_TEST_NUMBER=+9198XXXXXXXX    # your phone, E.164
   ```

   Restart the app, ask the bot to book a table, tap **Book**, and play the restaurant. Only when that works
   end to end, set `APP_ENV=prod` so calls go to the restaurant's listed number.

### 11. Tests and evals

```bash
docker compose up -d db                 # creates the planner_test database on first start
uv run pytest -q                        # real PostgreSQL, fakes for every outside API; no message, no call
uv run ruff check .
```

`TEST_DATABASE_URL` picks another test database. The evals talk to the real planner and need
`SARVAM_API_KEY` and `SARVAM_AGENT_ID`. They fake Telegram, never
place a call, and grade 20 scripted conversations in five languages with Clef:

```bash
uv run alembic upgrade head             # against DATABASE_URL in .env
uv run python -m scripts.run_evals      # writes evals/results-<time>.csv
uv run python -m scripts.run_evals --only hi-01,kn-02
```

### 12. Deploy to a VM

Any small always-on Linux VM works (the clock loop must not sleep):

1. Install Docker, clone the repo and copy your `.env` (with `PUBLIC_URL` set to the final hostname). The
   database password in `compose.yaml` is for local use; change it there (both `POSTGRES_PASSWORD` and the
   app's `DATABASE_URL`) on a shared machine. The database port is bound to 127.0.0.1 only.
2. HTTPS: the named Cloudflare tunnel profile (no open ports), or Caddy in front of `127.0.0.1:8000`.
3. `docker compose up -d --build` (plus `--profile tunnel` if used), then steps 7–9 once.
4. Back up the database daily: `docker compose exec db pg_dump -U planner planner | gzip > backup.sql.gz`.

Or run only the `app` service anywhere that runs a container, with `DATABASE_URL` pointing at a managed
PostgreSQL. Run exactly one always-on replica: the event queue and clock assume a single process (no
autoscaling, no scale-to-zero), and deploys must stop the old container before starting the new one
(recreate, not rolling), or in-flight events run twice.

## Privacy

- Our database holds your Telegram chat ID, first name, language, home area, plans and bookings. `/forget`
  deletes all of it and your Sarvam planner sessions.
- Voice notes and photos are processed in memory and never stored by us. Call transcripts are read once to
  check the result and not saved. Logs hold IDs and timings, never message text or phone numbers.
- Sarvam never gets your Telegram ID. The restaurant hears only your first name, party size, date and time.
- **What Sarvam keeps:** the planner conversation lives in a Managed Agents session (one per day, deleted by
  `/forget`; old ones are deleted after 7 days). Model API inputs (speech, translation, Prism) are kept per
  the dashboard retention setting: set it to 0 days (step 3), otherwise Sarvam keeps them indefinitely.
  **Document AI keeps uploaded photos for 8–45 days** and this can't be changed. **Voice Agents keeps call
  recordings and transcripts** per the workspace's Voice Agents retention setting (at least 1 day), and
  `/forget` cannot delete calls already made.
- OpenStreetMap (Nominatim, Overpass) receives place search queries (what and where), not who asked.
