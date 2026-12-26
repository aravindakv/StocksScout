import os

# Services read their settings on import, so the values must exist before any test module loads.
os.environ.setdefault("INTERNAL_TOKEN", "test-internal-token-0123456789")
os.environ.setdefault("LLM_PROVIDER", "stub")
