"""The worker: claims inbox rows and runs one engine turn per batch.
Two lanes (chat: one turn at a time; background: a few in parallel), a ledger row per turn,
timeouts, the daily cap, and the policy gate handed to every engine.
"""
