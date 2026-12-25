"""Mail sources: the ways mail reaches :func:`~specivo.services.inbound_mail.intake.accept`.

- :mod:`.delivery`: :func:`~.delivery.deliver`, the checks every source runs
  before ``accept()`` (incoming mail on, the source still active, its hourly
  budget, the storage quota).
- :mod:`.http`: the HTTP source an MTA posts raw messages to.
- :mod:`.admin`: creating, changing and deleting sources (administrators).
"""
