"""The inbox: everything that can wake the agent becomes a row here.
Channels, webhooks and the scheduler call submit(); the worker claims rows atomically (chat rows
in batches), and recover() re-queues rows left mid-flight by a crash.
"""
