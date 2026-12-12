"""Engine-neutral harness tools: send_message, set_timer, schedule, list_timers, cancel_timer, remember, recall.
Each ToolSpec carries a name, description, JSON schema and async handler; engine adapters
expose them in whatever shape their SDK wants.
"""
