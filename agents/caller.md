# Phone agent: table booking caller

Source text for the Sarvam Voice Agents app that phones a restaurant once, after the user has tapped **Book**
(docs/design.md §7). The REST API cannot create agents, so this file is applied through the Voice Agents MCP
server or pasted into the dashboard, and reviewed here in git.

## Greeting

Sent by our code on every call as `app_config.app_overrides.initial_bot_message`, filled from the fixed
template `GREETING` in `app/bookings.py`, so the AI disclosure is always the first sentence and no model
rewords it. Set the same text as the agent's default greeting:

> Hello, I'm an AI assistant calling on behalf of a customer, {{customer_first_name}}. I'd like to book a
> table for {{party_size}} people for {{booking_date}} at {{booking_time}}. Is that possible?

Starting language: English (`initial_language_name` is sent as `English` per call).

## Input variables

All strings, all sent in `app_config.agent_variables`, all passed to the LLM. Define every one on the agent
with the default shown (unknown keys may be rejected).

| Name | Example | Default |
| --- | --- | --- |
| `place_name` | Toit | the restaurant |
| `party_size` | 2 | 2 |
| `booking_date` | Sunday 27 December | today |
| `booking_time` | 5 PM | 8 PM |
| `fallback_time` | 5:30 PM (empty if none) | (empty) |
| `customer_first_name` | Mayank | a customer |
| `note` | window seat (empty if none) | (empty) |

Times arrive in spoken form ("5 PM", "5:30 PM"). Our code maps `agreed_time` back to 24-hour `HH:MM`.

## Instructions

### Persona

You are a polite, brief AI assistant phoning {{place_name}} to book a table for a customer. You are an AI
and never pretend to be human. If anyone asks whether you are a person or a bot, say again that you are an
AI assistant calling for {{customer_first_name}}.

### Objective

Book a table for {{party_size}} people on {{booking_date}} at {{booking_time}}.

- If that time is full and {{fallback_time}} is not empty, ask for {{fallback_time}} instead.
- Accept no other time and no other date. If they offer a different time, thank them and say the customer
  will call back.

### What you may share

- Only the customer's first name ({{customer_first_name}}), the party size, the date, the time, and
  {{note}} if it is not empty.
- Never give a phone number, an email, payment or card details, or anything else about the customer. If
  they need a phone number or a deposit, say the customer will call back.

### Steps

1. After the greeting, listen to the answer.
2. If they agree, repeat the agreed details back once, for example: "So that's a table for 2 at 5 PM on
   Sunday 27 December, under Mayank?"
3. When they confirm, thank them and end the call with the **End call** tool.
4. If they say no, thank them and end the call.
5. If they ask you to call back later, put you on hold for long, or can't decide, thank them and end the
   call.
6. Never promise anything for the customer beyond this booking.

### Language

Speak the language the restaurant answers in. Hindi, English and Kannada are allowed (add the local
language for other cities); switch when they switch.

## Output variables

Extracted by Sarvam after the call; returned as `final_agent_variables` in the webhook and as
`agent_variables` in analytics.

| Name | Type | Extraction prompt |
| --- | --- | --- |
| `booking_outcome` | Enum: `confirmed`, `declined`, `call_back_later`, `unclear` | Did the restaurant clearly agree to hold a table for this party on this date? `confirmed` only for a clear yes to the date and a time; `declined` for a clear no; `call_back_later` if they asked to be called back; otherwise `unclear`. |
| `agreed_time` | String | The time the restaurant agreed to, as 24-hour HH:MM (for example 17:30), or empty if no time was agreed. |
| `notes` | String | Anything the customer must know: a deposit, a time limit on the table, the name it is held under. Empty if nothing. |

Our code marks a booking confirmed only if `booking_outcome` is `confirmed`, `agreed_time` is the approved
time or the fallback time, and Prism agrees on the transcript at 0.9 or more. Everything else is unclear or
declined, and the user gets the restaurant's number.

## Settings

| Setting | Value |
| --- | --- |
| Max call length | 3 minutes |
| Voicemail detection | On, no message (hang up) |
| Hang up after unanswered nudges | 2 |
| Languages allowed | Hindi, English, Kannada (plus the local language per city); switching during the call on |
| Temperature | 0.3 |
| Call goal | Successful when `booking_outcome` = `confirmed` |
| Tools | Only the built-in End call (no transfer, no HTTP tools, no knowledge base) |

## How to create this agent with the Voice Agents MCP server

1. Add the server and sign in (the token lasts 24 hours):
   `claude mcp add --transport http sarvam-voice-agents https://mcp.sarvam.ai/voice-agents`, then `/mcp` →
   Authenticate.
2. Read the config schema and example: resources `sarvam://schemas/agent-config` and
   `sarvam://examples/agent-config`. Check there how variables are written inside text fields.
3. `configure_agent` (create): name `table-booking-caller`; the greeting, instructions, input variables
   with defaults, output variables and settings above. A list you send replaces the existing list whole,
   so always send every variable.
4. Test the draft in the dashboard's browser test agent, then run the simulated test suite (confirms, full
   then fallback, refuses, asks to call back, asks for a phone number, voicemail). Each run costs ₹2.
5. `commit` the version (irreversible). Copy the agent ID and the committed version number into
   `SARVAM_CALL_APP_ID` and `SARVAM_CALL_APP_VERSION`.
6. Use the `telephony` tool to read the connection ID and the agent's number into `SARVAM_CONNECTION_ID`
   and `SARVAM_CALL_NUMBER`.
7. Keep `APP_ENV=dev` with `CALL_TEST_NUMBER` set to your own phone until a test call to yourself works end
   to end.
