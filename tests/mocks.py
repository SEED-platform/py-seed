from unittest import mock

from pyseed.seed_client import SeedClient


class MockedSeedClient(SeedClient):
    """SeedClient whose API client is a MagicMock.

    The narrower ``client`` annotation lets type checkers accept mock
    configuration and assertions such as ``client.get.return_value``.
    """

    client: mock.MagicMock
