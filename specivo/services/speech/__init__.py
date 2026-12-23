"""The optional integration with a Specivo Speech service (wiki ``speech-service-integration-design``).

- :mod:`.client`: the HTTP client of the service's ``/v1`` API (timeouts,
  idempotency keys, retries, typed errors).
- :mod:`.connection`: the instance's connection row: save, check, webhook
  registration, read for the admin API.
- :mod:`.webhook`: the receiver's checks (signature, time window, repeats).
- :mod:`.handoff`: where a verified event or a polled final job goes next (a
  registry of event type to Celery task that later features fill in).
- :mod:`.polling`: the fallback that polls open jobs when no event came.

Specivo does no media processing here: nothing in this package reads audio.
"""
