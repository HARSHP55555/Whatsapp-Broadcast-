# Meta WhatsApp Cloud API Research

Research date: 2026-09-28. These are the first-party sources used for the implementation.

## Sources and decisions

| Area | Official source | Decision |
| --- | --- | --- |
| Product/API overview | https://developers.facebook.com/docs/whatsapp/cloud-api/ | Use Cloud API and Graph API resource IDs, not the deprecated On-Premises API. |
| Graph versioning | https://developers.facebook.com/docs/graph-api/changelog and https://developers.facebook.com/docs/graph-api/guides/versioning | Keep the API version configurable and explicitly default this project to `v26.0`. Meta's current WhatsApp examples may show an older version, so the configured version should be verified against the account before deployment. |
| Authentication | https://developers.facebook.com/documentation/business-messaging/whatsapp/access-tokens | Temporary user tokens are for testing; system-user tokens are the production credential path. Send them only as `Authorization: Bearer ...`. |
| Permissions | https://developers.facebook.com/documentation/business-messaging/whatsapp/permissions | Messaging uses `whatsapp_business_messaging`; WABA management and subscription use `whatsapp_business_management`. |
| Messages | https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-phone-number/message-api | Send and mark read with `POST /{PHONE_NUMBER_ID}/messages`. |
| Text/media | https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/send-messages, https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/text-messages, https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/image-messages, and https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/document-messages | Centralize payloads using the documented `messaging_product`, `to`, `type`, and type-specific object structure. |
| Interactive messages | https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/interactive-reply-buttons-messages and https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/interactive-list-messages | Buttons use reply buttons, with at most three; lists use sections and rows. |
| Templates | https://developers.facebook.com/documentation/business-messaging/whatsapp/templates/overview | Templates must be approved and are the message type intended for outside the customer-service window. |
| Mark read | https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/mark-message-as-read | Use `status=read` and the received webhook `message_id`; a read failure must not stop business processing. |
| Webhook verification | https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint and https://developers.facebook.com/docs/graph-api/webhooks/getting-started | GET compares `hub.verify_token` and returns the exact challenge. POST verifies `X-Hub-Signature-256` as HMAC-SHA256 over the raw body using the App Secret. |
| Webhook events | https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/reference/messages and https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/reference/messages/status | `value.messages` are customer messages; `value.statuses` are outgoing delivery events such as sent, delivered, read, and failed. |
| WABA subscription | https://www.postman.com/meta/whatsapp-business-platform/collection/13382743-84d01ff8-4253-4720-b454-af661f36acc2 | The explicit management edge is `POST /{WABA_ID}/subscribed_apps`; this project exposes a helper but never runs it automatically. |
| Error handling | https://developers.facebook.com/documentation/business-messaging/whatsapp/support/error-codes and https://developers.facebook.com/docs/graph-api/guides/error-handling | Log HTTP status, `error.code`, `error.type`, `error.message`, and `fbtrace_id`; never log tokens or secrets. |
| Official Postman workspace | https://www.postman.com/meta/whatsapp-business-platform/ | Use Meta's Cloud API collection for request shape checks and manual setup operations. |
| Official WhatsApp GitHub organization | https://github.com/WhatsApp | No repository in the organization superseded the current Cloud API documentation for this integration. |

## Credential separation

`WHATSAPP_API_TOKEN`, `WEBHOOK_VERIFY_TOKEN`, and `WHATSAPP_APP_SECRET` are independent values. The first authorizes Graph API calls, the second completes GET webhook verification, and the third authenticates POST webhook bodies.

## Version compatibility note

The general Graph API documentation identifies `v26.0` as current on the research date, while some WhatsApp pages and Postman examples expose older versioned examples. This application therefore makes `v26.0` explicit and configurable rather than embedding a legacy fallback. Confirm the selected version in Meta's dashboard/API reference when promoting a deployment. `python -m app.cli preflight` exercises the endpoints with the configured version.

