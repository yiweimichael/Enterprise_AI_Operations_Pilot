import os

import pytest

from config import Settings, get_settings

# The server refuses to start without this; any value will do for tests that do not
# set their own. Real environment values and .env still take precedence.
os.environ.setdefault("MCP_AUTH_TOKEN", "test-only-token-" + "x" * 32)


@pytest.fixture(scope="session")
def settings() -> Settings:
    """The configured settings, for tests that use the database as the server's roles.

    They need a migrated database with the analytics dataset loaded and the roles
    able to sign in, which `python -m scripts.seed` (from backend/) sets up.
    """
    configured = get_settings()
    if configured.analytics_reader_url is None or configured.analytics_account_reader_url is None:
        pytest.fail(
            "Set ANALYTICS_READER_URL and ANALYTICS_ACCOUNT_READER_URL (see .env.example), "
            "then run `python -m scripts.seed` from backend/."
        )
    if configured.crm_writer_url is None:
        pytest.fail(
            "Set CRM_WRITER_URL (see .env.example), then run `python -m scripts.seed` "
            "from backend/."
        )
    return configured
