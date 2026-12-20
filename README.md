# WhatsApp Bot with Outbound Template Messaging

A FastAPI service for the WhatsApp Cloud API (direct Meta integration, no BSP). It does two jobs:

- **Inbound bot.** A customer sends "Hi" and the bot replies with a welcome message and a menu.
- **Outbound templates.** Business-initiated messages to people who opted in, sent as approved templates, with campaigns, rate limits, opt-out handling, delivery tracking and reporting. Replies to a campaign message enter the same welcome and menu flow.

WhatsApp only allows approved templates outside the 24-hour customer service window. Everything outbound in this repository is built around that rule and around opt-in.

> Sending is **off by default** (`OUTBOUND_ENABLED=false`). Nothing leaves the system until you turn that on.

## Contents

1. [How it fits together](#how-it-fits-together)
2. [Setup](#setup)
3. [What you must provide on the Meta side](#what-you-must-provide-on-the-meta-side)
4. [Configuration (every environment variable)](#configuration)
5. [Chosen options](#chosen-options)
6. [Preflight and the first test send](#preflight-and-the-first-test-send)
7. [Running outbound: templates, contacts, campaigns](#running-outbound)
8. [Admin REST API](#admin-rest-api)
9. [Rollout order](#rollout-order)
10. [Operational limits](#operational-limits)
11. [How the system protects you](#how-the-system-protects-you)
12. [Docker](#docker)
13. [Testing](#testing)
14. [Troubleshooting](#troubleshooting)
15. [Known gaps](#known-gaps)

## How it fits together

Three processes share one MongoDB database.

| Process | Command | Job |
|---|---|---|
| API | `uvicorn app.main:app` | Webhook endpoint (`/webhook`), `/health`, admin API (`/admin`) |
| Campaign worker | `python -m app.workers.campaign_worker` (or `python -m app.cli worker`) | Sends queued campaign messages. Only one worker is active at a time (a MongoDB lease lock). |
| CLI | `python -m app.cli <command>` | Operator commands and the preflight check |

Webhooks are stored first, acknowledged with 200, then processed in the background with retries. Status events (`sent`, `delivered`, `read`, `failed`) update the outbound message and the campaign recipient. MongoDB is the only infrastructure. There is no Redis or external queue.

```
app/
  main.py                 FastAPI app, lifespan, /health
  cli.py                  python -m app.cli
  config.py               all settings (environment variables)
  routers/webhook.py      Meta webhook (verify + receive)
  routers/admin.py        /admin API (X-API-Key)
  services/
    events.py             webhook event ledger, dispatch, retry sweeper
    whatsapp.py           Meta Graph client (retry only on throttle codes)
    meta_errors.py        Meta error code classifier
    templates.py          template sync, create, header upload, status events
    preflight.py          read-only account checks
    contacts.py optout.py suppression.py   contacts, consent, opt-out
    outbound.py           payload builder, send gate, send + error handling
    rate_limiter.py       global rate, per-recipient pacing, daily budget, send window
    campaigns.py          campaign lifecycle, recipient queue, dry run
    status.py reporting.py account_events.py   status tracking, reports, quality/tier events
    message_handler.py flow.py   inbound bot and reply handover
    admin_actions.py      logic shared by the admin API and the CLI
  workers/campaign_worker.py
tests/                    pytest suite with a fake Meta server and an in-memory MongoDB
deployment/               Dockerfile, docker-compose.yml
docs/meta-whatsapp-api-research.md   Meta sources used
```

## Setup

Requires Python 3.11 or newer (developed on 3.15) and MongoDB 7.

```powershell
python -m venv venv
venv\Scripts\activate            # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
copy .env.example .env           # macOS/Linux: cp .env.example .env
```

Fill in `.env` (see [Configuration](#configuration)), then:

```powershell
uvicorn app.main:app --port 8000                   # API
python -m app.workers.campaign_worker              # worker, separate terminal
python -m app.cli preflight                        # check the Meta account
```

The API refuses to start if the database is unreachable, if the four core WhatsApp settings are blank, or if `WHATSAPP_APP_SECRET` is unset while `ALLOW_UNSIGNED_WEBHOOKS` is false. `/health` returns 503 when the database is down.

## What you must provide on the Meta side

The code cannot do these for you. Preflight reports which ones are still missing.

1. **A Meta developer app** with the WhatsApp product, and its **App ID** (`WHATSAPP_APP_ID`) and **App Secret** (`WHATSAPP_APP_SECRET`).
2. **A WhatsApp Business Account (WABA)** and its ID (`WHATSAPP_BUSINESS_ACCOUNT_ID`).
3. **A phone number** registered on the WABA and its Phone Number ID (`WHATSAPP_PHONE_NUMBER_ID`). The number needs an approved display name.
4. **A System User token** with `whatsapp_business_messaging` and `whatsapp_business_management`, with access to the WABA (`WHATSAPP_API_TOKEN`). A temporary token from the dashboard works for the first tests but expires within hours.
5. **A payment method on the WABA.** Without it, sends fail with error 131042. The API does not expose payment status, so preflight can only warn.
6. **Business verification** in Meta Business Manager. It raises the daily unique-recipient limit from 250 to 2,000 and the template cap from 250 to 6,000. Allow days to weeks.
7. **A public HTTPS webhook URL** (`https://<host>/webhook`) with a verify token you choose (`WEBHOOK_VERIFY_TOKEN`) and the app subscribed to these fields: `messages`, `message_template_status_update`, `message_template_quality_update`, `phone_number_quality_update`, `account_update`, `account_alerts`, `business_capability_update`, `user_preferences`.
8. **App subscription to the WABA.** Dashboard subscription and app-to-WABA subscription are separate. Run once, with a management token (the application never does this at startup):
   ```bash
   curl -X POST "https://graph.facebook.com/v26.0/<WABA_ID>/subscribed_apps" -H "Authorization: Bearer <TOKEN>"
   ```
9. **Approved templates.** Submit them with `python -m app.cli templates create` or in WhatsApp Manager. Review takes up to about 24 hours.
10. **Consent evidence for every contact** (see [Contacts](#contacts)). This is your obligation under WhatsApp policy. The importer rejects rows without it.

Never commit tokens. `.env` is ignored by git; `.env.example` holds names and safe defaults only.

## Configuration

All settings are environment variables, read by `app/config.py` and listed in `.env.example`. Every variable has a default, so the CLI can start with nothing set and `preflight` can report what is missing.

### Meta and webhook

| Variable | Default | Purpose |
|---|---|---|
| `WHATSAPP_API_TOKEN` | empty | Graph API access token. Read on every request, so rotating it needs no restart. |
| `WHATSAPP_PHONE_NUMBER_ID` | empty | Sending phone number ID. |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | empty | WABA ID (templates, subscriptions, phone numbers). |
| `WHATSAPP_APP_ID` | empty | Meta app ID. Needed for header media uploads, token checks and the subscription check. |
| `WHATSAPP_APP_SECRET` | unset | Verifies `X-Hub-Signature-256` on webhooks. Required at startup unless `ALLOW_UNSIGNED_WEBHOOKS=true`. |
| `WEBHOOK_VERIFY_TOKEN` | empty | Value you set in the dashboard for webhook verification. |
| `WHATSAPP_API_VERSION` | `v26.0` | Graph API version. See [Known gaps](#known-gaps). |
| `WHATSAPP_API_BASE_URL` | `https://graph.facebook.com` | Graph host. Tests point it at the fake Meta server. |
| `WHATSAPP_API_TIMEOUT_SECONDS` | `15` | Request timeout. |
| `WHATSAPP_API_MAX_RETRIES` | `1` | Retries for throttle responses only. 5xx and timeouts are never blindly retried, because that could message a customer twice. |
| `ALLOW_UNSIGNED_WEBHOOKS` | `false` | Accept unsigned webhooks. Local testing only. |

### Database and application

| Variable | Default | Purpose |
|---|---|---|
| `MONGODB_URL` | `mongodb://localhost:27017` | Connection string. Include credentials in production. |
| `MONGODB_DB_NAME` | `whatsapp_bot` | Database name. |
| `MONGO_ROOT_USERNAME`, `MONGO_ROOT_PASSWORD` | empty | Root user of the compose MongoDB container. Read by `docker-compose.yml` only, not by the Python code. |
| `APP_HOST`, `APP_PORT` | `0.0.0.0`, `8000` | Bind address when running `python -m app.main`. |
| `ENVIRONMENT` | `development` | `/docs` and `/redoc` are served only in `development`. |
| `LOG_LEVEL` | `INFO` | Log level. Logs mask phone numbers and never contain message text. |

### Admin API

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_API_KEY` | empty | Key for `/admin` (`X-API-Key` header). While empty, `/admin` answers 503. Use a long random value. |
| `ADMIN_ALLOWED_ORIGINS` | empty | Comma-separated browser origins for CORS. Empty disables CORS. Credentials are never allowed. |

### Outbound sending

| Variable | Default | Purpose |
|---|---|---|
| `OUTBOUND_ENABLED` | `false` | Kill switch. While false the worker sends nothing and `send-test` refuses. |
| `TEST_SEND_ALLOWLIST` | empty | Comma-separated E.164 numbers that `send-test` may message. |
| `DEFAULT_COUNTRY_CODE` | empty | Digits without `+`. When set, numbers without a country code are accepted; when empty, strict E.164 is required. |
| `DEFAULT_TEMPLATE_LANGUAGE` | `en_US` | Template language when a campaign or contact names none. |
| `OPT_OUT_KEYWORDS` | `stop,unsubscribe,cancel,end,quit,optout` | Exact-match words (case and spacing ignored) that opt a contact out. |
| `BLOCK_MARKETING_TO_US_NUMBERS` | `true` | Refuse marketing templates to `+1` numbers. WhatsApp does not deliver them. |
| `ALERT_WEBHOOK_URL` | empty | Optional Slack-compatible webhook (`{"text": ...}`) for alerts. Alerts always go to the log too. |

### Rate limits and scheduling

| Variable | Default | Purpose |
|---|---|---|
| `SEND_RATE_PER_SECOND` | `5` | Global send rate. Far below Meta's 80/s default on purpose. |
| `PER_RECIPIENT_MIN_INTERVAL_SECONDS` | `6` | Minimum gap between two messages to one recipient (Meta's pair limit). |
| `DAILY_LIMIT_FALLBACK` | `250` | Unique recipients per 24 hours, used until the real messaging limit is synced from Meta. |
| `DAILY_LIMIT_SAFETY_MARGIN` | `0.8` | Fraction of the messaging limit the worker may use. |
| `SEND_WINDOW_START_HOUR`, `SEND_WINDOW_END_HOUR` | `9`, `21` | Local hours in which campaigns send (start inclusive, end exclusive). |
| `SEND_WINDOW_TIMEZONE` | `Asia/Kolkata` | IANA time zone of the window. A contact's `timezone` overrides it. |

### Worker and event pipeline

| Variable | Default | Purpose |
|---|---|---|
| `SENDING_LEASE_SECONDS` | `120` | How long a recipient may stay in `sending` before the worker treats the attempt as interrupted. |
| `WORKER_POLL_INTERVAL_SECONDS` | `2` | Seconds between queue polls. |
| `UNKNOWN_RECONCILE_MINUTES` | `60` | How long an `unknown` send waits for a status webhook before it is left for an operator. |
| `WEBHOOK_EVENT_RETENTION_DAYS` | `30` | TTL of stored webhook payloads. |
| `INBOUND_MESSAGE_RETENTION_DAYS` | `90` | TTL of stored inbound messages. |
| `EVENT_LEASE_SECONDS` | `120` | Lease on a webhook event being processed. |
| `EVENT_MAX_ATTEMPTS` | `8` | Attempts before an event is marked `dead` and an alert is raised. |
| `EVENT_RETRY_INTERVAL_SECONDS` | `30` | Interval of the sweeper that retries failed or stale events. |

## Chosen options

These were open decisions. Each is one setting or one module, so changing it is small.

| Question | Choice | How to change it |
|---|---|---|
| Queue and hosting | MongoDB-backed worker, one process, one active worker via a lease lock. No Redis. | Replace `campaigns.py` claim and complete calls. |
| Template scope (v1) | Body text, optional text or image header, quick-reply and URL buttons. Marketing and utility. Other components and authentication templates are rejected at create time with a clear error. | `SUPPORTED_COMPONENTS` in `templates.py`. |
| Languages | `en_US` default. Language is part of a template's identity `(name, language)`. A contact's `language` picks the variant if it exists, otherwise the campaign language. | `DEFAULT_TEMPLATE_LANGUAGE`. |
| Admin interface | REST `/admin` with an API key plus the CLI. Both call the same functions. | `ADMIN_API_KEY`. |
| Send windows | Daily window 09:00 to 21:00 in `Asia/Kolkata`, plus optional `schedule_at`. | `SEND_WINDOW_*`. |
| Alerting | Log line plus optional Slack-compatible webhook. | `ALERT_WEBHOOK_URL`. |
| Kill switch | `OUTBOUND_ENABLED=false` by default. | Set to `true` when ready. |
| Phone format | Strict E.164 unless `DEFAULT_COUNTRY_CODE` is set. | `DEFAULT_COUNTRY_CODE`. |

## Preflight and the first test send

Preflight is read-only. It checks which settings are present (names only, never values), whether the token is valid and unexpired and has both scopes, whether the phone number belongs to the WABA, its status, quality rating and messaging limit, the WABA review status, whether this app is subscribed with the required webhook fields, and the state, category, language and quality of each template. Payment status is reported as a warning because the API does not expose it.

```bash
python -m app.cli preflight            # one line per check, exit code 1 if any check FAILs
python -m app.cli preflight --json     # the same as JSON
```

Fix every FAIL before sending. Then send one message to your own phone:

```bash
# .env: OUTBOUND_ENABLED=true   TEST_SEND_ALLOWLIST=+91XXXXXXXXXX
python -m app.cli send-test --to +91XXXXXXXXXX --template hello_world --language en_US
python -m app.cli send-test --to +91XXXXXXXXXX --template order_update --language en_US --param Asha --param A-100
```

`send-test` refuses numbers outside `TEST_SEND_ALLOWLIST` and refuses while `OUTBOUND_ENABLED` is false, before any request is made. `--param` fills body variables in order. A test send is not tied to a contact or campaign and is not stored.

On Meta's test number, `hello_world` is available without creating a template.

## Running outbound

### Templates

```bash
python -m app.cli templates sync                       # pull every template of the WABA
python -m app.cli templates list
python -m app.cli templates upload-header --file banner.png   # prints a handle for an image header
python -m app.cli templates create --file template.json
```

`template.json` uses Meta's shape. Example body-only utility template:

```json
{
  "name": "order_update",
  "language": "en_US",
  "category": "UTILITY",
  "components": [
    {
      "type": "BODY",
      "text": "Hi {{1}}, your order {{2}} has shipped.",
      "example": {"body_text": [["Asha", "A-100"]]}
    }
  ]
}
```

Names are lowercase letters, digits and underscores. Meta requires example values. A template must be `APPROVED` before it can be sent; status changes arrive by webhook and `templates sync` refreshes them. Meta allows 100 template creations per hour.

### Contacts

Import a CSV. Every row needs proof of consent:

```csv
phone,name,language,timezone,opt_in_source,opt_in_consent_text,opt_in_timestamp,categories,evidence_ref,city
+919876543210,Asha,en_US,Asia/Kolkata,website_form,I agree to receive order updates on WhatsApp from Acme,2025-01-15T10:00:00Z,utility|marketing,form-8841,Pune
```

- Required: a valid phone, `opt_in_source`, `opt_in_consent_text`, `opt_in_timestamp` (ISO 8601, not in the future) and `categories` (`marketing`, `utility`, `authentication`, separated by `|` or `;`).
- Rows that miss any of these, have an invalid phone, or belong to a contact who opted out are rejected and listed with a reason. The rest are imported.
- Any other column (for example `city`) is stored as an attribute usable in campaign parameters as `$attributes.city`.

```bash
python -m app.cli contacts import --file contacts.csv
```

### Campaigns

`campaign.json`:

```json
{
  "name": "May shipping update",
  "template_name": "order_update",
  "default_language": "en_US",
  "schedule_at": "2025-06-01T09:00:00+05:30",
  "param_map": {"body": ["$name", "$attributes.order_id"]},
  "audience": {"opt_in.status": "opted_in"}
}
```

`param_map` has the shape of the template parameters: `body`, `header` (text, or an `https` image link) and `buttons`. A string starting with `$` reads a contact field, anything else is used as is. `audience` is a MongoDB filter on contacts and defaults to every opted-in contact. `schedule_at` and `default_language` are optional.

```bash
python -m app.cli campaign create --file campaign.json       # prints the campaign id (a draft, nothing sent)
python -m app.cli campaign dry-run <id>                      # who would be sent to, why others are skipped, whether it fits today's budget; never calls Meta
python -m app.cli campaign start <id>                        # queues the audience, then starts; also resumes a paused campaign
python -m app.cli campaign pause <id>
python -m app.cli campaign cancel <id>                       # cancels recipients not yet sent
python -m app.cli campaign report <id>                       # counts by state, failures by Meta code, billable messages, replies, template quality
python -m app.cli worker                                     # the process that actually sends
```

The report counts billable messages per category from the pricing data Meta puts in status webhooks. Meta sends the category and billing model, not an amount, so multiply by your rate card for cost.

## Admin REST API

Every route needs `X-API-Key: <ADMIN_API_KEY>`. The router answers 503 while `ADMIN_API_KEY` is empty and 401 for a missing or wrong key.

| Method and path | Action |
|---|---|
| `GET /admin/templates` | List stored templates |
| `POST /admin/templates/sync` | Pull templates from Meta |
| `POST /admin/templates` | Validate and submit a template spec (JSON body, same as `template.json`) |
| `POST /admin/contacts/import` | CSV upload (`multipart/form-data`, field `file`, up to 5 MB). Returns `accepted` and `rejected[]` |
| `POST /admin/campaigns` | Create a draft (JSON body, same as `campaign.json`) |
| `POST /admin/campaigns/{id}/dry-run` | Evaluate without sending |
| `POST /admin/campaigns/{id}/start` | Queue the audience and start or resume |
| `POST /admin/campaigns/{id}/pause` | Pause |
| `POST /admin/campaigns/{id}/cancel` | Cancel unsent recipients |
| `GET /admin/campaigns/{id}/report` | Campaign report |
| `POST /admin/send-test` | `{"to": "+91...", "template": "...", "language": "en_US", "params": ["..."]}`. Same refusals as the CLI (409 while disabled, 403 outside the allowlist) |

```bash
curl -H "X-API-Key: $ADMIN_API_KEY" -F file=@contacts.csv http://localhost:8000/admin/contacts/import
```

Errors: 404 unknown campaign, 409 action not allowed in the campaign's state, 422 invalid input, 502 Meta rejected the request or could not be reached.

## Rollout order

1. **Meta test number and test WABA.** Relaxed limits, no payment method needed. Run `preflight`, `send-test` with `hello_world`, check delivery and status webhooks.
2. **Production number, internal allowlist only.** Ten numbers or fewer, via `send-test`.
3. **Pilot.** Import 50 to 200 opted-in contacts. Use a utility template first if the use case fits. Watch template quality, the 131049, 131050 and 131026 rates, and blocks. Always `campaign dry-run` first.
4. **Ramp inside the daily limit.** 250 unique recipients per day until the account is verified, then 2,000. Check the quality rating daily. The worker pauses on circuit-breaker errors, but a human should look at Medium or Low quality.
5. **Marketing campaigns** only after a clean pilot. Keep `OUTBOUND_ENABLED` as the kill switch.

## Operational limits

Facts from Meta's documentation that shape how the system behaves. Meta changes these pages often, so re-check them before a large send.

- **Templates are the only way to start a conversation.** Free-form messages work only inside the 24-hour window after the customer's last message. Error 131047 means the window is closed.
- **Opt-in is required** before sending templates. It must say that the person agrees to receive messages and name your business.
- **Messaging limit:** unique recipients you can start conversations with in a moving 24 hours. New portfolios start at 250. Business verification or 2,000 delivered template messages to unique users in 30 days at high quality raises it to 2,000, then 10,000, 100,000 and unlimited. The worker reads the live value (`whatsapp_business_manager_messaging_limit`) and uses `DAILY_LIMIT_SAFETY_MARGIN` of it, counted across all campaigns.
- **Throughput:** 80 messages per second per number by default. Error 130429 means too fast.
- **Pair limit:** one message every 6 seconds to the same recipient (error 131056). Enforced by `PER_RECIPIENT_MIN_INTERVAL_SECONDS`.
- **Management API calls** (templates, subscriptions, phone numbers): 200 per hour per app per WABA by default. Template creation: 100 per hour.
- **Per-user marketing limit (131049):** WhatsApp may refuse a marketing template to a user who received many. The recipient is deferred at least 24 hours and not retried sooner.
- **No marketing to US (+1) numbers.** WhatsApp does not deliver them. `BLOCK_MARKETING_TO_US_NUMBERS` skips them.
- **User marketing opt-out (131050):** the contact is suppressed and never retried. The `user_preferences` webhook reports stop and resume.
- **Template pacing:** a new, paused or low-quality template may have messages held (`held_for_quality_assessment`). Bad feedback pauses the template and drops held messages with 132015.
- **Quality:** blocks, reports and mutes over 7 days drive the quality rating. Low quality can cut limits and pause templates. Sending to people who did not opt in is the main cause.
- **Cost:** each delivered template is charged by category and recipient country. Check the live rate card. Pricing changes are scheduled for October 2026 and January 2027.
- **BSUID:** users can adopt usernames. Webhooks always carry a business-scoped user ID and may omit the phone number. Contacts are stored by phone and/or BSUID.
- **Status webhooks:** `read` can arrive without `delivered`, and events can arrive out of order. The state machine never moves a status backwards. Meta retries webhook delivery for up to 7 days.

## How the system protects you

- **Consent gate.** A message is sent only when the contact opted in for that template's category, is not suppressed, the template is `APPROVED` and not paused, the parameters fit, and the number is valid E.164.
- **Opt-out.** A customer who sends one of `OPT_OUT_KEYWORDS` (exact match, so "stop talking nonsense" does nothing) or taps a stop button is suppressed and gets one confirmation. Opt-outs from WhatsApp itself arrive through `user_preferences`.
- **No double sends.** The outbound record is written before the Meta call. After a timeout or 5xx the recipient becomes `unknown` and is never resent automatically; the status webhook carries `biz_opaque_callback_data` and resolves it. Recipients are unique per campaign and contact, and one worker holds the lease.
- **Circuit breaker.** Errors 131048 (spam rate), 131042 (payment), 190 (token) and 368 (account restricted) stop all sending and raise an alert.
- **Privacy.** Logs mask phone numbers and contain no message text. Inbound messages keep a reduced set of fields and expire (`INBOUND_MESSAGE_RETENTION_DAYS`).
- **Webhook safety.** Signatures are required, raw events are stored before processing, duplicate deliveries are processed once, and failed events retry up to `EVENT_MAX_ATTEMPTS`.
- **Admin safety.** No default key, constant-time comparison, no CORS by default.

## Docker

```bash
docker compose -f deployment/docker-compose.yml up -d
```

This starts the API, the campaign worker and a MongoDB 7 container with no published port. Set `MONGO_ROOT_USERNAME`, `MONGO_ROOT_PASSWORD` and a `MONGODB_URL` that includes them (for example `mongodb://user:password@mongodb:27017/?authSource=admin`). The compose file passes the core settings through. To change a setting it does not list (send limits, window, retention), add it to the `x-app-environment` block.

Run CLI commands inside the API container:

```bash
docker compose -f deployment/docker-compose.yml exec whatsapp-bot python -m app.cli preflight
```

The Dockerfile and compose file were reviewed but not built on the development machine (no Docker installed).

## Testing

```powershell
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

No test calls Meta or needs a real MongoDB. The suite uses `mongomock-motor` and a fake Meta server (`tests/fake_meta.py`). Credentials are set to fake values in `tests/conftest.py`, so the tests do not depend on your shell or `.env`. The CLI tests start `python -m app.cli` as a subprocess against the fake server, and take a few seconds each for that reason.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Webhook POST returns 403 | `WHATSAPP_APP_SECRET` does not match the Meta app, or a proxy changed the body. |
| Webhook verification fails | `WEBHOOK_VERIFY_TOKEN` differs from the dashboard value. |
| No webhooks arrive | App not subscribed to the WABA (step 8 above) or a webhook field is missing. `preflight` shows both. |
| `/admin` returns 503 | `ADMIN_API_KEY` is empty. |
| `send-test` refuses | `OUTBOUND_ENABLED` is false or the number is not in `TEST_SEND_ALLOWLIST`. |
| Campaign sits in `queued` | `OUTBOUND_ENABLED` is false, the worker is not running, the send window is closed, the daily budget is used, or the circuit breaker is open. Check the worker log. |
| Many `skipped` in the dry run | The `skipped` map lists reasons such as `not_opted_in_category`, `template_not_approved`, `us_marketing_blocked`. |
| Error 132001 | Template name or language does not exist or is not approved. Run `templates sync`. |
| Error 131042 | Add a payment method to the WABA. |
| Error 190 | Token expired or revoked. Set a new `WHATSAPP_API_TOKEN`; no restart is needed. |

## Known gaps

- **API version.** `WHATSAPP_API_VERSION` defaults to `v26.0` and could not be checked against a live account here. `preflight` exercises the endpoints with the configured version, so confirm it there before the first real send.
- **Docker.** Compose and Dockerfile changes were reviewed, not built.
- **Sending to BSUID-only contacts.** Contacts are stored and matched by BSUID, but campaigns send to phone numbers. Meta announced BSUID sending for mid-2026 and that page is marked subject to change.
- **Test sends are not recorded.** `send-test` does not write to the database, so a status webhook for it has no matching record.
- **Template scope.** Carousel, catalog, coupon, list, flow, location headers, video and document headers and authentication templates are not supported.
- **Cost.** The report counts billable messages and categories, not currency.

See [docs/meta-whatsapp-api-research.md](docs/meta-whatsapp-api-research.md) for the Meta sources behind these choices and [CONTRIBUTING.md](CONTRIBUTING.md) for development.

## License

MIT, see [LICENSE](LICENSE).
