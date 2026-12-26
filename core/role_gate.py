"""角色听歌门禁（对标 video_watch RoleBrowseGate，支持无 PC 通用降级）。

行为规则：
- role_gate_mode == "off"：直接放行；
- 有 PC 且 companion_mode != "force_standalone"：
  检查角色是否处于睡眠/忙碌/勿扰状态，睡眠或忙碌时暂缓后台自主听歌并给出建议复检时间；
- 无 PC 或 force_standalone：
  按 standalone_quiet_hours（如 "00:00-08:00"）执行本地作息静默保护；
- 主人主动指令“去刷歌”（bypass_browse_gate=True, ignore_foreground_busy=True）：
  绕过自主听歌意愿/忙碌拦截，保留去重与品质分享门槛。
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import TAG
from .config import MusicCompanionConfig

logger = logging.getLogger(TAG)

_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-~至到]\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(slots=True)
class MusicRoleDecision:
    """角色听歌门禁决策结果。"""

    allow_listen: bool
    allow_share: bool
    reason: str
    suggested_recheck_minutes: int = 60
    source: str = "rule"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_listen": self.allow_listen,
            "allow_share": self.allow_share,
            "reason": self.reason,
            "suggested_recheck_minutes": self.suggested_recheck_minutes,
            "source": self.source,
        }


def is_within_quiet_hours(spec: str, now_dt: datetime.datetime) -> bool:
    """判断当前本地时间是否落在静默区间内（支持跨午夜，如 23:30-07:30）。"""
    raw = (spec or "").strip()
    if not raw:
        return False
    m = _QUIET_RE.match(raw)
    if not m:
        return False
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return False
    cur = now_dt.hour * 60 + now_dt.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    # 跨午夜区间
    return cur >= start or cur < end


class MusicRoleGate:
    """音乐自主听歌前置门禁（PC 角色态优先，无 PC 自动降级为本地作息门禁）。"""

    def __init__(
        self,
        config: MusicCompanionConfig,
        companion_bridge: Any,
        *,
        now_fn: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self.config = config
        self._bridge = companion_bridge
        self._now_fn = now_fn or datetime.datetime.now

    async def evaluate(
        self,
        *,
        ignore_foreground_busy: bool = False,
    ) -> MusicRoleDecision:
        if self.config.role_gate_mode == "off":
            return MusicRoleDecision(
                allow_listen=True,
                allow_share=True,
                reason="role_gate_off",
                source="off",
            )

        # 1. 有 PC 时优先读取 PC 角色实时状态（睡眠 / 忙碌 / 冷却）
        if (
            self.config.companion_mode != "force_standalone"
            and self._bridge is not None
            and callable(getattr(self._bridge, "get_pc_role_status", None))
        ):
            pc_state = await self._bridge.get_pc_role_status()
            if pc_state is not None:
                if pc_state.get("sleeping"):
                    return MusicRoleDecision(
                        allow_listen=False,
                        allow_share=False,
                        reason="role_sleeping",
                        suggested_recheck_minutes=90,
                        source="private_companion",
                    )
                if pc_state.get("dnd"):
                    return MusicRoleDecision(
                        allow_listen=False,
                        allow_share=False,
                        reason="role_dnd",
                        suggested_recheck_minutes=60,
                        source="private_companion",
                    )
                if pc_state.get("busy") and not ignore_foreground_busy:
                    return MusicRoleDecision(
                        allow_listen=False,
                        allow_share=False,
                        reason="role_foreground_busy",
                        suggested_recheck_minutes=30,
                        source="private_companion",
                    )
                if pc_state.get("share_cooldown"):
                    return MusicRoleDecision(
                        allow_listen=True,
                        allow_share=False,
                        reason="companion_share_cooldown",
                        suggested_recheck_minutes=45,
                        source="private_companion",
                    )
                return MusicRoleDecision(
                    allow_listen=True,
                    allow_share=True,
                    reason="pc_role_ready",
                    source="private_companion",
                )

        # 2. 普通用户 / 无 PC 通用降级：本地安静时段作息保护
        now_dt = self._now_fn()
        if is_within_quiet_hours(self.config.standalone_quiet_hours, now_dt):
            return MusicRoleDecision(
                allow_listen=False,
                allow_share=False,
                reason=f"standalone_quiet_hours({self.config.standalone_quiet_hours})",
                suggested_recheck_minutes=60,
                source="standalone_quiet",
            )

        return MusicRoleDecision(
            allow_listen=True,
            allow_share=True,
            reason="standalone_ready",
            source="standalone",
        )
