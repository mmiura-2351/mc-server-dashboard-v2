"""Storage context: the authoritative API-side store for world data, JARs, backups.

The domain owns the :class:`~.domain.port.Storage` Port (docs/app/STORAGE.md
Section 3) and its value objects/errors; the adapters implement it over a local
filesystem and over an S3-compatible object store, each with the Section 4
atomic-publish mechanics.
"""
