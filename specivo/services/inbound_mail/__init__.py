"""Inbound mail core: gets mail into Specivo safely and offers it to handlers.

The core is generic. It knows nothing about reply tokens, users or comments;
those are a handler's business (reply-by-email is the first one).

- :mod:`.intake`: ``accept()``, the one entry point every source calls (size
  cap, raw storage, dedupe, hand-off to the worker after commit).
- :mod:`.pipeline`: ``process()``, which classifies a stored message, asks the
  handlers and records the outcome, with claiming and retries.
- :mod:`.registry`: the :class:`~.registry.InboundHandler` protocol, its
  ``Claim`` / ``Outcome`` / ``Notice`` values and the handler registry (core
  handlers and the plugin hook ``get_inbound_mail_handlers()``).
- :mod:`.parsing`, :mod:`.classify`: reading and classifying a message.
- :mod:`.storage`: the raw files; :mod:`.retention`: the daily purge.
- :mod:`.settings`: the typed accessor for the ``mail_in.*`` instance settings.
- :mod:`.hand_off`: queueing ``process_inbound_message`` after commit.

The Celery tasks are in :mod:`specivo.tasks.inbound_mail`.
"""
