import pytest
import requests


def test_no_test_reaches_the_network():
    with pytest.raises(AssertionError, match="real connection to soundcloud.example"):
        requests.get("https://soundcloud.example/", timeout=5)
