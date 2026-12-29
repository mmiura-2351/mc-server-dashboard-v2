"""Adapters for the ``core`` context.

Concrete implementations of ``domain`` Ports, the async-SQLAlchemy database
plumbing, the advisory locks and the metrics. Never imported by ``domain`` or
``application`` (ARCHITECTURE.md Section 2.1).
"""
