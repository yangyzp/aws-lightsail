import pytest

from app.routers import ec2 as ec2_router
from app.services import instance_cache
from app.services import traffic as traffic_service


@pytest.fixture(autouse=True)
def _clear_service_caches():
    """每个测试用例之间清空进程内缓存，避免用例互相污染。"""
    instance_cache.clear()
    with traffic_service._free_cache_lock:
        traffic_service._free_cache.clear()
    ec2_router._region_cache.clear()
    yield
    instance_cache.clear()
