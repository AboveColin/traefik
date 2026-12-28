"""The version stands in two places, and both must say the same."""

from importlib.metadata import version

import traefik


def test_the_package_knows_its_own_version() -> None:
    assert traefik.__version__ == version("traefik")
