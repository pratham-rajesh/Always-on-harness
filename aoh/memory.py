"""Memory: markdown files the agent edits, plus a searchable transcript (SQLite FTS5).
Also builds the per-turn prompt (clock, core.md, index.md, unseen notices) and runs the
nightly reflect consolidation. Connected to the worker and the remember/recall tools.
"""
