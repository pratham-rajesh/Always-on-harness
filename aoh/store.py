"""SQLite connection, schema and migrations: the bus every other piece talks through.
Opens WAL-mode connections, defines every table (inbox, outbox, timers, approvals, transcript,
ledger, audit) and exposes tiny helpers: now() for UTC timestamps and tx() for transactions.
"""
