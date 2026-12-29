"""Structural integrity checks for stored world data.

Structurally validates Minecraft ``.mca`` region containers and walks a working
set to aggregate the result (:mod:`.region`), and probes a backup archive's
readability (:mod:`.archive`). It performs no DB access and no policy; it only
reads what it is handed.
"""
