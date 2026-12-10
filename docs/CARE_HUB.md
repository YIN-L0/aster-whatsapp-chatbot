# Nearby prices and My Care Hub — design (v1.0)

Status: **built and deployed 2026-12-10** – H1 nearby prices, H2 Care Hub data + WhatsApp, H3 web page + private
link + API, H4 demo seed (`#demo carehub [name]`) and docs. The website version of the hub is still to do (§5).
Decisions from the owner on 2026-12-10 are in §1. Two features:

- **A. Nearby prices** – when Aster searches for places near the user, each result shows the price and unit price of
  the service, found on the web; if no price is found, a clearly labelled estimate range.
- **B. My Care Hub** – "My Care & Follow-ups" in WhatsApp becomes "My Care Hub", and a private web page shows the
  user's services (appointments), products (supply tracking) and devices, modelled on the client's
  "care hub" mock-up (header, three summary tiles, tabs All care / Services / Products / Devices, one card per item).

Partners in this repo are fictional stand-ins (real names are never written in the repo):
Essence Aesthetics & Wellness, Helix & Harvest, Strideline Coaching, PulseLoop, Brightwell Supplements.

---

## 1. Decisions (2026-12-10)

| Topic | Decision |
|---|---|
| Price source | Claude API web search (server tool): provider websites, directories, review sites. |
| Result format | Top 3 places, a short card each: name, address/area, phone or website, the service and its unit price with a source link. No price found → "No price found – typical range in your area: $X–$Y (estimate)". |
| When | Every time `search_nearby` runs, and when the user asks "how much is X near me". |
| Partner prices | Not web-searched (the names are fictional). Partner catalog files get demo unit prices, marked as demo. |
| Hub page | Served by this bot first (`/hub`); the Aster website can show it or use the same API later. |
| Hub login | Signed magic link sent in WhatsApp; no password; valid 7 days; can be revoked. |
| Products | The user tells Aster (chat or page): name, servings, date received. Aster counts down and reminds before run-out. |
| Devices | Demo only: the user can "connect" a PulseLoop device; battery, sync time and insights are sample data, labelled demo. |
| Hub buttons | Real actions go back to WhatsApp: Reschedule / Cancel open WhatsApp with the request pre-written (Essence bookings use the existing team handoff). Reorder opens the partner's (fake) checkout or the product link the user saved. |
| WhatsApp list | Rename + web link row (see §3.1). |
| Services shown | All appointments: Aster bookings and appointments the user told Aster about (`add_to_calendar`), with address and website when known. |

## 2. Feature A — nearby prices

### 2.1 Today

`search_nearby(query)` (app/agent.py) sends one Google Maps search link after the reply (`places.nearby_message`).
No list, no prices. Partner options come first through `find_services`.

### 2.2 Flow

```
user: "how much is botox near me?"
  └─ agent: find_services (partners, catalog prices)  ──►  partner card(s) if any match
  └─ agent: search_nearby(query="Botox", service="Botox, per unit")
        ├─ no location ──► need_location (unchanged)
        ├─ cache hit (same query + ZIP, < 24 h) ──► cards
        └─ app/price_search.lookup()  ── one Claude call with web search ──►  JSON (3 places + typical range)
              └─ verify ──► cards sent after the agent's reply (+ Maps link for more options)
           on error / timeout / OpenAI provider ──► the current Maps link only
```

### 2.3 The lookup call (`app/price_search.py`, new)

- Anthropic SDK, `AsyncAnthropic`, model = `ANTHROPIC_MODEL` (default `claude-opus-5-5`), `output_config.effort: low`.
  Setting `PRICE_SEARCH_MODEL` can override it.
- Tools: `{"type": "web_search_20250305", "name": "web_search", "max_uses": 4,
  "user_location": {"type": "approximate", "city", "region", "country": "US"}}` – only the area leaves the server
  (ZIP/city/state, as today; never a name, phone or health detail). The basic tool version is used on purpose: with
  the newer dynamic-filtering versions the search results can stay inside code execution, and the price check below
  needs to see them.
- Prompt: find up to 3 real places offering `<service>` near `<area>`; for each, the price and the **unit** for that
  service (per unit, per session, per month, per syringe, per bottle…) from the place's own website first, then
  booking sites, directories and review sites; give the page each price came from; then a typical price range for the
  area with its unit.
- Output: the JSON below, asked for in the answer text and parsed (more robust together with web search than a
  structured-output schema):

```json
{"places": [{"name": "", "address": "", "phone": "", "website": "", "service": "",
             "price": {"text": "$12–15", "unit": "per unit", "source_url": ""} }],
 "typical_range": {"low": 10, "high": 18, "unit": "per unit", "basis": "short reason"}}
```

