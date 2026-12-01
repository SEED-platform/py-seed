from unittest import mock

import pytest

from tests.mocks import MockedSeedClient


@pytest.fixture
def seed_client() -> MockedSeedClient:
    """SeedClient with a mocked API client; skips __init__, which needs a live SEED connection config."""
    client = MockedSeedClient.__new__(MockedSeedClient)
    client.client = mock.MagicMock()
    return client
