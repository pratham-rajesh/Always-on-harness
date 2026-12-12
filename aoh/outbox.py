"""The outbox: everything the agent wants to say becomes a row here.
post() queues a message (holding non-urgent background ones during quiet hours) and
dispatch_loop() delivers rows through channel adapters with retries and backoff.
"""
