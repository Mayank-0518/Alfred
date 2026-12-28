# Alfred

Alfred is a Telegram assistant that plans your day in your own language and **makes phone calls for you**.
Type or send a voice note in Hindi, English, Hinglish, Kannada, Tamil or any of the 11 major Indian
languages: *"kal raat 8 baje do logon ke liye Chinese dinner, Indiranagar mein"*. Alfred asks what it still
needs, finds places nearby, and, **only after you tap a button**, has an AI voice agent phone the place: to
book a table, a haircut or an appointment, cancel or move a booking, or just ask a question ("is the iPhone
16 in stock?"). Every morning it sends your plan as a message and a voice note.

Built on Sarvam AI for the Sarvam Year-End Hackathon. Try it on Telegram: **[@alfredmk_bot](https://t.me/alfredmk_bot)**.

- [Using Alfred](#using-alfred)
- [Sarvam products used](#sarvam-products-used)
- [How it works](#how-it-works)
- [Run your own Alfred](#run-your-own-alfred)
- [Day-to-day operations](#day-to-day-operations)
- [Troubleshooting](#troubleshooting)
- [Tests and evals](#tests-and-evals)
- [Costs](#costs)
- [Privacy](#privacy)

---

## Using Alfred

### Getting started

1. Open **[@alfredmk_bot](https://t.me/alfredmk_bot)** in Telegram and tap **Start** (or send `/start`).
2. Alfred introduces itself and asks which area you usually plan around. Reply with your neighbourhood and
   city, for example `Indiranagar, Bengaluru` or `Hoskote, Bengaluru`. Alfred remembers it.
3. Ask for what you want, in text or as a voice note.

You never need exact commands for planning: just talk to it.

### What you can ask

| You say | Alfred does |
| --- | --- |
| "Chinese dinner tomorrow at 8 for 2 in Indiranagar" | Finds Chinese places nearby, asks you to pick one, then offers to call and book |
| "Kal shaam 6 baje haircut" (voice note) | Finds barbers or salons nearby and adds the haircut to your plan; no call needed |
| "I want to eat Andhra style biryani" | Asks when and for how many, then searches |
| "What's my plan for tomorrow?" | Lists tomorrow's plan |
| "Move the haircut to 7" | Changes the plan item |
| "Cancel dinner" (a table booked by Alfred) | Offers to **phone the restaurant to cancel** |
| "Move my dinner to Monday 8 PM" (a booked table) | Offers to **phone the restaurant to move it** |
| "Book a haircut at Cloud 9 tomorrow at 6" | Offers to **phone the salon to book the appointment** |
| "Call Croma Indiranagar and ask if the iPhone 16 128 GB is in stock" | Offers to **phone the shop and ask**, then tells you their answer |
| "Does Apollo Clinic have a slot today?" | Offers to **phone and ask**; nothing is booked |
| A photo of a wedding card, ticket or appointment slip | Reads the date, time and place, and offers to add it to your plan |
| A food reel or a photo of a dish | **Names the dish**, describes it, and finds the nearest places that serve it (then you can book as usual) |
| An Instagram reel or YouTube Shorts **link** | Reads the public preview (caption and cover image, never the video), finds the dish and the place the post names (for example "📍@serious.slice"), and searches for it |
| Any other video, or an audio clip, up to 60 s (a friend's message in Bengali) | **Dubs it into your language** in the speaker's own cloned voice and sends it back. Add the caption "dub" to dub a food video instead |

Alfred understands mixed languages ("Hinglish") and replies in the language and script you use: write
in Roman Hindi and it answers in Roman Hindi.

**23 languages.** English and all 22 scheduled Indian languages:

| What works | Languages |
| --- | --- |
| Everything: text, voice notes, spoken morning plan, auto-detected from what you write | English, Hindi, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil, Telugu |
| Text and voice notes (pick it once with `/language`; the morning plan comes as text) | Assamese, Urdu, Nepali, Konkani, Kashmiri, Sindhi, Sanskrit, Santali, Manipuri, Bodo, Maithili, Dogri |
| Dubbing a clip into your language | The first group, and Assamese |

### Choosing a place

Alfred searches places within about 2.5 km of the area you mention (or your saved area) and shows up to
three, each with a short reason, for example *"0.7 km away, chinese, open at 20:00"*. Reply with the name of
the one you want, or tap it if Alfred shows buttons. If none fits, ask for something else ("something
closer", "a pure veg place").

Place data comes from OpenStreetMap, which has no ratings or prices, and many places don't list opening
hours or phone numbers.

### Booking by phone (a table, a haircut, an appointment)

1. After you pick a place, Alfred sends an **approval card**: *"Shall I call Spicy Corner and book a table
   for 2 on Sunday, 27 December at 20:00?"* with **Book** and **Don't book** buttons.
2. **Nothing is dialled until you tap Book.** A clear typed "yes, go ahead" also works, but if Alfred is not
   sure you meant yes, it asks you to tap the button.
3. Alfred's AI voice agent calls the restaurant. It says it is an AI assistant calling on your behalf, asks
   for the table, and reads the booking back before hanging up. It only shares your first name, the party
   size, the date and the time.
4. About a minute after the call you get the result:
   - **"Table confirmed by phone…"** (or "Booked by phone…" for appointments): the booking is added to your
     plan. If the place gave a **booking ID, token, table or seat number**, the agent repeated it back to
     check it, and Alfred shows it as **"Ref: T47"** in the message and in `/plan`.
   - **They offered another time**: the agent never accepts on your behalf. It tells the place it will check
     with you and call back, and Alfred asks you: *"They can't do 20:00 but offered 21:30 on Sunday. Shall I
     call back to book it?"* with **Yes, call back** and **No**. Yes places one call-back call that mentions
     the slot they offered. The offer expires after 30 minutes.
   - **Declined, not reached or unclear**: Alfred tells you what happened, gives you the place's number, and
     offers **Try another place**. It never redials on its own.

A booking is marked confirmed only when the voice agent heard a clear yes **and** the agreed time is one
you approved **and** an independent check of the call transcript (Sarvam Prism) agrees.

If the place lists a second-choice time you approved ("8, or 8:30 if 8 is full"), the agent asks for that
once. It never accepts any other time on your behalf.

### Asking a place a question

Say *"call Croma Indiranagar and ask if the iPhone 16 128 GB is in stock and the price"* or *"ask Cloud 9 if
they have a slot this evening"*. Alfred shows a card (*"Shall I call Croma and ask: …?"*) with **Yes, call
them** and **Don't call**. The agent asks, repeats the key facts back to make sure it heard right, and never
reserves anything, pays, or gives out your number. You then get *"Croma said: the black 128 GB is available
(two pieces) for ₹69,900, with a ₹4,000 HDFC offer."* Nothing is booked; if you want it, ask Alfred to book.

### Cancelling or moving a booking

Say *"cancel dinner"* or *"move dinner to tomorrow 9 PM"*. Alfred sends a card such as *"Shall I call Spicy
Corner to cancel your table for 2 on Sunday, 27 December at 19:00?"* with **Yes, call them** and **Don't
call**. After you tap, the agent phones the restaurant:

- **Cancel confirmed**: the booking and the plan item are removed.
- **Move confirmed**: your plan shows the new time; the old slot is removed.
- **Anything else** (no answer, refused, unclear): your original booking stays in the plan, and Alfred gives
  you the number to call yourself.

### Your day plan

- `/plan` shows today's plan (and tomorrow's after 6 PM), as text and a voice note.
- Every morning (08:00 by default) Alfred sends the day's plan on its own.
- `/plan_time 07:30` changes the time; `/plan_off` stops the morning plan.
- 30 minutes before anything in your plan (a visit, a booked table, a task), Alfred sends a reminder as text
  and a voice note (text only in the languages without a Bulbul voice), with the booking code if there is one.
  Moved or cancelled items are not reminded.
- Alfred warns you when two plans overlap or leave less than 30 minutes to get from one place to another.

### Commands

| Command | What it does |
| --- | --- |
| `/start` | Welcome message and the area question |
| `/plan` | Today's plan, as text and voice |
| `/plan_time HH:MM` | Morning plan time, for example `/plan_time 08:00` |
| `/plan_off` | Stop the morning plan |
| `/language` | Choose your language with buttons |
| `/forget` | Delete everything Alfred stores about you (asks to confirm) |
| `/help` | Examples and commands |

### Good to know

- **Calls to real restaurants** (`APP_ENV=prod`) run only between 9:00 and 21:30 IST and only while the place
  is open (when its hours are known). In test mode (`APP_ENV=dev`) calls ring the operator's phone, so they
  work at any hour. Either way, a booking must be at least 30 minutes away; a cancellation can be made right
  up to the booked time.
- **Daily limits per person:** 100 messages, 10 minutes of voice notes, 20 place searches, 10 photos, 3 dubbed clips. There
  is no limit on calls per person; at most 3 calls run at the same time across all users.
- **Test mode:** while the bot runs with `APP_ENV=dev` (as during the hackathon demo), every call rings the
  operator's own phone instead of the restaurant.

---

## Sarvam products used

| Product | Job in Alfred | Code |
| --- | --- | --- |
| **Sarvam 105B** | The planner's model; also a direct `chat.completions` call that turns photo text into a dated plan item | `scripts/deploy_agent.py`, `app/photos.py` |
| **Managed Agents** (Cowork platform) | Runs one planner session per user per day, with function tools, follow-up questions (`clarify`) and web search | `app/agent.py`, `app/tools.py`, `agents/planner.md` |
| **Dictate** | Voice notes to clean text, keeping only the corrected version of "5, no, 6 baje" | `app/sarvam.py`, `app/handlers.py` |
| **Saaras v4** | Backup transcription when Dictate is overloaded | `app/sarvam.py` |
| **Sarvam Prism** | Checks typed approvals, ranks places, and independently checks every call outcome | `app/bookings.py`, `app/places.py` |
| **Mayura / Sarvam Translate** | Fixed messages in the user's language and script, translated once and cached (Mayura for the 11 core languages, Sarvam Translate for the other 12) | `app/i18n.py`, `scripts/warm_translations.py` |
| **Bulbul v4 Flash** | The spoken day plan, as a native Telegram voice note | `app/plan.py`, `app/sarvam.py` |
| **Voice Agents** | The phone calls: book any appointment, cancel, move, ask a question, call back about an offered slot; result webhook and analytics | `app/bookings.py`, `agents/caller.md` |
| **Document AI** | Reads invitations, tickets and appointment slips | `app/photos.py` |
| **Content Studio (Dubbing API)** | Dubs a forwarded video or audio clip into the user's language with voice cloning | `app/dub.py` |
| **Token Factory (DeepSeek V4.1 Flash, Clef)** | DeepSeek V4.1 Flash looks at a food reel's frames, a photo or a reel link's cover and caption, and names the dish and the place; Clef grades the scripted test conversations | `app/food.py`, `scripts/run_evals.py` |
| **Language identification** | Detects the user's language and script | `app/sarvam.py` |

---

## How it works

```
Telegram ──webhook──▶ FastAPI routes ──▶ events table (PostgreSQL) ──▶ worker
                                                                         │
     ┌───────────────────────────────────────────────────────────────────┤
     ▼                    ▼                     ▼                         ▼
 Managed Agents      Dictate / Saaras      OpenStreetMap            Voice Agents ──call──▶ restaurant
 (planner, 105B)     Prism, Mayura,        (Nominatim,                   │
                     Bulbul, Doc AI         Overpass)                    └──result──▶ /calls/{token}
```

- **One FastAPI service and one PostgreSQL database**, both in Docker. The three routes (`/telegram`,
  `/calls/{token}`, `/healthz`) only save an event and return immediately; a worker in the same process does
  the work. PostgreSQL is also the queue, so nothing is lost on a restart.
- **The planner** is a Sarvam Managed Agent running `sarvam-105b`. It understands requests, asks follow-up
  questions and calls eight of our functions (search places, read the plan, save and remove plan items,
  propose a booking, propose a cancel or move, ask a place a question, save the user's area). It can only *propose* a call.
- **The call gate is plain code.** A call is placed only after a saved approval, through a single database
  update that can succeed once, after checks on hours, timing and concurrency. Exactly one call per approval,
  never a redial. The phone number always comes from the place data, never from the model or a message.
- **Every user is separate.** Each Telegram account gets its own row, plan, bookings and its own planner
  session; every tool and button tap is checked against its owner.
- **Times** are stored in UTC and shown in IST.

```
app/main.py      routes, starts the worker            app/worker.py    event queue, dispatcher, clock loop
app/handlers.py  commands, limits, voice, taps         app/agent.py     planner sessions and turns
app/tools.py     the planner's functions               app/bookings.py  approval, gate, calls, results
app/places.py    OpenStreetMap search and hours        app/plan.py      plan items, clashes, day plan
app/sarvam.py    Sarvam model APIs                     app/i18n.py      message templates, translations
app/photos.py    photo to plan item                    app/telegram.py  Telegram Bot API
app/dub.py       dub a clip into the user's language    app/food.py      dish in a reel or photo to nearby places
agents/planner.md  the planner's instructions          agents/caller.md the phone agent's instructions
```

---

## Run your own Alfred

This sets up your own copy of the bot, with your own Telegram bot, Sarvam account and phone number. Allow
about an hour, plus the time for phone-number KYC.

### What you need

| Need | Why | Cost |
| --- | --- | --- |
| A Linux or macOS machine (or a VM) with **Docker** and **[uv](https://docs.astral.sh/uv/)** | Runs the app and database | Free |
| A **Telegram** account | To create the bot | Free |
| A **Sarvam** account ([indus.sarvam.ai](https://indus.sarvam.ai)) with credits | All AI and calls | Pay as you go, from credits |
| **Claude Code** (optional) | Easiest way to create the phone agent through Sarvam's MCP server | — |
| A **Sarvam phone number** (optional) | Only for phone calls | ₹59 per 30 days, from credits |

Place search uses OpenStreetMap and needs no key.

### Step 1: Get the code

```bash
git clone https://github.com/Mayank-0518/Alfred.git
cd Alfred
cp .env.example .env
uv sync                       # installs Python 3.12 dependencies for the scripts and tests
```

All commands below run from this folder. Keep `.env` private: it holds your keys and is git-ignored.

### Step 2: Create the Telegram bot

1. In Telegram, open **@BotFather** (blue tick) and send `/newbot`.
2. Choose a display name (for example `Alfred`) and a username ending in `bot`.
3. Copy the token BotFather gives you into `.env`:
   ```dotenv
   TELEGRAM_BOT_TOKEN=123456789:AAH...
   ```
   Paste it exactly, with no spaces.
4. Set a webhook secret: any random string of 32+ characters, for example the output of
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`:
   ```dotenv
   TELEGRAM_WEBHOOK_SECRET=...
   ```

### Step 3: Set up Sarvam

1. In the Sarvam dashboard ([key management](https://indus.sarvam.ai/key-management)), create an API key and put it in `.env`:
   ```dotenv
   SARVAM_API_KEY=...
   ```
   This one key is used for the speech, translation, Prism, Document AI and chat APIs and for Managed Agents.
2. **Privacy settings (do this first):** under Settings → Workspace → Data policy, set **Model APIs
   retention to 0 days**; under Settings → Organisation → General, turn **model training off**. Neither
   change applies to data sent before it.

### Step 4: Start the database and the app

```bash
systemctl --user start docker-desktop   # if you use Docker Desktop on Linux and it isn't running
docker compose up -d                    # starts PostgreSQL and the app; the app applies migrations on start
curl localhost:8000/healthz             # → {"ok":true}
```

### Step 5: Give the app a public HTTPS address

Telegram and Sarvam must be able to reach the app over HTTPS.

**Quick tunnel (testing, no account):**

```bash
docker run -d --name dp-tunnel --network alfred_default --restart unless-stopped \
  cloudflare/cloudflared:latest tunnel --no-autoupdate --url http://app:8000
docker logs dp-tunnel 2>&1 | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1
```

The network name is `<folder name>_default`: `alfred_default` if you cloned into `Alfred`; check with
`docker network ls`. Put the printed address in `.env`, then restart the app so call results use it:

```dotenv
PUBLIC_URL=https://random-words.trycloudflare.com
```
```bash
docker compose up -d app
```

The quick-tunnel address **changes every time the tunnel restarts**; repeat this step and step 6 when it
does.

**Permanent address (demo or production):** create a named tunnel in a free Cloudflare account (Zero Trust →
Networks → Tunnels) pointing at `http://app:8000`, put its token in `TUNNEL_TOKEN` and run
`docker compose --profile tunnel up -d`. Or put Caddy in front of `127.0.0.1:8000` on a VM with a domain.

### Step 6: Connect Telegram to the app

```bash
uv run python -m scripts.set_webhook
```

This points Telegram at `PUBLIC_URL/telegram` with your secret, sets the bot's command menu, and prints
Telegram's view of the connection (check that `url` is right and there is no `last_error_message`).

### Step 7: Create the planner agent

```bash
uv run python -m scripts.deploy_agent
```

This creates (or updates) a Managed Agent named `day-planner` in your Sarvam account from
`agents/planner.md`, with the model `sarvam-105b`, our eight function tools, and only the `clarify` and
`web_search` built-in tools. It prints the agent ID. Put it in `.env` and restart the app:

```dotenv
SARVAM_AGENT_ID=01M...
```
```bash
docker compose up -d app
```

Run the script again whenever you edit `agents/planner.md` or the tools; it saves and deploys a new version.
A new version reaches new conversations (each user gets a new one every day).

### Step 8: Translate the fixed messages (optional, recommended)

```bash
uv run python -m scripts.warm_translations
```

Translates every fixed message into the 22 Indian languages once (about 45 minutes, kept under Sarvam's
60-requests-a-minute limit) and caches them. Without it, messages are translated the first time each one is
needed.

**Now try it:** message your bot `/start`, give your area, and ask for a plan. Everything except phone calls
works at this point.

### Step 9: Phone calls

#### 9a. Voice Agents access

In the Sarvam dashboard, open **Voice Agents**:

1. **Settings → API Key**: create a key (it starts with `sk_samvaad_`). This is separate from the Sarvam API
   key.
2. Copy your **org ID** and **workspace ID** (in the dashboard URL or Settings).

```dotenv
SARVAM_VOICE_API_KEY=sk_samvaad_...
SARVAM_ORG_ID=...
SARVAM_WORKSPACE_ID=...
```

#### 9b. Rent a phone number

Voice Agents → **Deploy → Phone Numbers → Add Connection → Rent from Sarvam → Individual**, complete KYC,
then buy a number. It is paid from your Sarvam credits (₹59 per 30 days, renewing automatically; keep enough
credit or the number is released). Twilio cannot be used for Indian restaurants: it does not allow outbound
calls from Indian numbers.

#### 9c. Create the phone agent

The phone agent can only be created through Sarvam's dashboard or its MCP server, not the REST API.
[`agents/caller.md`](agents/caller.md) holds everything it needs: the greeting, the instructions for
booking, cancelling and moving, the per-call variables, the result variables, the voice and the settings.

With Claude Code:

```bash
claude mcp add --transport http sarvam-voice-agents https://mcp.sarvam.ai/voice-agents
```

Restart Claude Code in that folder, type `/mcp`, choose **sarvam-voice-agents → Authenticate** and sign in
(the sign-in lasts 24 hours). Then ask Claude to create the agent from `agents/caller.md`. It should:

1. Create the agent with the 15 per-call input variables and the 7 result variables listed in
   `agents/caller.md` (`call_purpose`, `service`, `question`, `callback_context`, … and `booking_outcome`,
   `agreed_time`, `offered_date`, `offered_time`, `reference_code`, `answer`, `notes`), the languages, the voice
   and the greeting.
2. Add the instructions, the voicemail message and the silence nudges.
3. Test it in text chat, then **commit** a version.
4. Read the connection ID and number with the `telephony` tool.

Fill in the results:

```dotenv
SARVAM_CALL_APP_ID=Alfred-Tabl-...
SARVAM_CALL_APP_VERSION=3            # the committed version number
SARVAM_CONNECTION_ID=...
SARVAM_CALL_NUMBER=+9180XXXXXXXX     # the number you rented, E.164
```

Without Claude Code, create the same agent by hand in the Voice Agents dashboard from `agents/caller.md`.

#### 9d. Turn calls on, safely

Start in test mode, where every call rings **your own phone**:

```dotenv
APP_ENV=dev                      # outside prod, every call goes to CALL_TEST_NUMBER
CALLS_ENABLED=true
CALL_TEST_NUMBER=+9198XXXXXXXX   # your mobile, E.164
CALL_USER_ALLOWLIST=*            # * = anyone may trigger calls; or comma-separated Telegram user IDs
```

```bash
docker compose up -d app
```

Ask your bot for a table, tap **Book**, and answer your phone as the restaurant. When the whole flow works
(the result arrives in Telegram and the booking appears in `/plan`), you can set `APP_ENV=prod` so calls go
to the restaurant's listed number. Keep in mind that in prod, anyone allowed by `CALL_USER_ALLOWLIST` can
make your number phone real businesses.

### Step 10 (optional): Run it on a server

Running on your laptop works, but the bot stops when the laptop sleeps. For an always-on bot, use any small
Linux VM (1 GB RAM is enough) that never sleeps:

1. Install Docker, clone the repo, copy your `.env`.
2. Change the database password in `compose.yaml` (both `POSTGRES_PASSWORD` and the app's `DATABASE_URL`).
   The database port is only bound to 127.0.0.1.
3. Set up a permanent HTTPS address (named Cloudflare tunnel or Caddy) and put it in `PUBLIC_URL`.
4. `docker compose up -d --build` (add `--profile tunnel` for the named tunnel), then step 6.
5. Back up daily: `docker compose exec db pg_dump -U planner planner | gzip > backup-$(date +%F).sql.gz`.

Run exactly **one** app container: the queue and the clock loop assume a single process. Free hosts that
sleep when idle won't work, because the morning plans and call follow-ups run on a timer.

### All settings

| Variable | Needed for | Notes |
| --- | --- | --- |
| `APP_ENV` | Calls | `dev` (calls ring `CALL_TEST_NUMBER`) or `prod` (calls ring the restaurant) |
| `PUBLIC_URL` | Telegram, calls | Public HTTPS address of the app, no trailing slash |
| `DATABASE_URL` | Scripts, tests | Compose sets the app's own value |
| `TELEGRAM_BOT_TOKEN` | Everything | From @BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | Everything | Random 32+ characters |
| `SARVAM_API_KEY` | Everything | Sarvam dashboard |
| `SARVAM_AGENT_ID` | Planner | Printed by `scripts.deploy_agent` |
| `SARVAM_VOICE_API_KEY`, `SARVAM_ORG_ID`, `SARVAM_WORKSPACE_ID` | Calls | Voice Agents settings |
| `SARVAM_CALL_APP_ID`, `SARVAM_CALL_APP_VERSION` | Calls | The committed phone agent |
| `SARVAM_CONNECTION_ID`, `SARVAM_CALL_NUMBER` | Calls | Your rented number |
| `CALLS_ENABLED` | Calls | `true` to allow calls at all |
| `CALL_USER_ALLOWLIST` | Calls | `*` for everyone, or Telegram user IDs |
| `CALL_TEST_NUMBER` | Calls in dev | Your own phone, E.164 |
| `TUNNEL_TOKEN` | Named tunnel | Only for `--profile tunnel` |
| `REMIND_MINUTES` | How long before a plan item the reminder comes | Default 30 |
| `LIMIT_MESSAGES`, `LIMIT_VOICE_SECONDS`, `LIMIT_SEARCHES`, `LIMIT_PHOTOS`, `LIMIT_DUBS` | Abuse limits | Per person per day; defaults 100, 600, 20, 10, 3 |
| `LIMIT_CALLS` | Calls | Per person per day; `0` (default) = no limit |
| `MAX_CONCURRENT_CALLS` | Calls | Calls running at once across all users; default 3 (Sarvam's pay-as-you-go cap is 4) |

Leave a value blank (nothing after `=`) to use its default. Put comments on their own lines.

---

## Day-to-day operations

| Task | Command |
| --- | --- |
| Start everything | `docker compose up -d` then `docker start dp-tunnel` |
| Check health | `curl localhost:8000/healthz` and `docker compose ps` |
| Follow the logs | `docker compose logs -f app` |
| After changing `.env` | `docker compose up -d app` |
| After changing code | `docker compose up -d --build app` |
| After the tunnel restarts | Update `PUBLIC_URL`, `docker compose up -d app`, `uv run python -m scripts.set_webhook` |
| After editing `agents/planner.md` | `uv run python -m scripts.deploy_agent` |
| After editing the phone agent | Commit a new version on Sarvam and update `SARVAM_CALL_APP_VERSION` |
| Stop everything (data kept) | `docker compose down` and `docker stop dp-tunnel` |
| Delete all data | `docker compose down -v` (irreversible) |

---

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| The bot doesn't reply at all | Tunnel address changed, or the app is down | Check `docker compose ps`; update `PUBLIC_URL` and rerun `scripts.set_webhook` |
| `scripts.set_webhook` fails with 401 or 404 | Wrong bot token (often a stray space) | Copy the token again from @BotFather → `/mybots` → API Token |
| Replies like "Sorry, something went wrong" | A Sarvam or OpenStreetMap error | `docker compose logs app`; events retry 3 times |
| "The service is paused" | Sarvam credits are used up (HTTP 402) | Top up credits |
| Searches find nothing | The area matched a different place with the same name | Use a more specific area ("Hoskote, Bengaluru"); Alfred also retries other spellings |
| Book says calls are off | `CALLS_ENABLED=false`, `CALL_TEST_NUMBER` empty in dev, or the phone agent version is blank | Fill step 9 settings and restart the app |
| The call happens but no result arrives | `PUBLIC_URL` is stale | Update it; Alfred also checks Sarvam's analytics 10 minutes after each call |
| Old planner behaviour after editing instructions | Today's conversation still runs the old version | Wait for the next day, or send `/forget` |

---

## Tests and evals

```bash
docker compose up -d db          # also creates the planner_test database on first start
uv run pytest -q                 # 220+ tests on a real PostgreSQL; every outside service is faked
uv run ruff check .
```

The tests never send a message or place a call. `TEST_DATABASE_URL` picks another test database.

The evals talk to the real planner (they need `SARVAM_API_KEY` and `SARVAM_AGENT_ID`), fake Telegram, never
place a call, and grade 20 scripted conversations in five languages with Clef:

```bash
uv run python -m scripts.run_evals                # writes evals/results-<time>.csv
uv run python -m scripts.run_evals --only hi-01   # one script
```

---

## Costs

Approximate Sarvam prices (pay as you go, before GST):

| Item | Price |
| --- | --- |
| Phone call (Voice Agents + Sarvam line) | ₹3.50 per minute + ₹0.20 per 30 seconds; a 2-minute call ≈ ₹7.80 |
| Phone number | ₹59 per 30 days |
| Planner (sarvam-105b) | ₹10 input / ₹25 output per million tokens |
| Voice note transcription (Dictate) | ₹0.50 per minute |
| Spoken plan (Bulbul) | ₹2 per 1,000 characters |
| Translation | ₹2 per 1,000 characters, once per message and language |
| Prism checks | ₹4 per million input tokens |
| Dubbing a clip (Content Studio) | ₹40 per minute of source; clips are capped at 60 s and 3 a day per person |

OpenStreetMap search is free; please keep usage light, as its public servers ask.

---

## Privacy

- Alfred stores your Telegram ID, first name, language, area, plans and bookings, and nothing else. Voice
  notes, photos, videos and call transcripts are processed in memory and never saved by Alfred. A video's
  frames are taken by ffmpeg from an in-memory file (memfd), so a reel never touches the server's disk.
- Sarvam never receives your Telegram ID or username. The restaurant hears only your first name, the party
  size, the date and the time.
- **What Sarvam keeps:** model API inputs follow the workspace retention setting (set it to 0 days, step 3);
  Document AI keeps uploaded photos for 8–45 days; Content Studio keeps dubbing jobs per its own retention; Voice Agents keeps call recordings and transcripts per its
  own retention setting, and `/forget` cannot delete calls already made.
- OpenStreetMap (Nominatim, Overpass) receives place search queries (what and where), not who asked.
- `/forget` deletes your plans, bookings, conversation history and profile from Alfred and Sarvam's planner.
