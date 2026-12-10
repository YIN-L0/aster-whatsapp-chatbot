# My Care Hub on the Aster website – design

Status: W1 (bot) built and deployed 2026-12-10; W2/W3 (website) to do. Builds on docs/CARE_HUB.md.

## 1. Goal

A patient who is signed in on the Aster website opens **My Care Hub** and sees the same hub as in
WhatsApp: their visits, products, the demo device and reminders. The page also lists the appointment
requests the patient made on the website.

## 2. Decisions (client, 2026-12-10)

| Question | Answer |
|---|---|
| How a website account is matched to a WhatsApp user | **Linking code**: the website shows a 6-digit code and a button that opens WhatsApp with `LINK 123456` already typed. Sending it links the two. |
| How the page is built | **Embed the bot's existing hub page** (`/hub`) inside the website page. Only one hub page to maintain. |
| Website appointment requests | **Shown too**, read-only, in the Services tab, marked "Requested on the website". The bot does not keep them. |
| Where the entry is | **Top navigation** ("My Care Hub", signed-in patients) **and a card on My Appointments** (`/my-requests`). New page `/care-hub`. |

## 3. How it works

```
Browser (aster-us.com/#/care-hub)
   │  1. GET /api/patient/care-hub/status         (website session cookie)
   ▼
Website backend ──── X-Site-Key + account id ────▶ Bot  /hub/api/site/*
   │  not linked → POST link-code → shows code + "Open WhatsApp" (LINK 123456)
   │  linked     → POST session (+ the patient's website requests)
   │               ← one-time hub URL  https://bot/hub#t=…&embed=1
   ▼
<iframe src="https://bot/hub#t=…&embed=1">   the existing hub page
```

- The site key is known only to the two servers. The browser never sees it.
- The browser only receives a **short-lived hub token** (2 hours) for its own account.
- The patient can **disconnect** from the website page. "Sign out of Hub" in WhatsApp also removes the website link.

## 4. Bot changes (this repo)

**New setting:** `SITE_API_KEY` (Render, `sync:false`). While it is empty, all `/hub/api/site/*` endpoints answer 404.
`HUB_FRAME_ORIGINS` (default `https://aster-us.com https://aster.navo7.com`; `http://localhost:<port>` is also
accepted, only for testing the website on a computer).

**New tables**
- `site_links`: `account_id` (unique), `user_id`, `linked_at`.
- `site_link_codes`: `code_hash` (SHA-256), `account_id`, `expires_at` (10 min), `used_at`.
- `hub_tokens` gets two nullable columns: `source` (`whatsapp` | `site`) and `site_items` (JSON of the website requests). `site_items` is erased when the session expires (scheduler, every tick), is replaced, or the account is disconnected.

**New endpoints** (all need `X-Site-Key`; account id in the body or query, a string up to 64 chars)

| Method | Path | Does |
|---|---|---|
| GET | `/hub/api/site/status?account_id=` | `{linked, name}` (the WhatsApp first name, e.g. "Emily"; never the phone number) |
| POST | `/hub/api/site/link-code` | `{account_id}` → new 6-digit code (old unused codes for this account stop working). Returns `{code, expires_in, message, whatsapp_url}`; `whatsapp_url` is null until `WHATSAPP_DISPLAY_NUMBER` is set |
| POST | `/hub/api/site/session` | `{account_id, manage_url?, items:[{reference?, service, provider?, location?, start? (ISO local time), status?}] (≤50)}` → `{url, expires_in}` with a 2-hour site token. Older site tokens of the user are revoked. 409 if not linked. `manage_url` is kept only if it is https on a `HUB_FRAME_ORIGINS` origin |
| DELETE | `/hub/api/site/link?account_id=` | Disconnect: removes the link, revokes site tokens |

Limits: 5 link codes per account per hour; 60 calls a minute per account.

**WhatsApp:** a message `LINK 123456` (also `link 123456`) is handled before the AI. Valid code →
link the account (replaces an earlier link of that account), reply "✅ Your Aster website account is now connected to My Care Hub."
Wrong / expired → a short "That code didn't work, please get a new one on the website". 5 wrong tries an hour → wait.
The user must have accepted the privacy notice first (same as the hub link).

**Hub page:** `/hub` sends `Content-Security-Policy: frame-ancestors <HUB_FRAME_ORIGINS>` instead of
`X-Frame-Options: DENY`. With `embed=1` in the link it hides its own Aster header and the sign-out button,
opens WhatsApp links in a new tab, posts `{type: "aster-hub-height", height}` to the parent page whenever its height
changes (the website sets the frame height from it), and shows website requests (read-only, "Requested on the website",
with a "Manage on My Appointments" link). Products and the device can be changed as today.

**Privacy page / sign-out:** "Sign out of Hub" also deletes the website link. `wipe_user_data` deletes links and codes.

## 5. Website changes (~/aster-clinicsystem, its own 7-step workflow, new feature F-058, version 1.6.0)

- Two new admin settings in `PlatformSettingKey` (so no platform environment variable is needed; the admin pastes them on the Settings page):
  `APP_ASTER_BOT_URL` (not secret) and `APP_ASTER_BOT_SITE_KEY` (secret).
- New `carehub` package: `CareHubClient` (calls the bot, 10 s timeout) and `PatientCareHubController`
  under `/api/patient/care-hub` (patient role, CSRF as today): `GET status`, `POST link-code`, `POST session`, `DELETE link`.
  `session` sends the patient's own appointment requests (service, doctor, store, time, status, reference).
- No database change, no Flyway migration.
- Vue: new page `CareHubPage.vue` at `/care-hub`. Not linked → code card with "Open WhatsApp", a "I sent it" check
  (polls status every 3 s for up to 10 min), and the website requests underneath. Linked → the embedded hub, and a small
  "Disconnect WhatsApp" link. Bot not configured or down → friendly message, My Appointments still works.
- Nav: "My Care Hub" next to "My Appointments" (desktop and mobile). My Appointments page: a card "See everything in My Care Hub".
- Docs: 01 / 02 (F-058) / 03 / progress board, QA report, release sheet; deploy only after the owner says "确认上线".

## 6. Phases

| Phase | What | Deploy |
|---|---|---|
| W1 | Bot: tables, site API, `LINK` command, frame header, embed mode, website items in the hub page, tests | push to `main` (Render) |
| W2 | Website: settings keys, backend client + controller, Care Hub page, nav, tests, local run against the live bot | local only |
| W3 | Website QA + release rehearsal (v1.6.0) | upload after "确认上线" |

## 7. What the owner needs to do

1. Render (bot): set `SITE_API_KEY` to a long random value (and `WHATSAPP_DISPLAY_NUMBER`, if not done yet).
2. Website admin → Settings: paste the bot URL and the same site key.

Never paste the key in the chat.
