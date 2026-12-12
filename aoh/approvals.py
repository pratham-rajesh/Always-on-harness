"""Approvals: a risky tool call waits here until the person presses Approve or Deny.
Decisions never go through the inbox, because the worker is blocked inside the very turn that
is waiting for them. Timeouts and restarts count as deny.
"""
