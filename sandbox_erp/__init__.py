"""Sandbox ERP (RC1-748, ADR 0005, ADR 0012): the destination the order desk submits to.

A separate service with its own database. It reads the same versioned reference data as the application
(reference/v1) but shares no application code: its arithmetic and checks are independent, so a bug in the
application's pricing cannot also hide in the destination's acceptance check.
"""