## Outbound template messaging sources

Added with the outbound feature. All paths are under `https://developers.facebook.com/documentation/business-messaging/whatsapp/`, except where a full URL is given. Meta changes pricing, API-version and BSUID pages often, so re-check them before a large send. Not fully verified: the exact HTTP status of each throttle error, the exact shape of any "cold" restriction beyond the opt-in policy (Meta enforces it through policy, quality rating and per-user limits, not a technical block on a first message), and current per-country rates (the rate card did not render as text).

| Area | Source (path) | Decision |
| --- | --- | --- |
| Templates are required outside the window | `templates/overview`, `messages/send-messages#customer-service-windows` | Business-initiated messages are always approved templates. Free-form text is used only for replies. |
| Opt-in | `getting-opt-in`, `about-the-platform#user-opt-in` | No template is sent without stored consent evidence for the template's category. The CSV importer rejects rows without evidence. |
| Template creation, categories and limits | `templates/overview` | `POST /{WABA_ID}/message_templates`. v1 supports marketing and utility with a body, a text or image header, and quick-reply or URL buttons. 100 creations per hour, 250 templates unverified and 6,000 verified. Names are lowercase letters, digits and underscores. Example values are required. |
| Template review and status webhooks | `webhooks/reference/message_template_status_update`, `webhooks/reference/message_template_quality_update` | Status and quality are stored from webhooks and from sync. Paused, disabled and rejected templates alert the operator and block sends. |
| Template pacing | `templates/template-pacing` | `held_for_quality_assessment` is stored as a message status. Error 132015 stops use of the template. |
| Resumable Upload for media headers | `https://developers.facebook.com/docs/graph-api/guides/upload` | Image headers use an upload session on the app ID and a returned handle in `example.header_handle`. |
| Messaging limit | `messaging-limits` | Daily unique recipients come from `whatsapp_business_manager_messaging_limit` on the phone number, with a safety margin and a 250 fallback. The deprecated `messaging_limit_tier` is not used. |
| Throughput and pair rate limit | `throughput`, `about-the-platform#pair-rate-limits` | 80 messages per second by default and one message per 6 seconds to the same user. The worker stays far below the first and enforces the second. Backoff is `4^X` seconds with jitter. |
| API call rate limits | `about-the-platform#rate-limits` | Management calls (templates, subscriptions, phone numbers) are limited per hour, so template sync runs on demand. |
| Per-user marketing limit | `templates/marketing-templates/per-user-limits` | Error 131049 defers the recipient at least 24 hours. Marketing to `+1` numbers is blocked by default. |
| Marketing opt-out and `user_preferences` | `templates/marketing-templates` | Error 131050 suppresses the contact permanently. The `user_preferences` webhook applies stop and resume. |
| Quality | `messages/send-messages#message-quality` | Quality and tier changes arrive by webhook and can open the circuit breaker. |
| Status webhook | `webhooks/reference/messages/status` | `read` may arrive without `delivered`, events can be out of order, `biz_opaque_callback_data` is echoed and `pricing` carries the billing category. |
| Quick-reply button replies | `webhooks/reference/messages/button` | Inbound `button` messages carry `button.payload` and `context.id` (the wamid of the template message), which gives campaign attribution. |
| Business-scoped user IDs | `business-scoped-user-ids` | Contacts are matched by phone and/or BSUID. The page is marked subject to change. |
| Error codes | `support/error-codes` | `app/services/meta_errors.py` maps 130429, 80007, 131056, 131047, 131049, 131050, 131048, 131026, 131042, 132000, 132001, 132007, 132012, 132015, 132016, 190 and 368 to retry, defer, suppress or pause behavior. |
| Token inspection | `https://developers.facebook.com/docs/graph-api/reference/debug_token/` | Preflight calls `GET /debug_token` to check validity, expiry and scopes. |
| Pricing | `pricing` | Per-message pricing by category and market. The report counts billable messages by category and model. Cost is left to the live rate card. |