- **Verification (server side, not trusted to the model):** a price is kept only if its `source_url` is one of the
  URLs the web search actually returned (or the answer cited) in that call – scheme, `www.`, query and trailing slash
  ignored; otherwise the price is dropped and that place shows the
  estimate line. Places without a name or without an address/website are dropped. At most 3.
- Limits: 45 s timeout (live runs took 6–9 s); one lookup per user per 20 s; result cached per (normalised query, ZIP) for 24 h in a new
  table `price_lookups` (saves cost when users ask again). Cost: web search is $10 per 1,000 searches, so about
  $0.05 or less per lookup (up to 5 searches) plus tokens.
- OpenAI provider (`LLM_PROVIDER=openai`): no lookup, Maps link only (as today).

### 2.4 The message

```
📍 Botox near Carmel, IN 46032 – not Aster partners

1. Glow Med Spa
   123 Main St, Carmel · (317) 555-0100 · glowmedspa.com
   Botox: $12–14 per unit (source: glowmedspa.com/pricing)

2. Northside Aesthetics
   45 Range Line Rd, Carmel · northsideaesthetics.com
   No price found – typical in your area: $10–18 per unit (estimate)

3. …

More options: <Google Maps link>
_Prices come from public websites and may be out of date. Aster hasn't reviewed these places – confirm the price,
credentials and reviews before you book._
```

The agent also gets the cards as the tool result, so "book the second one" can continue with `add_to_calendar`
(name, address and website carried over).

### 2.5 Partner prices

`price_text` in strideline.yaml, pulseloop.yaml and brightwell.yaml gets a demo unit price (e.g. "$75 per session",
"$249 device + $6/month", "$32 per 30-day bottle"), with a `# demo price` comment. Partner cards already show
`price_text`; no web search for partners.

### 2.6 Rules kept

Never for emergencies (911). No medical claims about the places. Partners are never ranked lower because an outside
place is cheaper, and outside places are never called recommended.

## 3. Feature B — My Care Hub

### 3.1 WhatsApp

Hub row "My Care & Follow-ups" → **"My Care Hub"** (description: "Visits, products, devices and reminders").
Its list (`app/care.py`, max 10 rows, titles ≤ 24 characters):

| Row | Does |
|---|---|
| Open My Care Hub | Sends the private web link (§3.3) with a one-line summary: "2 upcoming visits · 2 products · 1 device" |
| My Appointments | As today |
| My Products | Text list: name, days left, reorder date; buttons Add a product / Back |
| My Devices | Text list (demo); buttons Connect a device / Back |
| My Reminders | As today, plus reorder reminders |
| Book an Appointment | As today |
| Treatment & Recovery | As today |
| Change or Cancel | As today |
| Back to Hub | As today |

`/care` and `/aftercare` open this list; the command description in scripts/setup_whatsapp_commands.py changes to
"My Care Hub: visits, products, devices".

New agent tools: `track_product(name, servings_total, servings_per_day=1, received_on, reorder_url?)`,
`update_product(product, new_pack | servings_left | change (per day / pack size, servings left kept) | stop)` and
`update_appointment(appointment, reschedule | cancel)` for appointments the user added. The context gets a
`CARE HUB:` line with the products and own appointments and their short ids. So "I just started a 60-capsule bottle of vitamin D"
works in chat. No doses are suggested (rule from the weight/gut decisions); Aster only counts what the user said.

### 3.2 Data

New tables (created by `create_all`; new nullable columns through the existing upgrade helper in app/db.py):

- `user_products`: id, user_id, name, category (supplement|skincare|other), provider_slug (partner or null),
  servings_total, servings_per_day (default 1), received_on (date), reorder_url, lead_days (default 6),
  status (active|stopped).
  Days left = servings_total / servings_per_day − days since received_on (never below 0).
  Run-out = received_on + servings_total / servings_per_day; recommended reorder = run-out − lead_days.
  Badge: "Reorder soon" from 3 days before the reorder date (days left ≤ lead_days + 3, as in the mock-up: 8 days
  left → Reorder soon), "Run out" at 0, else "On track".
- `user_devices`: id, user_id, provider_slug (pulseloop), name, connected_at, demo (always true for now).
  Demo numbers (battery, last synced, sleep/activity/recovery) are made from the user id and today's date so they
  look stable within a day.
- `hub_tokens`: id, user_id, token_hash (SHA-256), expires_at, revoked_at, last_used_at. The raw token is only in
  the link.
- `appointments`: new nullable column `website`.
- `checkins`: new kind `product_reorder` (product_id in a new nullable column), due on the reorder date at 10:00
  local time, re-planned when the supply is updated; respects STOP / proactive opt-in and the 24-hour rule like the
  other reminders. Message: "Your Vitamin C runs out around Dec 16 – a good time to reorder." + buttons Reorder /
  Update supply / Hub.

Delete my data (Privacy & Settings) also deletes these rows.

### 3.3 Login (magic link)

