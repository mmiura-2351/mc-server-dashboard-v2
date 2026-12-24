"""Versions context: the global version catalog and JAR provisioning (FR-VER-1/2/3).

Holds the versions bounded context's quadrants (domain / application / adapters / api).
The catalog lists the versions each server type offers, and the ensure-on-start use case
downloads, verifies, and pools the resolved server JAR.

The catalogued sources serve Java-edition server JARs only, so server create accepts
only ``mc_edition == 'java'`` and rejects other editions before staging the row.
"""
