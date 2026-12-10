# Aster on the Aster website ("Ask Aster") — engineering design (draft v0.1)

Status: **design, not implemented.** Decisions from the owner on 2026-11-02 are in §2. The interface the website
team builds against is in [WEBSITE_API_SPEC.md](WEBSITE_API_SPEC.md).

Goal: the logged-in "Ask Aster" chat on the Aster website stops calling Gemini and talks to this bot instead, with
the same features as WhatsApp (menu, goals, assessment and plan, post-treatment support, booking, referral,
handoff). WhatsApp keeps working unchanged.

---

## 1. Today

**Website** (separate project `aster-clinicsystem`, Spring Boot + Vue, https://aster.navo7.com):
- Patients log in; Ask Aster (`AskAsterPage.vue`, `/api/patient/ai-chat/messages`) needs a login.
- `AiChatService.sendMessage`: own 911/988 phrase check → rate limit (20/h, 100/day) → Gemini with the last 10
  messages and the doctor directory → saves both sides in `ai_chat_messages`.
- Its own fixed-step booking inside the chat (area → budget → doctor → service → day → time window → contact),
  creating an "awaiting confirmation" request.
- A disclaimer bar is always shown at the top of the chat; a privacy page exists at `/#/privacy`.
- Keys for outside services are entered by the admin on the Settings page (env var first, then DB).
- It already hosts the **Bot API** (`/api/bot/v1`: doctors, services, slots, appointments) that this bot books into
  through `BOOKING_API_URL`. So the doctors and appointments the bot uses are already the website's.

**Bot** (this repo): one pipeline for every channel. A web-chat user is a `users` row whose `wa_id` starts with
`web`; `RoutingChannel` sends their replies to `WebChannel`, which only stores them (`messages`), and the demo page
polls `/chat/api/messages`. Consent buttons, onboarding, the 24 h rule exemption and the "ask for a mobile number
before booking" rule already exist for web users. The demo chat uses the admin token and is not fit for patients.

## 2. Decisions (2026-11-02)

| Topic | Decision |
|---|---|
| Integration | Website keeps its page; its **backend** calls the bot instead of Gemini. Browser never talks to the bot. |
| Identity | One bot user per website **patient account**. The website sends account id, first name, phone and/or email. |
| Secret | A dedicated site API key (not the admin token), stored on the website's Settings page. |
| Switch | Website Settings gets an engine switch: Aster bot / Gemini, so the admin can roll back at any time. |
| Server | A separate production deployment for the website (own DB, `DEMO_MODE=false`); the demo server stays as is. |
| Look / UI | The website's own chat UI; it must render the bot's buttons and lists. |
| Opening | No name prompt: the bot greets with the account's first name. |
| Consent | On first use of the new Ask Aster the user taps **I Agree** again (the bot's existing consent step). |
| Booking | The bot books (real slots via the Bot API). The website's fixed-step chat booking is off while the engine is Aster; the separate booking page is unchanged. |
| Handoff | Staff alert carries the account's phone/email; the user also gets a WhatsApp link. |
| Old history | Gemini-era messages are no longer shown (kept in the website DB, not deleted). The bot starts fresh. |
| Proactive messages | Phase W2: at the first reminder/check-in the bot offers to move to WhatsApp; a pairing-code link carries memory, plan and reminders over. |
| Rollout | **W1** = website chat on the bot. **W2** = move to WhatsApp with memory. |

## 3. Architecture (W1)

```
Browser (Ask Aster page) ──login cookie──> Website backend (Spring)
                                             │  911/988 check + rate limit (unchanged)
                                             │  engine = aster ?
                                             ▼
                              POST /api/site/v1/messages   (Bearer SITE_API_KEY)
                                             │
Bot: ingest (wa_id = "site<account_id>") → process_user (same pipeline) → outbound stores replies
                                             │  waits up to ~25 s for this turn's replies
                                             ▼
                              { messages: [text | buttons | list], pending, cursor }
Website backend → browser renders bubbles + buttons; polls GET /api/site/v1/messages?after=cursor for late / proactive ones
Bot → Bot API (/api/bot/v1 on the website) for slots and bookings, as today
```

The website stays the only thing the browser talks to, so CORS is not needed and the key never reaches the browser.

## 4. W1 — bot changes

### 4.1 Site channel and identity

- New prefix `site` in `channels.py`: `wa_id = f"site{account_id}"` (account id is a positive integer on the
  website). Replace `is_web_user` with `is_whatsapp_user(wa_id)` (false for `web…` and `site…`) and use it in
  `RoutingChannel`, `outbound.in_service_window`, `context._missing_booking_details`, `agent._exec_booking_api`.
  Site replies go to `WebChannel` (stored only), exactly like the demo web chat.
- `users` gets `email` (nullable) and `site_account_id` (nullable, unique). Name/phone/email from each request
  update the user row only when they changed (the website is the source of truth for account details).
- Site users are real users: `is_test_user = False` when `DEMO_MODE=false` (today the column defaults to `True`).

### 4.2 Site API (`app/siteapi.py`, router prefix `/api/site/v1`)

Full contract in [WEBSITE_API_SPEC.md](WEBSITE_API_SPEC.md). Summary:

| Endpoint | Purpose |
|---|---|
| `POST /messages` | One user turn (text or button tap). Ingests, runs `process_user` in the request, returns the replies of this turn. If the turn takes longer than `SITE_REPLY_TIMEOUT` (default 25 s) it returns what it has with `pending: true`. |
| `GET /messages?account_id=&after=` | Messages after a cursor (late replies, check-ins, reminders, staff replies). Without `after`: the latest 100 for the history view. |
| `GET /status?account_id=` | `{exists, consented, mode, unread_since}` for the unread dot on the website menu. Cheap. |

- Auth: `Authorization: Bearer <SITE_API_KEY>`, constant-time compare; 401 on mismatch. The key is a new setting,
  separate from `ADMIN_TOKEN`. No CORS headers.
- Idempotency: the website sends `client_message_id`; it becomes `wa_message_id = "site-<id>"`, so the existing
  dedupe in `ingest` drops a retry. A retried POST returns the replies already stored for that message.
- "Replies of this turn" = outbound messages for the user created after the inbound row, read after
  `process_user` returns. Cursor = `created_at` of the last returned message (ISO 8601) plus its id as a
  tie-breaker.
- `answered_by_site: true` (the website's own 911/988 check already replied): the message is stored and goes
  through the safety prefilter; an L4 hit creates the emergency handoff as usual, but no reply is sent, and nothing
  else runs (no agent turn). Without an L4 hit the bot still opens an urgent handoff noting "website safety reply
  shown", since the website judged it an emergency.
- Demo commands (`#demo`, `#reset`, …) are off because `DEMO_MODE=false` on this server. `STOP`, `HUMAN`,
  `DELETE MY DATA` still work.

### 4.3 Onboarding and consent text per channel

- The first site message runs the existing onboarding: welcome (with the account's first name) + consent buttons;
  anything typed before **I Agree** waits and is answered after consent (existing `deferred` logic).
- `CONSENT_TEXT` has a WhatsApp-only line ("WhatsApp may not be appropriate for sensitive medical information…").
  Split it: a shared body plus a channel line — WhatsApp keeps today's line, site/web get "Please don't share
  information you aren't comfortable sharing. In an emergency, call 911." Welcome text unchanged otherwise.
- `PRIVACY_POLICY_URL` for this deployment = the website's privacy page (§9 Q1).

### 4.4 Booking

- Already works for web users: the bot asks for a mobile number when it has none. For site users the account's
  phone is used, so usually nothing is asked. If the account has only an email, the bot asks for a mobile number
  (the Bot API search is by phone).
- Cross-system item: appointments booked by the bot for a site user should appear in the patient's
  "My appointments" on the website. The website's Bot API gets an optional `patient.accountId`; the bot sends it
  for site users. (Website change, listed in the spec §6.)

### 4.5 Handoff and referral contact line

- `handoff.py` and `router.share_with_provider` print `+{user.wa_id}` as the contact. That is already wrong for
  web users and would be wrong for site users. Add `contact_line(user)`: WhatsApp → `+<wa_id>`; site/web →
  phone and/or email on file, else "no contact on file – asked in chat".
- For site users the handoff reply adds: "Our care team will contact you at <phone/email>. If you'd rather chat
  now, you can also reach us on WhatsApp: <link>". If neither phone nor email is on file, the bot asks for one
  first. Emergencies keep the fixed 911 reply and never wait for this.
- New setting `ASTER_WHATSAPP_NUMBER` for the `https://wa.me/<number>` link (§9 Q2).

### 4.6 Proactive messages in W1

Check-ins and reminders for site users are stored (no 24 h limit) and shown the next time the user opens Ask
Aster; the website shows an unread dot using `GET /status`. No email/SMS push in W1. W2 adds the WhatsApp move.

### 4.7 Deployment

New Render service + Postgres from `render.yaml` (second blueprint entry or a copy): `DEMO_MODE=false`,
`SITE_API_KEY`, `BOOKING_API_URL=https://aster.navo7.com/api/bot/v1` with its own Bot API key,
`PRIVACY_POLICY_URL`, `ASTER_WHATSAPP_NUMBER`, `STAFF_WHATSAPP_NUMBERS`, LLM keys. The demo service is untouched.
The `/chat` demo page and `/admin` stay behind `ADMIN_TOKEN` on this server too.

### 4.8 Files

| File | Change |
|---|---|
| `app/channels.py` | `SITE_PREFIX`, `is_whatsapp_user`; routing uses it |
| `app/siteapi.py` (new) | the three endpoints, key check, turn wait, message serialisation (shared with `webchat.py`) |
| `app/main.py` | include the router |
| `app/config.py`, `.env.example`, `render.yaml` | `site_api_key`, `site_reply_timeout`, `aster_whatsapp_number` |
| `app/models.py` | `User.email`, `User.site_account_id` (+ migration in `init_db`) |
| `app/pipeline.py` | consent text per channel; `is_test_user` from `DEMO_MODE` |
| `app/handoff.py`, `app/router.py` | `contact_line(user)`; WhatsApp link in the site handoff reply |
| `app/context.py`, `app/agent.py`, `app/outbound.py` | `is_whatsapp_user` instead of `is_web_user`; site booking sends `accountId` |
| `tests/test_siteapi.py` (new) | §8 |

## 5. W1 — website changes (owned by the website project)

Summarised here; details and acceptance criteria are in the spec §6 for the website's own workflow.

1. Settings: `ASTER_BOT_URL`, `ASTER_BOT_KEY`, engine switch (Aster / Gemini).
2. `AiChatService`: when engine = Aster, keep the 911/988 check and the rate limit, then call the bot instead of
   Gemini; history comes from the bot (`GET /messages`), not `ai_chat_messages`.
3. Ask Aster page: render text, buttons (≤ 3) and lists; a tap sends `button_id` + the title; poll for new
   messages while the page is open; hide the fixed-step booking (the "Book an appointment" button sends
   "I'd like to book an appointment" to the bot); stop showing Gemini-era messages.
4. Unread dot on the Ask Aster menu item from `GET /status`.
5. Bot API: optional `patient.accountId` on `POST /appointments`, linking the appointment to the account.

## 6. W2 — move to WhatsApp with memory (design outline, detailed before W2 starts)

- **Offer.** The first time a site user gets something scheduled (check-in plan, appointment reminder, weekly
  follow-up), the bot adds: "Want these reminders on WhatsApp? Your plan and progress come with you." Buttons:
  *Use WhatsApp* / *Keep it here*. Asked once; also reachable from the menu.
- **Pairing.** *Use WhatsApp* shows a link `https://wa.me/<number>?text=Link%20code%20K7Q2-M9XD`. The code is
  single-use, random (≥ 40 bits), valid 24 h, stored hashed, tied to the user. Sending it from WhatsApp links that
  number to the same user; both chats get a confirmation. A wrong or expired code gets a neutral reply.
- **One user, several identities.** `wa_id` stops being the identity. New table `user_identities`
  (`user_id`, `kind` = whatsapp | site | web, `external_id`, unique per kind). Inbound messages get a `channel`.
  Replies go to the channel the user wrote from; proactive messages go to WhatsApp once linked (templates outside
  24 h, as today). The website history shows both channels.
- **Number already used on WhatsApp.** If that WhatsApp number already has its own Aster user, the two must be
  merged (goals, plan, journeys, facts, appointments). Merge rules are the main W2 design question (§9 Q4).
- **Consent.** The WhatsApp line of the consent (sensitive info on WhatsApp) is shown once after linking.

## 7. Risks

| Risk | Mitigation |
|---|---|
| Turn takes > 25 s (LLM slow, booking API) | `pending: true` + website polling; the website shows typing dots meanwhile |
| Website and bot both reply to an emergency | Website answers and forwards with `answered_by_site: true`; the bot alerts staff but stays silent. The bot's own check stays as the second layer for anything the website misses |
| Key leak | Server-to-server only; rotate by changing both Settings and the env var |
| Rollback to Gemini mid-conversation | Gemini only sees the website's own table; acceptable, the switch is for outages |
| One account id reused by a different person | Not possible on the website (ids are not reused); `DELETE MY DATA` removes the bot side |

## 8. Tests and acceptance (W1)

Automated (`tests/test_siteapi.py`, FakeLLM):
1. Wrong / missing key → 401; demo admin token is not accepted.
2. First message → welcome with the account first name + consent buttons; typed text answered after I Agree.
3. Button tap (`goal:…`, `slot:…`, `consent:yes`) via the API behaves as on WhatsApp.
4. Same `client_message_id` twice → one inbound row, same replies returned.
5. Slow turn → `pending: true`; later `GET ?after=` returns the reply.
6. Booking for a site user uses the account phone, sends `accountId`, and does not ask for a number.
7. `answered_by_site: true` with an emergency phrase → emergency handoff, no outbound message; without one →
   urgent handoff, no outbound message.
8. Handoff summary shows phone/email, not `+site…`; reply contains the WhatsApp link.
9. Check-in for a site user is stored and visible via `GET ?after=` / `status.unread_since`.
10. `#reset` on a `DEMO_MODE=false` server is treated as normal text.
11. WhatsApp and demo web chat regression: existing suite passes unchanged.

Manual (with the website on a test deployment): full Ask Aster run — consent, goal list, a plan, a question,
a booking that shows up in "My appointments", a handoff, the engine switch back to Gemini and forth.

## 9. Open questions

1. **Official domain:** the bot's default privacy URL is `aster-us.com/#/privacy`, the website runs on
   `aster.navo7.com`. Which one goes in the consent text?
2. **WhatsApp number** for the handoff link and W2: the production Aster number, and is it on the new server?
3. **Who receives handoff alerts** for website users: the same staff WhatsApp numbers as today?
4. (W2) When the WhatsApp number already has an Aster user: merge automatically, or keep the WhatsApp user and
   only carry over what it does not have yet?
