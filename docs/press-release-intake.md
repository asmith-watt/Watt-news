# Press release intake by email

Editors forward a press release to the intake address; WATT drafts the usual
rewrite for their publication and emails them a link.

## How it works

1. A Mailgun inbound route **stores** the email and POSTs a notification to
   `POST /inbound/mailgun` (signed with the webhook signing key).
2. The webhook records a `PressReleaseSubmission` (deduplicated by Message-Id)
   and queues `process_press_release`.
3. The worker fetches the raw email from Mailgun storage and:
   - matches the `From` address to an active WATT user, and (by default)
     requires Mailgun's DKIM check to have passed; unknown or unverified
     senders are dropped without a reply;
   - picks the user's publication: their only one, or the one named in
     brackets in the subject (`[Feed & Grain]`). Otherwise the release is read
     and parked as `awaiting_publication`, and the editor gets a "which
     publication?" email linking to `/press-releases/<id>`;
   - reads the body and attachments: PDF, DOCX, text/HTML, and attached emails
     (Outlook "forward as attachment"). `.doc` and `.msg` are not read yet;
   - asks Claude (`PRESS_RELEASE_MODEL`) which part is the release, plus the
     headline, issuer, embargo, and any notes the editor wrote above the forward.
     It also says what to write (`entry_type`): a **news** story, a **product**
     listing (directory entry) or an **event** listing (calendar entry), and
     pulls out the listing details (product name, company, model number,
     website; event name, dates, location, organizer, website). A `[Product]`,
     `[Event]` or `[News]` tag in the subject overrides the guess.
4. The release is saved as a `StaticSource` and handed to the **native writer**
   (`write_article_job`) with the publication's default author profile and the
   editor's notes as instructions. It goes through the usual steps (outline,
   draft, copy check, first fact-check and fix; the format is picked
   automatically) and shows in the candidates page's Writing now tray. The
   `WorkflowRun` has `workflow_type='press_release'`. With `WRITER_ENGINE=n8n`
   it goes to the n8n recipe workflow (`N8N_RECIPE_WORKFLOW_URL`) instead.
   Product and event listings use built-in short formats
   (`app/writing/listings.py`) instead of the publication's article templates:
   a product is a name, a one-line tagline and a few bullets; an event is one
   to three sentences. No site topics are suggested for them.
5. When the job ends (or n8n calls `/api/workflow/<id>/complete`),
   `finish_submission()` marks the submission drafted or failed and emails the
   editor a link to the article (or the dashboard). For listings it puts the
   details on the article (`extra_data['listing']`), shown on the article page
   as "Product/Event details for the CMS".
6. The Drafting email and the article page link to `/press-releases/<id>`,
   where the editor can write the release again as another type. The first
   version stays; both share the release's photos (`extra_data['press_release_id']`).

Phase 2 (not built yet): push listings to Mindful as unpublished PRODUCT /
EVENT posts. Phase 3: upload the photos to Mindful, once Parameter1 says how.

## Setup

1. **DNS:** add Mailgun's MX records for a receiving domain, e.g. `in.example.com`.
2. **Mailgun route** (Receiving > Routes):
   - Expression: `match_recipient("press@in.example.com")`
   - Action: `store(notify="https://<app host>/inbound/mailgun")`, then `stop()`
3. **Heroku config:**
   - `MAILGUN_WEBHOOK_SIGNING_KEY`: the HTTP webhook signing key of the Mailgun
     account that owns the inbound route (the client's account)
   - `MAILGUN_INBOUND_API_KEY`: an API key for that account, used to fetch stored
     messages. Leave unset if the route is in our account (falls back to `MAILGUN_API_KEY`).
     Our own `MAILGUN_API_KEY` / `MAILGUN_DOMAIN` still send the reply emails.
   - `N8N_RECIPE_WORKFLOW_URL` (already set)
   - optional: `PRESS_RELEASE_MODEL` (default `claude-opus-5-5`),
     `PRESS_RELEASE_REQUIRE_DKIM` (default `true`),
     `PRESS_RELEASE_MAX_PER_HOUR` (per user, default 20)
4. **Friendly address (optional):** in O365, create a mail contact or
   distribution group (e.g. `press@<their domain>`) whose member is the Mailgun
   address. O365 blocks mailbox forwarding rules to external addresses by
   default, but contacts and groups work.
5. `flask db upgrade`

Mailgun keeps stored messages for about 3 days, so a failed submission can be
retried within that window.
