"""Pure domain core for the ``community`` context.

Entities, value objects, domain errors, and Port interfaces. No framework, no
I/O, no external library: only the standard library and the shared helper
``name_characters`` (ARCHITECTURE.md Section 2.1). The ``user`` it references is
held by id value only -- no import of the identity domain (DEVELOPMENT.md
Section 5); the FK lives at the persistence layer.
"""
