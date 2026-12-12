"""The permission policy: every tool call is evaluated here, whatever the engine.
Hard invariants in code come first (nothing is written outside workspace/), then deny rules,
then allow/ask rules from config/policy.yaml in file order, then the default (ask).
"""
