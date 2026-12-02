import os

import pytest

# Password hashing is deliberately slow (600,000 rounds); the tests use a fast setting.
os.environ.setdefault("EB_PBKDF2_ITERATIONS", "1000")


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """The test client calls the application as "testserver"; real requests must use this computer's name."""
    monkeypatch.setenv("EB_ALLOWED_HOSTS", "testserver")
