# Aster bot — Site API v1 (for the Aster website)

For: the team building the Aster website (`aster-clinicsystem`). Status: **draft, not yet deployed** — the bot side
is built in phase W1 of [WEBSITE_CHANNEL.md](WEBSITE_CHANNEL.md). Use this to plan your changes; the base URL
and key arrive when the bot server is up.

What changes for you: Ask Aster stops calling Gemini. Your backend sends each patient message to the Aster bot and
shows what it answers. The bot keeps the conversation, the patient's goals and plan, books appointments through your
Bot API, and alerts staff when a person is needed. You do **not** send the doctor list, safety rules or chat history
— the bot reads doctors from your Bot API and remembers the conversation itself.

---

## 1. Basics

| | |
|---|---|
| Base URL | `https://<aster-bot-host>/api/site/v1` (given at deployment) |
| Auth | Header `Authorization: Bearer <ASTER_BOT_KEY>` on every call. Store the key on the Settings page like the other keys; never send it to the browser. |
| Format | JSON, UTF-8. Times are ISO 8601 with offset. |
| Who calls | Your **backend only**. The bot sends no CORS headers. |
| Identity | `account_id` = your patient account id (positive integer). One account = one Aster user, on any device. |

Errors: `401` bad key · `400` invalid input (`{"detail": "..."}`) · `5xx` / timeout → show your friendly
"Ask Aster isn't available" message (your existing fallback) and do not retry automatically more than once.

## 2. Send a message — `POST /messages`

```json
{
  "account_id": 42,
  "client_message_id": "8f1c2e5a-0b7d-4c55-9a51-2f0d7f6e9b10",
  "first_name": "Emily",
  "phone": "+12125550123",
  "email": "emily@example.com",
  "text": "I'd like help losing weight",
  "button_id": null
}
```

| Field | Rule |
|---|---|
| `account_id` | required |
| `client_message_id` | required, unique per message (a UUID). Re-sending the same id never creates a second message; it returns the replies already made. Use it for retries. |
| `first_name` | optional, ≤ 40 chars. Used in greetings. Send it on every call; the bot keeps the latest. |
| `phone` | optional, E.164 if you have it. Used for booking and so staff can call back. |
| `email` | optional. Used so staff can reply when there is no phone. |
| `text` | ≤ 2000 chars. For a button tap send the button's `title` here. |
| `button_id` | the `id` of the tapped button / list row, else `null`. Either `text` or `button_id` must be present. |
| `answered_by_site` | optional, default `false`. Set `true` when your own 911/988 check already answered this message (§6 S2). The bot records it, alerts staff and runs its own safety check, but sends **no reply** (`messages: []`). |

Response `200`:

```json
{
  "messages": [
    { "id": "b3e1…", "dir": "out", "type": "text", "body": "Hi Emily! …", "at": "2026-11-05T15:02:11+00:00" },
    { "id": "c9a4…", "dir": "out", "type": "buttons", "body": "By tapping *I Agree* …",
      "buttons": [ {"id": "consent:yes", "title": "I Agree"}, {"id": "consent:no", "title": "Not Now"} ],
      "at": "2026-11-05T15:02:11+00:00" }
  ],
  "pending": false,
  "cursor": "2026-11-05T15:02:11.481+00:00|c9a4…"
}
```

- `messages` = the bot's replies to this message, oldest first. Often 1, sometimes 2–3.
- The call waits for the reply (usually 2–6 s, at most ~25 s). If the bot needs longer, it returns what it has with
  `pending: true`; keep showing typing dots and poll §3 until `pending` is false.
- Messages typed before the patient taps **I Agree** return no reply yet (`messages: []`, `pending: false`); the
  bot answers them right after consent.

## 3. New and earlier messages — `GET /messages`

`GET /messages?account_id=42&after=<cursor>`

- With `after`: everything newer than the cursor — late replies, check-ins, reminders, staff messages. Poll every
  3 s while a reply is pending, otherwise every 15–30 s while the Ask Aster page is open.
- Without `after`: the latest 100 messages (both directions, `dir` = `in` | `out`) to draw the history when the page
  opens.

Response: `{ "messages": [...], "pending": bool, "cursor": "..." }` (same message shape as §2; incoming messages have
`dir: "in"` and only `type`, `body`, `at`).

## 4. Unread dot — `GET /status`

`GET /status?account_id=42` → `{ "exists": true, "consented": true, "unread_since": "2026-11-06T13:00:00+00:00" }`

