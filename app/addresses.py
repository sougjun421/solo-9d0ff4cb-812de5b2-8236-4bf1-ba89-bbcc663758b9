"""静态 IPv6 地址申请与撞址探测（DAD）的核心逻辑。

规则
----
* 申请的地址必须属于当前仍在通告（前缀未到期）的 /64 前缀。
* 探测窗口固定 2 个虚拟秒，半开区间 ``[submitted_at, submitted_at + 2)``；
  窗口走完且无冲突、前缀仍有效，地址才启用。
* 两台主机对同一地址的探测窗口只要重叠，两笔申请都判 ``conflict``。
* 地址启用后，其他主机对同址的新申请直接拒绝（``address_in_use``）；
  同一主机重提仍在探测或已启用的同址，返回原申请（幂等）。
* 前缀在探测结束前或同刻到期 -> 探测失败（``failed``），地址不能启用。
* 已启用地址随前缀到期而失效；到期前续租按新截止处理，失效时刻顺延。
* ``setup`` / ``reset`` 清空全部申请。

所有状态随虚拟时钟惰性对账（reconcile）：状态迁移只依赖提交时刻、
探测截止与前缀有效截止等固定时刻，因此一次快进跨过启用与失效也能
准确还原各自的发生时刻（``enabled_at`` / ``expired_at``）。

本类不自带锁：所有方法都在 :class:`~app.state.DrillState` 的锁内调用。
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .state import DrillState, Link, LinkName

#: 撞址探测固定时长（虚拟秒）
PROBE_SECONDS: float = 2.0

# ---- 申请状态 ----------------------------------------------------------
STATUS_PROBING = "probing"
STATUS_CONFLICT = "conflict"
STATUS_ENABLED = "enabled"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

# 终态/冻结态：对账时不再迁移
_FROZEN_STATUSES = frozenset({STATUS_CONFLICT, STATUS_EXPIRED, STATUS_FAILED})


@dataclass
class AddressApplication:
    """一笔静态地址申请的内部记录。"""

    application_id: int
    host: str
    address: str
    uplink: "LinkName"
    prefix: str
    submitted_at: float
    probe_ends_at: float
    status: str = STATUS_PROBING
    conflict_with: list[int] = field(default_factory=list)
    enabled_at: Optional[float] = None
    expired_at: Optional[float] = None
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "application_id": self.application_id,
            "host": self.host,
            "address": self.address,
            "uplink": self.uplink,
            "prefix": self.prefix,
            "status": self.status,
            "submitted_at": self.submitted_at,
            "probe_seconds": PROBE_SECONDS,
            "probe_ends_at": self.probe_ends_at,
            "enabled_at": self.enabled_at,
            "expired_at": self.expired_at,
            "conflict_with": list(self.conflict_with),
            "reason": self.reason,
        }


class AddressManager:
    """管理全部地址申请，随 :class:`DrillState` 的虚拟时钟推进对账。"""

    def __init__(self) -> None:
        self._apps: list[AddressApplication] = []
        self._next_id: int = 1

    # ---- 清空 ----------------------------------------------------------

    def reset(self) -> None:
        self._apps.clear()
        self._next_id = 1

    # ---- 对账 ----------------------------------------------------------

    def reconcile(self, state: "DrillState") -> None:
        """按当前虚拟时钟把每笔申请迁移到应处状态。

        只依赖固定截止时刻，可一次跨越多个事件：
        探测中 ->（探测窗口走完且前缀仍有效）启用 ->（前缀到期）失效；
        探测中前缀提前/同刻到期则直接判失败。
        """
        now = state.now
        for app in self._apps:
            if app.status in _FROZEN_STATUSES:
                continue
            link = state.links.get(app.uplink)
            prefix_expired = link is None or link.is_expired(now)
            # 到期时刻以前缀有效截止为准（续租会顺延该截止）
            deadline = link.valid_until if link is not None else now

            if app.status == STATUS_PROBING:
                if now < app.probe_ends_at:
                    # 探测窗口尚未走完：前缀提前到期则立即判失败，否则继续探测
                    if prefix_expired:
                        app.status = STATUS_FAILED
                        app.reason = "prefix_expired_during_probe"
                        app.expired_at = deadline
                    continue
                # 窗口走完：以探测截止瞬间的前缀有效性定启用与否。
                # 同刻到期（probe_ends_at == valid_until）优先判失败，不启用。
                if app.probe_ends_at >= deadline:
                    app.status = STATUS_FAILED
                    app.reason = "prefix_expired_during_probe"
                    app.expired_at = deadline
                    continue
                app.status = STATUS_ENABLED
                app.enabled_at = app.probe_ends_at
                app.reason = None

            if app.status == STATUS_ENABLED and prefix_expired:
                # 已启用地址随前缀到期失效（可能与启用在同一次快进中先后发生）
                app.status = STATUS_EXPIRED
                app.reason = "prefix_expired"
                app.expired_at = deadline

    # ---- 提交申请 ------------------------------------------------------

    def submit(self, state: "DrillState", host: str, address: str) -> AddressApplication:
        from .state import DrillError, LINK_NAMES

        host = (host or "").strip()
        if not host:
            raise DrillError("invalid_host", "主机标识不能为空")
        try:
            addr = ipaddress.ip_address(address)
        except ValueError as exc:
            raise DrillError(
                "invalid_address", f"非法 IPv6 地址: {address!r}"
            ) from exc
        if addr.version != 6:
            raise DrillError("invalid_address", f"仅支持 IPv6 地址: {address!r}")

        matched: Optional[tuple["LinkName", "Link"]] = None
        for name in LINK_NAMES:
            link = state.links[name]
            if addr in link.network():
                matched = (name, link)
                break
        if matched is None:
            raise DrillError(
                "address_not_in_any_prefix",
                f"地址 {addr} 不属于任一已录入的 /64 前缀",
            )
        uplink, link = matched
        # “还在通告”即前缀未到期；链路离线只取消首选，有效寿命仍通告。
        if link.is_expired(state.now):
            raise DrillError(
                "prefix_not_advertised",
                f"前缀 {link.prefix} 已到期撤下通告，不能在其中启用地址",
            )

        normalized = str(addr)
        now = state.now
        self.reconcile(state)

        # 同一主机重提仍在探测或已启用的同址：返回原申请（幂等）
        for app in self._apps:
            if (
                app.host == host
                and app.address == normalized
                and app.status in (STATUS_PROBING, STATUS_ENABLED)
            ):
                return app

        # 其他主机的同址申请处理
        overlapping: list[AddressApplication] = []
        for app in self._apps:
            if app.address != normalized:
                continue
            if app.status == STATUS_ENABLED:
                raise DrillError(
                    "address_in_use",
                    f"地址 {normalized} 已被主机 {app.host} 启用，拒绝其他主机申请",
                )
            if app.status == STATUS_PROBING and now < app.probe_ends_at:
                # 窗口为 [submitted_at, probe_ends_at)：此刻早于对方探测截止即重叠
                overlapping.append(app)

        new_app = AddressApplication(
            application_id=self._next_id,
            host=host,
            address=normalized,
            uplink=uplink,
            prefix=link.prefix,
            submitted_at=now,
            probe_ends_at=now + PROBE_SECONDS,
        )
        self._next_id += 1
        self._apps.append(new_app)

        if overlapping:
            # 两笔（或多笔）同址探测重叠：全部判冲突
            new_app.status = STATUS_CONFLICT
            new_app.reason = "duplicate_address_detection"
            new_app.conflict_with = [other.application_id for other in overlapping]
            for other in overlapping:
                other.status = STATUS_CONFLICT
                other.reason = "duplicate_address_detection"
                if new_app.application_id not in other.conflict_with:
                    other.conflict_with.append(new_app.application_id)
        return new_app

    # ---- 查询 ----------------------------------------------------------

    def get(self, state: "DrillState", application_id: int) -> Optional[AddressApplication]:
        self.reconcile(state)
        for app in self._apps:
            if app.application_id == application_id:
                return app
        return None

    def list(
        self, state: "DrillState", host: Optional[str] = None
    ) -> list[AddressApplication]:
        self.reconcile(state)
        if host is None:
            return list(self._apps)
        host = host.strip()
        return [app for app in self._apps if app.host == host]
