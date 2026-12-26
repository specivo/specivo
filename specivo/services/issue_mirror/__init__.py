"""Mirror issues opened on a connected forge repository into the project (GitHub, webhook, 0.22.0).

- :mod:`.intake`: which ``issues`` deliveries the hook endpoint stores;
- :mod:`.processing`: the worker side, one Specivo issue per forge issue;
- :mod:`.text`: what of the outsider's text is kept, and how;
- :mod:`.settings`: the settings block and its checks on save;
- :mod:`.links`: the mirror link of an issue, for the issue page, REST and MCP;
- :mod:`.status`: the status line of each repository on the Repositories tab;
- :mod:`.page_data`: the rest of that tab's data;
- :mod:`.interim`: the choices made while owner questions are open.

Design: the SPECIVO wiki pages "GitHub Issue Mirror Design" (delivery and
processing, security and notifications, mapping and updates).
"""
