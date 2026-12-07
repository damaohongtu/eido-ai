"""每用户 Docker bridge 网络的子网分配。

Gateway 为每个用户创建独立 bridge 网络。未配置子网池时交给 Docker 默认
地址池；配置 ``EIDO_USER_NET_SUBNET_POOL`` 后，从池中挑选第一个未被现有
网络占用的子网，避免默认池耗尽或与宿主 VPC/VPN 路由冲突。

分配本身无状态：每次创建前扫描当前 Docker 网络，因此网络回收后子网会
自动复用，gateway 重启也不需要持久化映射。
"""

from __future__ import annotations

from ipaddress import IPv4Network
from typing import Iterable


class SubnetPoolExhausted(RuntimeError):
    """配置的子网池中已没有可用子网。"""


def allocate_user_subnet(
    pools: tuple[IPv4Network, ...] | list[IPv4Network],
    prefixlen: int,
    used: Iterable[IPv4Network],
) -> IPv4Network:
    """在 ``pools`` 中分配一个未与 ``used`` 重叠的 ``/prefixlen`` 子网。

    按池声明的顺序、每个池内按地址顺序扫描，返回第一个空闲子网。
    池全部占满时抛 :class:`SubnetPoolExhausted`。
    """
    used_networks = tuple(used)
    for pool in pools:
        if prefixlen < pool.prefixlen:
            raise ValueError(
                f"子网大小 /{prefixlen} 必须不小于子网池 {pool} 的前缀长度 /{pool.prefixlen}"
            )
        for candidate in pool.subnets(new_prefix=prefixlen):
            if not any(candidate.overlaps(net) for net in used_networks):
                return candidate
    pool_desc = ", ".join(str(pool) for pool in pools) or "(空)"
    raise SubnetPoolExhausted(
        f"用户网络子网池已耗尽：池={pool_desc}，子网大小=/{prefixlen}"
    )
