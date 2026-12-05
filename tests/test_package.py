from importlib.metadata import version

import ikvot


def test_version_matches_the_installed_metadata():
    assert ikvot.__version__ == version("ikvot")
