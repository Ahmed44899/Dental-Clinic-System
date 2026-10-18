import pytest
from django.core.cache import caches


@pytest.fixture(autouse=True)
def isolate_test_cache():
    """Keep cached login limits and other state from leaking between tests."""
    for cache in caches.all():
        cache.clear()
    yield
    for cache in caches.all():
        cache.clear()


@pytest.fixture(autouse=True)
def isolate_test_media(settings, tmp_path):
    """Give every test its own writable, automatically cleaned media folder."""
    settings.MEDIA_ROOT = tmp_path / "media"
