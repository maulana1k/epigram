# Makes the epigram test fixtures (epigram_app, client, mock_model) available to plain `pytest` as well as `epigram test`.
import base64
import os

# Tenant keys need a master key at startup; tests get a fresh random one (never a real key).
os.environ.setdefault("EPIGRAM_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())

pytest_plugins = ["epigram.testing"]
