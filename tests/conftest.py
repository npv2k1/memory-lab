import pytest

from memory_lab.providers import swift_ml


@pytest.fixture(autouse=True)
def _fresh_swift_ml_state():
    """What a process remembers about swift-ml servers must not pass from one test to another."""
    swift_ml._down_until.clear()
    swift_ml.longest_media_timeout = 0.0
    yield
    swift_ml._down_until.clear()
    swift_ml.longest_media_timeout = 0.0
