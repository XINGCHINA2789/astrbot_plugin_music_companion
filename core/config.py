"""强类型全可选项配置模型与解析器。

所有能力均暴露为用户可选项，缺失或脏配置一律安全回落到合理默认值，
并兼容顶层扁平键与按分组嵌套的 AstrBotConfig 结构。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import VALID_SOURCES

UNLIMITED_CAP = -1

VALID_BACKENDS = frozenset({"auto_music_hub", "ncm_direct", "kg_direct", "direct_multi"})
VALID_DISCOVERY_CHANNELS = frozenset(
    {
        "daily_recommend",
        "personal_fm",
        "recommend_playlist",
        "followed_artists",
        "toplist",
        "interest_search",
    }
)
VALID_QUALITIES = frozenset({"auto", "jymaster", "hires", "lossless", "320", "128"})
VALID_CARRIER_MODES = frozenset(
    {
        "smart_file_card_link",
        "smart_voice_card_link",
        "file_only",
        "voice_only",
        "card_only",
        "file_and_card",
        "message_only",
        "off",
    }
)
VALID_OVERSIZE_STRATEGIES = frozenset(
    {"downgrade_quality", "transcode", "fallback_card_link", "force_send"}
)
VALID_TRANSCODE_FORMATS = frozenset({"flac_16bit", "mp3_320", "mp3_192"})
VALID_COMPANION_MODES = frozenset({"auto", "force_standalone", "pc_only"})
VALID_ROLE_GATE_MODES = frozenset({"auto", "off"})


def is_unlimited_cap(value: Any) -> bool:
    """判断配额是否为不限（-1）。"""
    try:
        if isinstance(value, bool):
            return False
        return int(value) < 0
    except (TypeError, ValueError):
        return False


def parse_cap_int(value: Any, default: int, *, min_positive: int = 0) -> int:
    """解析支持 -1（不限）的非负整数配额。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < 0:
        return UNLIMITED_CAP
    return max(min_positive, parsed)


def _as_bool(d: Mapping[str, Any], key: str, default: bool) -> bool:
    val = d.get(key, default)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _as_int(
    d: Mapping[str, Any],
    key: str,
    default: int,
    *,
    lo: int | None = None,
    hi: int | None = None,
) -> int:
    val = d.get(key, default)
    if val is None or isinstance(val, bool):
        return default
    try:
        out = int(val)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        out = max(lo, out)
    if hi is not None:
        out = min(hi, out)
    return out


