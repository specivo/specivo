# Speech service connection

Specivo can be connected to a [Specivo Speech](https://github.com/specivo/specivo-speech)
service, which converts meeting recordings and turns them into transcripts. Specivo itself does
no media processing: the service does, on your own hardware or with the remote vendors its
operator allows. This page covers the connection. Recordings are sent only for projects that opt
in, see [Transcribe or convert with the speech service](../projects/meetings.md#transcribe-or-convert-with-the-speech-service).

Without a connection Specivo works as before: you upload text transcripts and keep the original
recording.

Global administrators set the connection on the page **Administration → Speech service**
(`/admin/integrations/speech/`), or through the admin REST API (below). Nobody else can read or
change it. Through the API, a project-limited key is refused, and so is an administrator agent
working for a person who is not an administrator.

## What you need

- The service's base URL, for example `https://speech.example.com`. Use `https`. Plain `http`
  is accepted only for a host on your own network (every address it resolves to is private), for
  example `http://10.0.0.5:8100`. Leave out `/v1`; Specivo adds it. The URL holds no user name,
  query or fragment (not even an empty `?` or `#`).
- Specivo never connects to link-local or cloud metadata addresses (`169.254.0.0/16`,
  `fd00:ec2::254` and the like), to `0.0.0.0` or to multicast. It connects to loopback
  (`127.0.0.1`, `::1`) only with `SPEECH_ALLOW_LOOPBACK=true`, for an instance run outside the
  containers during development; inside a container loopback is Specivo itself.
- An API key for the service (`ssk_...`), made by its operator. Ask for the scopes `batch` and
  `read`, plus `webhooks` if you use webhook mode (below).
- For webhook mode: `APP_URL` set to the public address of Specivo (see
  [Configuration](../install/configuration.md#public-address-app_url)), reachable from the
  service.

## The administration page

**Administration → Speech service** has four parts:

- **Connection**: the base URL, the API key, how results come back (webhook or polling) and
  **Connection on**. **Save** checks the connection with the service first, as the API does
  (below). A problem shows next to its field (a URL Specivo does not connect to, a key it
  needs again) or at the top of the page with the service's own error (for example
  `unauthorized` for a wrong key).
  The key field is always empty: the stored key is never shown, not even to administrators. Its
  placeholder says whether one is stored. Leave it empty to keep the stored key, type a new one
  to replace it, or tick **Remove the stored key** (only while the connection is off).
- **Last check**: whether the last check passed, and when; **Test connection** checks again now.
  Below it, what the service reported it can do: its processing policy (on its own hardware
  only, or remote vendors allowed), its models and where they run, its languages, whether it can
  tell speakers apart, and the largest recording it takes.
- **Webhook**: the receiver's address, whether it is registered at the service, when it last
  received an event and when it last refused one (with a link to the audit log).
  **Register again** (webhook mode only) rotates the signing secret, see below.
- **Jobs**: every job of the instance, newest first, filtered by status and project: when it was
  sent, the project and meeting, the kind, the status and what came back, the size and length
  of the recording, the service's error code and who asked. It never shows transcript text or
  warnings. A restricted meeting shows its reference and status only; its title is shown only
  to an administrator who takes part in it.

## Save the connection through the API

```sh
printf 'Authorization: Bearer %s\n' "$SPECIVO_ADMIN_KEY" | curl -s -H @- \
  -X PATCH -H "Content-Type: application/json" \
  -d '{"base_url": "https://speech.example.com", "api_key": "ssk_...", "enabled": true}' \
  "$SPECIVO_URL/api/v1/admin/speech/connection/"
```

Specivo checks the connection before it saves it: it asks the service for its capabilities
(`GET /v1/capabilities`) with the key.

- If the check succeeds, the connection is saved and the answer shows the capabilities:
  models, languages, features and limits. Specivo keeps only the fields it knows, each of a
  bounded size; an answer outside the service's contract fails the check (`bad_response`).
- If it fails while you switch the connection on (`"enabled": true`), nothing is saved. The
  answer is `422` with the code `speech_check_failed` and the service's own error in
  `details.service` (for example `unauthorized` for a wrong key, `insufficient_scope` for a key
  without the needed scopes, `unreachable`, or `blocked_address` for an address Specivo does not
  connect to).
- In webhook mode a save that switches the connection on also registers the receiver. A key
  without the `webhooks` scope is saved with the receiver unregistered (`"registered": false`);
  meeting jobs then poll, and their status says so (`webhook_unavailable`). If the service refuses
  the registration otherwise, the answer is `422` with the code `speech_webhook_registration_failed`,
  and nothing is saved.
- If it fails while the connection stays off, the settings are saved, off, and the error is
  shown as the last check.

If another save changes the URL or the key while Specivo is checking, the answer is `409`
`speech_connection_changed`: read the connection and send the change again.

Fields you leave out keep their value. `"api_key": ""` removes the key, which you can only do
while the connection is off.

The key is write-only. No answer, page or log shows it; the answers say only `has_api_key`.
Specivo stores it encrypted with a key derived from `SECRET_KEY`. If you change `SECRET_KEY`,
enter the key again (and register the webhook again).

A key is never sent to another server than the one it was entered for. When you change the
URL's scheme, host or port, send the key again in the same request.

Each request to the service resolves its host again and checks every address with the rules
above, then connects to the checked address, so a name that later points somewhere else (DNS
rebinding) is refused with `blocked_address` instead of being contacted.

## How results come back

`receiver_mode` decides how Specivo learns that a job has ended:

| Mode | How it works | When to use it |
|---|---|---|
| `webhook` | Specivo registers its receiver at the service (`{APP_URL}/api/v1/integrations/speech/webhook/`, events `job.succeeded`, `job.failed`, `job.cancelled`) when the connection is switched on. The service posts a signed event when a job ends. | The default when `APP_URL` is set to an address others can reach (not `localhost`, not a private IP). |
| `poll` | Nothing is registered. Specivo reads the jobs it still considers open. | The service cannot reach Specivo (a firewall, no public address). The default otherwise. |

Polling also runs in webhook mode, as a fallback for an event that never came: every two minutes
for a new job, slowing down to every 30 minutes for a job open for two hours or longer. A job with
no result after 24 hours is read once more and, if it has still not ended, given up as failed
(`timed_out`). A run stops early when the service is unreachable, busy, or refuses the key.

The receiver accepts an event only with a valid signature (Standard Webhooks, the secret the
service gave when Specivo registered it), a timestamp within five minutes of the server clock,
and an id it has not handled in the last 24 hours. Anything else is refused and recorded in the
[audit log](../install/audit-log.md) as `speech_webhook_rejected`. The end of a job is handed on
once, whether it came by webhook or by polling; a redelivery the service's operator asks for
keeps its id and is dropped if Specivo already has that job's result.

Switching to `poll` deletes the endpoint at the service. Registering the webhook again makes a
new endpoint with a new signing secret and deletes the old one, which is how you rotate the
secret:

```sh
printf 'Authorization: Bearer %s\n' "$SPECIVO_ADMIN_KEY" | curl -s -H @- -X POST \
  "$SPECIVO_URL/api/v1/admin/speech/connection/webhook/"
```

A new key deletes the endpoint registered with the old key (with the old key) and registers a
new one with the new key, so a key of another tenant of the same service works at once.
Removing the key deletes the endpoint too.

## Read and check the connection

| Request | What it does |
|---|---|
| `GET /api/v1/admin/speech/connection/` | The connection: URL, mode, whether it is on, whether a key and a webhook secret are stored, the receiver's URL, when it last received and refused an event, the last capabilities and the last check |
| `PATCH /api/v1/admin/speech/connection/` | Save it (above) |
| `POST /api/v1/admin/speech/connection/check/` | Check it again now; the result is in `last_check`, and a good check replaces the capabilities |
| `POST /api/v1/admin/speech/connection/webhook/` | Register the webhook again (webhook mode only) |

`enabled` is the master switch. Turned off, no new jobs start; jobs already sent still finish
or time out, and their results are still received (by webhook or polling). To stop taking
events at all, switch to `poll` or remove the key: both delete the endpoint at the service.

Each save and each registration is recorded in the audit log as `speech_connection_changed`, with
what changed but never the key or the secret.

## Settings

| Variable | Purpose / default |
|---|---|
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | Largest event body the receiver accepts; larger ones are answered 413. Default `262144` (256 KB). |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | Events per minute one client address may send before Specivo answers 429. Default `600`. |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | How long Specivo waits for an answer of the service. Default `30`. |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | How long an upload or a download to or from the service may wait for data. Default `600`. |
| `SPEECH_ALLOW_LOOPBACK` | Allow a service on a loopback address (`127.0.0.1`, `::1`). Default `false`; only for an instance run outside the containers. |

The polling fallback runs in `celery-worker`, started by `celery-beat` (task `poll-speech-jobs`).
