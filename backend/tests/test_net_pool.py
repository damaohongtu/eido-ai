"""每用户网络子网池：解析、分配与配置校验。"""

import threading
from ipaddress import ip_network
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import app.gateway.sandbox_manager as sandbox_manager_module
from app.core.config import Settings, parse_user_net_subnet_pools
from app.gateway.net_pool import SubnetPoolExhausted, allocate_user_subnet
from app.gateway.sandbox_manager import SandboxManager


# ------------------------- 配置解析 ------------------------- #


def test_parse_single_pool() -> None:
    assert parse_user_net_subnet_pools("10.212.0.0/16") == (ip_network("10.212.0.0/16"),)


def test_parse_multiple_pools_and_whitespace() -> None:
    assert parse_user_net_subnet_pools(" 10.212.0.0/16 , 10.213.0.0/24 ") == (
        ip_network("10.212.0.0/16"),
        ip_network("10.213.0.0/24"),
    )


def test_parse_empty() -> None:
    assert parse_user_net_subnet_pools("") == ()
    assert parse_user_net_subnet_pools("  , ") == ()


def test_parse_rejects_invalid_cidr() -> None:
    with pytest.raises(ValueError, match="缺少前缀"):
        parse_user_net_subnet_pools("10.212.0.0")
    with pytest.raises(ValueError, match="非法"):
        parse_user_net_subnet_pools("10.212.0.0/33")


def test_parse_rejects_host_bits() -> None:
    with pytest.raises(ValueError, match="非法"):
        parse_user_net_subnet_pools("10.212.0.1/16")


def test_parse_rejects_ipv6() -> None:
    with pytest.raises(ValueError, match="IPv4"):
        parse_user_net_subnet_pools("fd00::/64")


# ------------------------- 子网分配 ------------------------- #


def test_allocate_first_free() -> None:
    subnet = allocate_user_subnet((ip_network("10.212.0.0/16"),), 24, [])
    assert subnet == ip_network("10.212.0.0/24")


def test_allocate_skips_used() -> None:
    used = [ip_network("10.212.0.0/24"), ip_network("10.212.1.0/24")]
    subnet = allocate_user_subnet((ip_network("10.212.0.0/16"),), 24, used)
    assert subnet == ip_network("10.212.2.0/24")


def test_allocate_skips_overlapping_used() -> None:
    used = [ip_network("10.212.0.0/23")]
    subnet = allocate_user_subnet((ip_network("10.212.0.0/16"),), 24, used)
    assert subnet == ip_network("10.212.2.0/24")


def test_allocate_falls_through_to_next_pool() -> None:
    pools = (ip_network("10.212.0.0/24"), ip_network("10.213.0.0/24"))
    used = [ip_network("10.212.0.0/24")]
    subnet = allocate_user_subnet(pools, 24, used)
    assert subnet == ip_network("10.213.0.0/24")


def test_allocate_exhausted() -> None:
    pools = (ip_network("10.212.0.0/30"),)
    used = [ip_network("10.212.0.0/30")]
    with pytest.raises(SubnetPoolExhausted, match="耗尽"):
        allocate_user_subnet(pools, 30, used)


def test_allocate_rejects_size_smaller_than_pool() -> None:
    with pytest.raises(ValueError, match="必须不小于"):
        allocate_user_subnet((ip_network("10.212.0.0/16"),), 8, [])


def test_allocate_ignores_used_outside_pool() -> None:
    used = [ip_network("192.168.0.0/16")]
    subnet = allocate_user_subnet((ip_network("10.212.0.0/16"),), 24, used)
    assert subnet == ip_network("10.212.0.0/24")


# ------------------------- Settings 校验 ------------------------- #


def test_settings_accepts_pool() -> None:
    settings = Settings(
        EIDO_USER_NET_SUBNET_POOL="10.212.0.0/16",
        EIDO_USER_NET_SUBNET_SIZE=24,
    )
    assert settings.user_net_subnet_pools == (ip_network("10.212.0.0/16"),)