def _as_float(
    d: Mapping[str, Any],
    key: str,
    default: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    val = d.get(key, default)
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        out = max(lo, out)
    if hi is not None:
        out = min(hi, out)
    return out


def _as_str(d: Mapping[str, Any], key: str, default: str = "") -> str:
    val = d.get(key, default)
    if val is None:
        return default
    return str(val).strip()


def _as_enum(
    d: Mapping[str, Any], key: str, default: str, allowed: frozenset[str]
) -> str:
    raw = _as_str(d, key, default).lower()
    return raw if raw in allowed else default


def _as_str_list(d: Mapping[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = d.get(key)
    if raw is None:
        return default
    if isinstance(raw, str):
        items = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
        return tuple(dict.fromkeys(items))
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw if str(x).strip()]
        return tuple(dict.fromkeys(items))
    return default


@dataclass(slots=True)
class MusicCompanionConfig:
    """全可选项配置快照。"""

    enable: bool = True

    # 1. 自主听歌与调度
    auto_listen_enabled: bool = False
    interval_minutes: int = 180
    jitter_minutes: int = 25
    min_gap_seconds: int = 30
    daily_listen_limit: int = 20
    daily_share_limit: int = 5
    max_shares_per_session: int = 1
    allow_silent_listen: bool = True
    dry_run: bool = False
    standalone_quiet_hours: str = "00:00-08:00"
    standalone_target_umos: tuple[str, ...] = ()

    # 2. 音源与发现策略
    music_backend: str = "auto_music_hub"
    ncm_direct_api_base: str = "http://127.0.0.1:3000"
    ncm_direct_cookie: str = ""
    kg_direct_api_base: str = ""
    kg_direct_cookie: str = ""
    enabled_sources: tuple[str, ...] = VALID_SOURCES
    discovery_channels: tuple[str, ...] = (
        "daily_recommend",
        "personal_fm",
        "recommend_playlist",
        "followed_artists",
        "interest_search",
    )
    interests: tuple[str, ...] = ()
    max_candidates_per_run: int = 8
    explore_rate: float = 0.25
    share_min_score: float = 7.5
    promote_min_score: float = 6.0
    dedup_window_days: int = 30

    # 3. 音乐载体、多线程下载与大文件投递
    preferred_quality: str = "auto"
    share_carrier_mode: str = "smart_file_card_link"
    zero_orphan_ordering: bool = True
    include_url_in_text: bool = True
    download_threads: int = 8
    download_chunk_mb: int = 4
    download_timeout_s: int = 180
    file_upload_timeout_s: int = 180
    base64_inline_max_mb: int = 18
    max_file_mb: int = UNLIMITED_CAP
    oversize_strategy: str = "downgrade_quality"
    transcode_format: str = "mp3_320"
    verify_unencrypted_magic: bool = True
    keep_temp_file_s: int = 120
    temp_dir: str = ""

    # 4. 模型槽位与 ACP 会话缓存隔离
    pick_provider_id: str = ""
    judge_provider_id: str = ""
    copy_provider_id: str = ""
    acp_stateless_bg: bool = True
    llm_timeout_s: int = 30
    use_host_persona_in_standalone: bool = True

    # 5. PC / MC 伴侣联动
    companion_mode: str = "auto"
    role_gate_mode: str = "auto"
    record_pc_activity: bool = True
    record_memory: bool = True
    memory_min_score: float = 8.5
    skip_memory_in_foreground: bool = True
    daily_memory_write_cap: int = 2
    companion_delivery_wait_s: float = 35.0
    owner_only_browse_tool: bool = True
    owner_user_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> MusicCompanionConfig:
        """从 AstrBotConfig 或普通字典构建配置对象，忽略未知键。"""
        cfg = raw if isinstance(raw, Mapping) else {}
        pro = cfg.get("proactive") if isinstance(cfg.get("proactive"), Mapping) else cfg
        dis = cfg.get("discovery") if isinstance(cfg.get("discovery"), Mapping) else cfg
        dlv = cfg.get("delivery") if isinstance(cfg.get("delivery"), Mapping) else cfg
        llm = cfg.get("llm") if isinstance(cfg.get("llm"), Mapping) else cfg
        cmp = cfg.get("companion") if isinstance(cfg.get("companion"), Mapping) else cfg

        raw_sources = _as_str_list(dis, "enabled_sources", VALID_SOURCES)
        sources = tuple(s.lower() for s in raw_sources if s.lower() in VALID_SOURCES) or VALID_SOURCES

        default_channels = (
            "daily_recommend",
            "personal_fm",
            "recommend_playlist",
            "followed_artists",
            "interest_search",
        )
        raw_channels = _as_str_list(dis, "discovery_channels", default_channels)
        channels = (
            tuple(c.lower() for c in raw_channels if c.lower() in VALID_DISCOVERY_CHANNELS)
            or default_channels
        )

        return cls(
            enable=_as_bool(cfg, "enable", True),
            # proactive
            auto_listen_enabled=_as_bool(pro, "auto_listen_enabled", False),
            interval_minutes=_as_int(pro, "interval_minutes", 180, lo=5, hi=1440),
            jitter_minutes=_as_int(pro, "jitter_minutes", 25, lo=0, hi=360),
            min_gap_seconds=_as_int(pro, "min_gap_seconds", 30, lo=0, hi=3600),
            daily_listen_limit=parse_cap_int(pro.get("daily_listen_limit"), 20, min_positive=1),
            daily_share_limit=parse_cap_int(pro.get("daily_share_limit"), 5, min_positive=0),
            max_shares_per_session=_as_int(pro, "max_shares_per_session", 1, lo=1, hi=10),
            allow_silent_listen=_as_bool(pro, "allow_silent_listen", True),
            dry_run=_as_bool(pro, "dry_run", False),
            standalone_quiet_hours=_as_str(pro, "standalone_quiet_hours", "00:00-08:00"),
            standalone_target_umos=_as_str_list(pro, "standalone_target_umos", ()),
            # discovery
            music_backend=_as_enum(dis, "music_backend", "auto_music_hub", VALID_BACKENDS),
            ncm_direct_api_base=_as_str(dis, "ncm_direct_api_base", "http://127.0.0.1:3000").rstrip("/"),
            ncm_direct_cookie=_as_str(dis, "ncm_direct_cookie", ""),
            kg_direct_api_base=_as_str(dis, "kg_direct_api_base", "").rstrip("/"),
            kg_direct_cookie=_as_str(dis, "kg_direct_cookie", ""),
            enabled_sources=sources,
            discovery_channels=channels,
            interests=_as_str_list(dis, "interests", ()),
            max_candidates_per_run=_as_int(dis, "max_candidates_per_run", 8, lo=1, hi=30),
            explore_rate=_as_float(dis, "explore_rate", 0.25, lo=0.0, hi=1.0),
            share_min_score=_as_float(dis, "share_min_score", 7.5, lo=1.0, hi=10.0),
            promote_min_score=_as_float(dis, "promote_min_score", 6.0, lo=1.0, hi=10.0),
            dedup_window_days=_as_int(dis, "dedup_window_days", 30, lo=0, hi=3650),
            # delivery
            preferred_quality=_as_enum(dlv, "preferred_quality", "auto", VALID_QUALITIES),
            share_carrier_mode=_as_enum(
                dlv, "share_carrier_mode", "smart_file_card_link", VALID_CARRIER_MODES
            ),
            zero_orphan_ordering=_as_bool(dlv, "zero_orphan_ordering", True),
            include_url_in_text=_as_bool(dlv, "include_url_in_text", True),
            download_threads=_as_int(dlv, "download_threads", 8, lo=1, hi=16),
            download_chunk_mb=_as_int(dlv, "download_chunk_mb", 4, lo=1, hi=32),
            download_timeout_s=_as_int(dlv, "download_timeout_s", 180, lo=15, hi=1800),
            file_upload_timeout_s=_as_int(dlv, "file_upload_timeout_s", 180, lo=15, hi=1800),
            base64_inline_max_mb=_as_int(dlv, "base64_inline_max_mb", 18, lo=0, hi=64),
            max_file_mb=parse_cap_int(dlv.get("max_file_mb"), UNLIMITED_CAP, min_positive=1),
            oversize_strategy=_as_enum(
                dlv, "oversize_strategy", "downgrade_quality", VALID_OVERSIZE_STRATEGIES
            ),
            transcode_format=_as_enum(
                dlv, "transcode_format", "mp3_320", VALID_TRANSCODE_FORMATS
            ),
            verify_unencrypted_magic=_as_bool(dlv, "verify_unencrypted_magic", True),
            keep_temp_file_s=_as_int(dlv, "keep_temp_file_s", 120, lo=10, hi=3600),
            temp_dir=_as_str(dlv, "temp_dir", ""),
            # llm
            pick_provider_id=_as_str(llm, "pick_provider_id", ""),
            judge_provider_id=_as_str(llm, "judge_provider_id", ""),
            copy_provider_id=_as_str(llm, "copy_provider_id", ""),
            acp_stateless_bg=_as_bool(llm, "acp_stateless_bg", True),
            llm_timeout_s=_as_int(llm, "llm_timeout_s", 30, lo=5, hi=300),
            use_host_persona_in_standalone=_as_bool(llm, "use_host_persona_in_standalone", True),
            # companion
            companion_mode=_as_enum(cmp, "companion_mode", "auto", VALID_COMPANION_MODES),
            role_gate_mode=_as_enum(cmp, "role_gate_mode", "auto", VALID_ROLE_GATE_MODES),
            record_pc_activity=_as_bool(cmp, "record_pc_activity", True),
            record_memory=_as_bool(cmp, "record_memory", True),
            memory_min_score=_as_float(cmp, "memory_min_score", 8.5, lo=1.0, hi=10.0),
            skip_memory_in_foreground=_as_bool(cmp, "skip_memory_in_foreground", True),
            daily_memory_write_cap=parse_cap_int(
                cmp.get("daily_memory_write_cap"), 2, min_positive=0
            ),
            companion_delivery_wait_s=_as_float(
                cmp, "companion_delivery_wait_s", 35.0, lo=1.0, hi=180.0
            ),
            owner_only_browse_tool=_as_bool(cmp, "owner_only_browse_tool", True),
            owner_user_ids=_as_str_list(cmp, "owner_user_ids", ()),
        )
