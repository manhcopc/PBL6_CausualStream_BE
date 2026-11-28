import os

# Unit tests use isolated database sessions and explicit identity overrides below.
os.environ["AUTH_MODE"] = "disabled"
