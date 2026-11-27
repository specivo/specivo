"""Live updates: the server side of the WebSocket layer.

Modules:

* :mod:`~specivo.realtime.envelope`: the versioned message envelope and the message types.
* :mod:`~specivo.realtime.events`: :class:`LiveEvent` and :class:`Audience`, what a publisher hands over.
* :mod:`~specivo.realtime.publisher`: ``publish`` (queued on the session, sent after commit) and
  ``publish_now`` (sent at once). The only entry points for code outside this package.
* :mod:`~specivo.realtime.broker`: the Redis pub/sub subscriber of one process.
* :mod:`~specivo.realtime.hub`: connections, subscriptions, grants, routing and back-pressure.
* :mod:`~specivo.realtime.topics`: topic parsing and the authorisers that turn a topic into a grant.

This file imports nothing on purpose: importing the publisher must not pull in the hub.
"""