def test_settings_allows_empty_pool() -> None:
    settings = Settings(EIDO_USER_NET_SUBNET_POOL="")
    assert settings.user_net_subnet_pools == ()


def test_settings_rejects_host_bits() -> None:
    with pytest.raises(ValidationError):
        Settings(EIDO_USER_NET_SUBNET_POOL="10.212.0.1/16")


def test_settings_rejects_size_smaller_than_pool() -> None:
    with pytest.raises(ValidationError):
        Settings(EIDO_USER_NET_SUBNET_POOL="10.212.0.0/16", EIDO_USER_NET_SUBNET_SIZE=8)


# ------------------------- 网络创建路径 ------------------------- #


class _FakeNetwork:
    def __init__(self, name: str, subnet: str | None = None) -> None:
        self.name = name
        self.id = name
        self.attrs = {
            "IPAM": {"Config": [{"Subnet": subnet}] if subnet else []},
            "Labels": {},
            "Containers": {},
        }


class _FakeNetworks:
    def __init__(self, existing: list[_FakeNetwork] | None = None) -> None:
        self._existing = list(existing or [])
        self.created: list[tuple[str, dict]] = []

    def list(self) -> list[_FakeNetwork]:
        return list(self._existing)

    def create(self, name: str, **kwargs):
        self.created.append((name, kwargs))
        subnet = None
        if kwargs.get("ipam"):
            subnet = kwargs["ipam"]["Config"][0]["Subnet"]
        network = _FakeNetwork(name, subnet=subnet)
        self._existing.append(network)
        return network


class _StubSettings:
    def __init__(self, pools=(), size: int = 24, egress: bool = True) -> None:
        self.user_net_subnet_pools = pools
        self.EIDO_USER_NET_SUBNET_SIZE = size
        self.egress_enabled = egress


def _manager(networks: _FakeNetworks) -> SandboxManager:
    manager = object.__new__(SandboxManager)
    manager._lock = threading.RLock()
    manager._docker = SimpleNamespace(networks=networks)
    return manager


def _patch_settings(monkeypatch: pytest.MonkeyPatch, stub: _StubSettings) -> None:
    monkeypatch.setattr(sandbox_manager_module, "settings", stub)


def test_create_user_network_without_pool_keeps_docker_default(monkeypatch) -> None:
    networks = _FakeNetworks()
    _patch_settings(monkeypatch, _StubSettings(pools=()))

    _manager(networks)._create_user_network("eido-net-user-u1", "u1")

    assert len(networks.created) == 1
    _name, kwargs = networks.created[0]
    assert "ipam" not in kwargs
    assert kwargs["internal"] is True


def test_create_user_network_allocates_from_pool(monkeypatch) -> None:
    networks = _FakeNetworks([_FakeNetwork("eido-net", subnet="10.212.0.0/24")])
    _patch_settings(
        monkeypatch,
        _StubSettings(pools=(ip_network("10.212.0.0/16"),), size=24),
    )

    _manager(networks)._create_user_network("eido-net-user-u1", "u1")

    _name, kwargs = networks.created[0]
    assert kwargs["ipam"]["Config"][0]["Subnet"] == "10.212.1.0/24"
    assert kwargs["labels"]["io.eido.subnet"] == "10.212.1.0/24"
    assert kwargs["internal"] is True


def test_create_user_network_pool_exhausted(monkeypatch) -> None:
    networks = _FakeNetworks([_FakeNetwork("eido-net", subnet="10.212.0.0/24")])
    _patch_settings(
        monkeypatch,
        _StubSettings(pools=(ip_network("10.212.0.0/24"),), size=24),
    )

    with pytest.raises(SubnetPoolExhausted):
        _manager(networks)._create_user_network("eido-net-user-u1", "u1")
