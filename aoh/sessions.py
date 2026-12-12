"""Session policy: resume the engine session when the last chat turn was recent, else start fresh.
Also supplies the recent exchanges injected into a fresh session and the unseen-notice list
(background messages the chat conversation has not been told about yet).
"""
