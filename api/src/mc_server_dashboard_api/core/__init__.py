"""Core context: process-level health and infrastructure concerns.

Holds the health, readiness and metrics endpoints and the infrastructure the other
contexts' adapters share (the database plumbing, the advisory locks, the periodic
runner).
"""