`unread_since` is the time of the oldest bot message newer than the patient's last message, or `null`. Show a dot on
the Ask Aster menu item when it is not `null` and the page isn't open. Cheap to call on page loads.

## 5. Showing messages

| `type` | Show as |
|---|---|
| `text` | a bubble |
| `buttons` | a bubble + up to 3 buttons (`title`). Tap → `POST /messages` with that `button_id` and `title` as `text`. Disable the buttons once one is tapped or the patient types something else. |
| `list` | a bubble + a list the patient opens with the `button` label; each row has `title` and optional `description`. Tap works like a button. |

- `body` uses WhatsApp-style formatting: `*bold*`, `_italic_`, line breaks, bullets `•`. Render `*…*` and `_…_`, or
  strip the markers. Links are plain URLs — make them clickable, open in a new tab.
- Treat `body` as text, never as HTML (escape it).
- Button ids are opaque (`goal:weight`, `slot:2026-11-07T10:00:00-05:00|dr-alpha|botox`, `consent:yes`). Don't parse
  them; just send them back.

## 6. Changes on the website (W1)

Suggested features for your list; acceptance criteria are what the owner will check.

**S1. Settings.** `ASTER_BOT_URL`, `ASTER_BOT_KEY` (masked like the others) and an engine switch
*Aster bot / Gemini* (default Gemini until the owner switches).
- Saving takes effect without a redeploy; switching is audit-logged.

**S2. Backend: Ask Aster uses the bot.** When the engine is Aster:
- Your 911/988 check and the rate limit stay in front, exactly as today. A message caught by the 911/988 check is
  answered by you as today **and** still sent to the bot with `answered_by_site: true`, so staff get an emergency
  alert and the bot knows what happened. Messages over the rate limit are not sent.
- Otherwise call `POST /messages` with the logged-in account's id, first name, phone, email.
- The history endpoint returns the bot's history (`GET /messages`), not `ai_chat_messages`. Gemini-era messages are
  no longer shown (keep the rows; don't delete).
- When the bot is down or times out, show the existing fallback reply.

**S3. Ask Aster page.**
- Shows text, buttons and lists (§5); typing dots while waiting; polls (§3).
- The fixed-step chat booking is not used while the engine is Aster. The "Book an appointment" button sends
  "I'd like to book an appointment" to the bot. The separate Request an Appointment page is unchanged.
- The disclaimer bar stays.
- First visit after the switch: the bot greets the patient and asks them to tap **I Agree** before chatting.

**S4. Unread dot** on the Ask Aster menu item from `GET /status`.

**S5. Bot API: link bot bookings to the account.** `POST /api/bot/v1/appointments` accepts an optional
`patient.accountId`. When present (and the account exists), the appointment is recorded under that account so it
shows in "My appointments", like a booking made while logged in.

Acceptance (owner, on the test site with the engine on Aster):
1. A new patient opens Ask Aster → greeted by first name → taps I Agree → sees the goal list.
2. Tapping a goal and answering a few questions works; buttons and lists can be tapped; formatting looks right.
3. "I can't breathe after my filler" → your fixed 911 reply only (no second reply from the bot); staff get an
   emergency alert.
4. Booking in chat → a real time slot → the appointment appears in "My appointments" and in the front-desk list.
5. "I want to talk to a person" → the bot says the care team will contact them at their phone/email and gives a
   WhatsApp link; staff get the alert.
6. Leaving and coming back the next day → the bot remembers the goal; a check-in sent meanwhile shows with an
   unread dot.
7. Switch the engine to Gemini → Ask Aster works as before; switch back → the bot conversation is still there.
8. Log in on another device → same conversation.

## 7. Later (W2, not needed now)

The bot will offer to continue on WhatsApp for reminders, using a link that pre-fills a pairing code. Nothing
changes in this API for that; WhatsApp messages will also appear in `GET /messages` once linked.

### My Care Hub on the website (later)

The bot serves a Care Hub page and JSON API at `/hub` (docs/CARE_HUB.md §3.5): `GET /hub/api/summary`, products
(`POST`, `PATCH /{id}`) and the demo device (`POST`, `DELETE /{id}`). Today they take the user's private link token.
For the website, the same endpoints will also accept the site API key plus the patient account id
(`X-Site-Key`, `X-Account-Id`), so the logged-in patient area can show the hub without a WhatsApp link. Not built yet.