- "Open My Care Hub" makes a new token (`secrets.token_urlsafe(32)`), stores its hash, expires in 7 days, revokes the
  user's older tokens, and sends `https://<PUBLIC_BASE_URL>/hub#t=<token>`. The token sits after `#`, so it is never
  sent to the server in the page request or in logs; the page script reads it, keeps it in `sessionStorage`, removes
  it from the address bar, and sends it as `Authorization: Bearer` to the API.
- Expired or revoked → the page says "This link has expired – type HUB in WhatsApp → My Care Hub for a new one."
- Privacy & Settings gets "Sign out of Care Hub" (revokes all tokens).
- Page headers: `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex`.
- Web-chat users (no WhatsApp) get the same link inside the web chat.

### 3.4 Web page (`app/static/hub.html`, plain HTML/CSS/JS like chat.html)

Layout from the mock-up: Aster header with "My wellness journey" pill; title "My Care Hub" and subtitle; three
tiles (upcoming visits, active products, connected devices); tabs All care / Services / Products / Devices.

- **Service card**: icon, service, provider kind · provider name, status badge (Confirmed / Awaiting confirmation),
  next appointment date and time, address or "Virtual", "Visit provider website ↗", buttons Reschedule,
  Cancel appointment, View details (opens a panel with notes and add-to-calendar links).
- **Product card**: name, category · N-day supply, badge, "N days left", "x of y servings remaining", progress bar,
  last received, estimated run-out, recommended reorder (bold when soon), Aster reminder strip when soon, buttons
  Update supply (inline form) and Reorder now → (only when a link is known). "+ Add a product".
- **Device card**: name, "Sleep · Activity · Recovery", Connected badge, last synced, battery, buttons Manage device
  (disconnect) and View insights (demo panel). "+ Connect a new device" (demo PulseLoop only). Footer
  "Illustrative demo · Sample device data".
- Mobile first; neutral Aster palette (dark green, light grey), no partner branding.

**Reschedule / Cancel**: open `https://wa.me/<bot number>?text=<pre-written request>`, e.g. "I'd like to reschedule
my Botox Treatment on Dec 18, 2:30 PM". In WhatsApp the agent handles it: Essence bookings → existing
`booking_change` handoff; appointments the user added → ask the new time and update the saved one (new
`update_appointment` tool) or remove it. Web-chat users get a link to the web chat instead.

### 3.5 API (`app/hub.py`, router prefix `/hub`)

| Method | Path | Does |
|---|---|---|
| GET | `/hub` | The page (no data in it) |
| GET | `/hub/api/summary` | Tiles + services + products + devices for the token's user |
| POST | `/hub/api/products` | Add a product |
| PATCH | `/hub/api/products/{id}` | Update supply (new bottle today / servings left) or stop |
| POST | `/hub/api/devices` | Connect the demo device |
| DELETE | `/hub/api/devices/{id}` | Disconnect |

Every call checks the token (hash, not expired, not revoked) and only touches that user's rows (404 otherwise).
Rate limit 60 requests/minute per token. The same JSON is what the Aster website will use later (with its site API key
and patient account id instead of the token) – to be added to WEBSITE_API_SPEC.md in its own phase.

## 4. Phases (stop for review after each)

| Phase | Scope | Tests |
|---|---|---|
| H1 | Nearby prices: `price_search.py`, `price_lookups` table, `search_nearby` change, message format, demo partner prices, docs/LOCATION_CALENDAR.md update | Fake Anthropic transport: cards built; unsourced price dropped → estimate line; timeout/error → Maps link; cache hit; OpenAI provider → link only; no location → need_location. One live run with a real key (costs a few cents – asked first). |
| H2 | Care Hub data + WhatsApp: tables, product math, reorder reminders, rename + new list rows, My Products / My Devices messages, `track_product` / `update_product` / `update_appointment` tools, delete-my-data | Days-left/run-out math incl. edge cases; reminder scheduled/rescheduled/cancelled by STOP; list rows ≤ 24 chars and ≤ 10; router tests for each row |
| H3 | Web page + magic link + API | Token: valid / expired / revoked / other user's ids → 401/404; summary JSON shape; add/update product from the page re-plans the reminder; page loads in a browser (screenshot) |
| H4 | Demo + docs: demo seed matching the mock-up (2 visits, 2 products, 1 device), DEMO_SCRIPT.md, README; website integration notes | Full suite; manual WhatsApp/web-chat walk-through |

## 5. Open points

- GymsciensX's fictional name and what it does (still not known) – not needed for these phases.
- Bot WhatsApp number for the `wa.me` link: setting `WHATSAPP_DISPLAY_NUMBER` (digits with country code). Not set,
  or a web-chat user: Reschedule / Cancel copy the request text for the user to paste in the chat instead.
- Later: real device sync (PulseLoop API), real partner orders, and the website showing the hub (the API is ready
  for it; website access by site key + account id is described in WEBSITE_API_SPEC.md).
