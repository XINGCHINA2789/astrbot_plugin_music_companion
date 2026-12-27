"""astrbot_plugin_music_companion 全场景自动化测试套件。

覆盖：
1. Schema 与全可选项配置解析边界；
2. 真实本地 HTTP Range 多线程分片下载、单流回退与无加密魔数校验（拦截加密壳/错误页）；
3. 大文件绕过 base64 直传磁盘路径、超限自动降档音质自愈与 smart 载体瀑布降级；
4. Antigravity ACP 兼容：后台无状态隔离（session_id=None/contexts=[]/func_tool=None）与 <think> 清洗；
5. 普通用户通用降级（无 PC、无 MC、本地跨午夜安静时段门禁）与 PC+MC 全栈联动（Path 1A + 零孤儿 + W2/W3 + MC 直写兜底）；
6. 主人 LLM 工具 `music_hub_proactive_browse` 权限校验与精简 JSON 输出。
"""

from __future__ import annotations

import datetime
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# 确保从插件根目录导入
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_music_companion.core.companion_bridge import MusicCompanionBridge
from astrbot_plugin_music_companion.core.config import MusicCompanionConfig
from astrbot_plugin_music_companion.core.delivery import MusicCarrierDeliverer
from astrbot_plugin_music_companion.core.downloader import (
    detect_unencrypted_audio_magic,
    download_audio_multithread,
)
from astrbot_plugin_music_companion.core.llm_helper import (
    clean_llm_text,
    extract_json_object,
    invoke_stateless_llm,
)
from astrbot_plugin_music_companion.core.proactive import MusicProactiveOrchestrator
from astrbot_plugin_music_companion.core.role_gate import MusicRoleGate, is_within_quiet_hours
from astrbot_plugin_music_companion.core.source_bridge import (
    MusicSourceBridge,
    ResolvedStream,
    next_lower_qualities,
)
from astrbot_plugin_music_companion.core.store import MusicCompanionStore, SongCandidate
from astrbot_plugin_music_companion.main import MusicCompanionPlugin


def _make_fake_flac(size_bytes: int) -> bytes:
    """构造带合法 fLaC 魔数头的测试二进制音频流。"""
    header = b"fLaC\x00\x00\x00\x22" + b"\x10\x00\x10\x00"
    body = bytes((i % 251 for i in range(max(0, size_bytes - len(header)))))
    return header + body


def _start_range_http_server(
    payload: bytes, *, support_range: bool = True
) -> tuple[ThreadingHTTPServer, str, list[str]]:
    """启动真实本地多线程 HTTP 服务，记录收到的 Range 请求头。"""
    seen_ranges: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            pass

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            if support_range:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self) -> None:
            rng = self.headers.get("Range")
            if rng:
                seen_ranges.append(rng)
            if support_range and rng and rng.startswith("bytes="):
                part = rng.split("=", 1)[1].strip()
                s_str, e_str = part.split("-", 1)
                start = int(s_str)
                end = int(e_str) if e_str else len(payload) - 1
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/master.flac", seen_ranges


def test_schema_valid_and_config_all_options_and_fallbacks() -> None:
    schema_path = PLUGIN_ROOT / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    for section in ("enable", "proactive", "discovery", "delivery", "llm", "companion"):
        assert section in schema

    cfg = MusicCompanionConfig.from_mapping(
        {
            "enable": True,
            "proactive": {
                "auto_listen_enabled": True,
                "daily_listen_limit": -1,
                "daily_share_limit": -1,
                "standalone_quiet_hours": "23:30-07:30",
            },
            "delivery": {
                "preferred_quality": "jymaster",
                "share_carrier_mode": "file_and_card",
                "download_threads": 12,
                "max_file_mb": 120,
                "oversize_strategy": "downgrade_quality",
                "base64_inline_max_mb": 18,
            },
            "llm": {
                "pick_provider_id": "deepseek/deepseek-flash",
                "acp_stateless_bg": True,
            },
            "unknown_legacy_section": {"foo": "bar"},
        }
    )
    assert cfg.auto_listen_enabled is True
    assert cfg.daily_listen_limit == -1
    assert cfg.daily_share_limit == -1
    assert cfg.preferred_quality == "jymaster"
    assert cfg.share_carrier_mode == "file_and_card"
    assert cfg.download_threads == 12
    assert cfg.max_file_mb == 120
    assert cfg.pick_provider_id == "deepseek/deepseek-flash"

    # 非法枚举值自动安全回落
    bad_cfg = MusicCompanionConfig.from_mapping(
        {
            "delivery": {
                "preferred_quality": "invalid_quality",
                "share_carrier_mode": "invalid_mode",
                "oversize_strategy": "boom",
                "download_threads": 999,
            }
        }
    )
    assert bad_cfg.preferred_quality == "auto"
    assert bad_cfg.share_carrier_mode == "smart_file_card_link"
    assert bad_cfg.oversize_strategy == "downgrade_quality"
    assert bad_cfg.download_threads == 16


def test_audio_magic_verification_and_quiet_hours() -> None:
    assert detect_unencrypted_audio_magic(b"fLaC\x00\x00\x00\x22\x10\x00\x10\x00") == (True, "flac")
    assert detect_unencrypted_audio_magic(b"ID3\x03\x00\x00\x00\x00\x00\x00\x00\x00") == (True, "mp3")
    assert detect_unencrypted_audio_magic(b"\x00\x00\x00\x20ftypM4A \x00\x00") == (True, "m4a")
    # 拦截网易云加密壳与 HTML 错误页
    assert detect_unencrypted_audio_magic(b"CTENFDAM\x00\x00\x00\x00\x00\x00") == (
        False,
        "ncm_encrypted",
    )
    assert detect_unencrypted_audio_magic(b"<!DOCTYPE html><html>403</html>") == (
        False,
        "html_or_json_error_page",
    )

    # 跨午夜安静时段判断
    assert is_within_quiet_hours("23:30-07:30", datetime.datetime(2026, 12, 27, 0, 30)) is True
    assert is_within_quiet_hours("23:30-07:30", datetime.datetime(2026, 12, 27, 23, 45)) is True
    assert is_within_quiet_hours("23:30-07:30", datetime.datetime(2026, 12, 27, 14, 0)) is False
    assert is_within_quiet_hours("", datetime.datetime(2026, 12, 27, 3, 0)) is False
    assert next_lower_qualities("ncm", "jymaster") == ["hires", "lossless", "320", "128"]


@pytest.mark.asyncio
async def test_multithread_range_download_and_single_stream_fallback(tmp_path: Path) -> None:
    # 2.5 MB 真实 FLAC 载荷，chunk=1MB + 4 线程 -> 必须触发真实并发 Range 分片并字节级一致
    payload = _make_fake_flac(2 * 1024 * 1024 + 512 * 1024)
    srv, url, seen_ranges = _start_range_http_server(payload, support_range=True)
    try:
        res = await download_audio_multithread(
            url,
            tmp_path / "mt",
            filename_stem="master_song",
            threads=4,
            chunk_mb=1,
            timeout_s=30,
            verify_magic=True,
            allow_private_hosts=True,
        )
        assert res.used_multithread is True
        assert res.threads_used >= 3
        assert res.detected_ext == "flac"
        assert res.size_bytes == len(payload)
        assert res.path.read_bytes() == payload
        assert len(seen_ranges) >= 3
    finally:
        srv.shutdown()

    # 上游不支持 Range 时平滑回退单流
    srv2, url2, _ = _start_range_http_server(payload[: 300 * 1024], support_range=False)
    try:
        res2 = await download_audio_multithread(
            url2,
            tmp_path / "single",
            filename_stem="single_song",
            threads=8,
            chunk_mb=1,
            timeout_s=30,
            verify_magic=True,
            allow_private_hosts=True,
        )
        assert res2.used_multithread is False
        assert res2.size_bytes == 300 * 1024
        assert res2.path.read_bytes() == payload[: 300 * 1024]
    finally:
        srv2.shutdown()


@pytest.mark.asyncio
async def test_large_file_bypasses_base64_and_oversize_auto_downgrades(tmp_path: Path) -> None:
    # 模拟：jymaster 预估 105MB，自动降档到 320 后为 1.2MB 真 FLAC/MP3 并绕过 base64 走 upload_private_file
    small_audio = _make_fake_flac(1200 * 1024)
    srv, url_small, _ = _start_range_http_server(small_audio, support_range=True)
    actions_called: list[tuple[str, dict[str, Any]]] = []

    class _FakeBot:
        async def call_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
            actions_called.append((action, kwargs))
            return {"ok": True}

    class _FakeCtx:
        def get_platform_inst(self, _pid: str) -> Any:
            return types.SimpleNamespace(bot=_FakeBot())

        async def send_message(self, _umo: str, _chain: Any) -> bool:
            return True

    resolved_qualities: list[str] = []

    class _FakeSourceBridge(MusicSourceBridge):
        async def resolve_stream(
            self, song: SongCandidate, *, preferred_quality: str | None = None
        ) -> ResolvedStream | None:
            q = preferred_quality or self.config.preferred_quality
            resolved_qualities.append(q)
            if q in ("jymaster", "hires", "lossless"):
                return ResolvedStream(
                    url=url_small,
                    source="ncm",
                    quality=q,
                    quality_label=q,
                    size_bytes=105 * 1024 * 1024,  # 105MB 超出 50MB 测试上限
                    ext="flac",
                )
            return ResolvedStream(
                url=url_small,
                source="ncm",
                quality="320",
                quality_label="320k",
                size_bytes=len(small_audio),
                ext="flac",
            )

    try:
        cfg = MusicCompanionConfig.from_mapping(
            {
                "delivery": {
                    "preferred_quality": "jymaster",
                    "share_carrier_mode": "smart_file_card_link",
                    "max_file_mb": 50,
                    "oversize_strategy": "downgrade_quality",
                    "base64_inline_max_mb": 0,  # 强制走本地磁盘路径直传 upload_private_file
                    "keep_temp_file_s": 10,
                }
            }
        )
        sb = _FakeSourceBridge(None, cfg)
        deliverer = MusicCarrierDeliverer(
            _FakeCtx(), cfg, sb, tmp_path / "dl", allow_private_hosts=True
        )
        song = SongCandidate(source="ncm", sid="123456", name="晴天", artist="周杰伦")
        out = await deliverer.deliver_carrier("aiocqhttp:FriendMessage:10001", song)
        await deliverer.close()

        assert out.ok is True
        assert out.delivered_carriers == ["file"]
        assert out.quality_used == "320k"
        assert resolved_qualities == ["jymaster", "hires", "lossless", "320"]
        # 必须走 upload_private_file 本地路径直传，绝无 base64://
        assert len(actions_called) == 1
        act_name, act_kw = actions_called[0]
        assert act_name == "upload_private_file"
        assert not str(act_kw["file"]).startswith("base64://")
        assert Path(act_kw["file"]).name.endswith(".flac")
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_acp_stateless_llm_isolation_and_think_cleaning() -> None:
    captured_kwargs: dict[str, Any] = {}

    class _FakeProvider:
        async def text_chat(self, **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return types.SimpleNamespace(
                completion_text='<think>内部推理过程</think>\n```json\n{"index": 2, "score": 8.9, "reason": "旋律很有感染力"}\n```'
            )

    class _FakeCtx:
        def get_using_provider(self) -> Any:
            return _FakeProvider()

    cfg = MusicCompanionConfig.from_mapping({"llm": {"acp_stateless_bg": True}})
    raw = await invoke_stateless_llm(
        _FakeCtx(),
        cfg,
        prompt="挑选歌曲",
        system_prompt="评审器",
        expect_json=True,
    )
    assert raw is not None
    assert "<think>" not in clean_llm_text(raw)
    parsed = extract_json_object(raw)
    assert parsed == {"index": 2, "score": 8.9, "reason": "旋律很有感染力"}

    # 关键兼容断言：绝不复用主会话 session_id / contexts / func_tool，并带后台结构化标记
    assert captured_kwargs["session_id"] is None
    assert captured_kwargs["contexts"] == []
    assert captured_kwargs["func_tool"] is None
    assert "Background Utility Task" in captured_kwargs["system_prompt"]


@pytest.mark.asyncio
async def test_pc_mc_full_integration_and_standalone_fallback(tmp_path: Path) -> None:
    audio_bytes = _make_fake_flac(64 * 1024)
    srv, url_audio, _ = _start_range_http_server(audio_bytes, support_range=False)

    class _FakeNcmClient:
        async def daily_recommend(self) -> list[dict[str, Any]]:
            return [
                {"sid": "9001", "name": "夜曲", "artist": "周杰伦", "album": "十一月的萧邦"},
                {"sid": "9002", "name": "半岛铁盒", "artist": "周杰伦", "album": "八度空间"},
            ]

        async def song_url_best(self, _song: dict[str, Any], preferred: str = "auto") -> dict[str, Any]:
            return {"url": url_audio, "quality": "lossless", "qualityLabel": "无损 FLAC", "size": len(audio_bytes), "ext": "flac"}

    class _FakeMusicHubService:
        config = types.SimpleNamespace(src_enabled=lambda s: s == "ncm")

        def client_of(self, _src: str) -> Any:
            return _FakeNcmClient()

    # ---- 场景 A：PC + MC 全栈联动（睡眠门禁拦截后台；主人刷歌绕过忙碌 + PC Path 1A 零孤儿 + W2/W3 落库）----
    w2_calls: list[Any] = []
    w3_calls: list[Any] = []
    pc_contacts: list[dict[str, Any]] = []
    pc_sleeping = {"flag": True}

    class _FakeProactive:
        def is_authorized(self, _ctx: Any) -> bool:
            return True

        async def submit_external_share(self, **kw: Any) -> dict[str, Any]:
            pc_contacts.append(kw)
            return {"accepted": True, "contact_id": "cid-1", "reason": "ok"}

        async def wait_for_delivery(self, _uid: str, _cid: str, **_kw: Any) -> dict[str, Any]:
            return {"delivered": True}

    class _FakeApp:
        proactive = _FakeProactive()
        memory_push = types.SimpleNamespace(push=lambda rec: w2_calls.append(rec) or "mem-w2-1")
        role_life = types.SimpleNamespace(add_activity=lambda act: w3_calls.append(act) or True)

        def role_state_snapshot(self, _ctx: Any) -> dict[str, bool]:
            return {"sleeping": pc_sleeping["flag"], "busy": False, "dnd": False, "share_cooldown": False}

    class _FakePcApi:
        def list_target_user_ids(self) -> list[str]:
            return ["10001"]

        def mobile_target_context(self, uid: str) -> tuple[Any, Any, Any]:
            scope = types.SimpleNamespace(platform="aiocqhttp", native_scope_id=uid)
            tctx = types.SimpleNamespace(scope=scope, role_binding=None)
            return None, _FakeApp(), tctx

    sent_msgs: list[tuple[str, Any]] = []

    class _FakeCtx:
        async def send_message(self, umo: str, chain: Any) -> bool:
            sent_msgs.append((umo, chain))
            return True

    store_pc = MusicCompanionStore(tmp_path / "pc.db")
    await store_pc.initialize()
    try:
        cfg_pc = MusicCompanionConfig.from_mapping(
            {
                "delivery": {"share_carrier_mode": "smart_file_card_link", "keep_temp_file_s": 10},
                "companion": {
                    "companion_mode": "auto",
                    "role_gate_mode": "auto",
                    "memory_min_score": 7.5,
                },
            }
        )
        sb = MusicSourceBridge(_FakeCtx(), cfg_pc, music_hub_service=_FakeMusicHubService())
        dlv = MusicCarrierDeliverer(_FakeCtx(), cfg_pc, sb, tmp_path / "dl_pc", allow_private_hosts=True)
        bridge = MusicCompanionBridge(_FakeCtx(), cfg_pc, store_pc, pc_api_override=_FakePcApi())
        gate = MusicRoleGate(cfg_pc, bridge)
        orch = MusicProactiveOrchestrator(
            context=_FakeCtx(),
            config=cfg_pc,
            store=store_pc,
            source_bridge=sb,
            deliverer=dlv,
            companion_bridge=bridge,
            role_gate=gate,
        )

        # 1) 后台巡检遇到角色睡眠 -> 门禁拦截，零外发
        r_sleep = await orch.run_once(is_background=True)
        assert r_sleep.status == "role_gate_blocked"
        assert pc_contacts == []

        # 2) 主人主动指令“去刷歌”（bypass_browse_gate=True）-> 走 PC Path 1A + 零孤儿文件 + W2/W3 落库
        r_owner = await orch.run_once(bypass_browse_gate=True, ignore_foreground_busy=True, user_id="10001")
        assert r_owner.status == "shared"
        assert r_owner.text_result is not None and r_owner.text_result.channel == "private_companion"
        assert len(pc_contacts) == 1
        assert len(sent_msgs) == 1  # 零孤儿确认后附发文件
        assert len(w2_calls) == 1
        assert len(w3_calls) == 1
        assert r_owner.memory_result is not None and r_owner.memory_result.ok is True

        # 幂等保护：同日同曲目再次调用记忆写入不会重复落库
        dup_mem = await bridge.record_music_activity_and_memory(
            r_owner.selected_song, silent=False, score=9.0  # type: ignore[arg-type]
        )
        assert dup_mem.status == "already_recorded"
        assert len(w2_calls) == 1
        await dlv.close()
    finally:
        await store_pc.close()

    # ---- 场景 B：普通用户通用降级（无 PC，但有 MC 独立直写兜底）----
    mc_direct_calls: list[dict[str, Any]] = []

    class _FakeMcBridge:
        async def record_persona_life(self, **kw: Any) -> str:
            mc_direct_calls.append(kw)
            return "mc-direct-1"

    sent_msgs.clear()
    store_std = MusicCompanionStore(tmp_path / "std.db")
    await store_std.initialize()
    await store_std.add_subscriber("aiocqhttp:FriendMessage:20002")
    try:
        cfg_std = MusicCompanionConfig.from_mapping(
            {
                "proactive": {"standalone_quiet_hours": ""},
                "delivery": {"share_carrier_mode": "smart_file_card_link", "keep_temp_file_s": 10},
                "companion": {"companion_mode": "auto", "memory_min_score": 7.5},
            }
        )
        sb2 = MusicSourceBridge(_FakeCtx(), cfg_std, music_hub_service=_FakeMusicHubService())
        dlv2 = MusicCarrierDeliverer(_FakeCtx(), cfg_std, sb2, tmp_path / "dl_std", allow_private_hosts=True)
        bridge2 = MusicCompanionBridge(_FakeCtx(), cfg_std, store_std, mc_bridge_override=_FakeMcBridge())
        gate2 = MusicRoleGate(cfg_std, bridge2)
        orch2 = MusicProactiveOrchestrator(
            context=_FakeCtx(),
            config=cfg_std,
            store=store_std,
            source_bridge=sb2,
            deliverer=dlv2,
            companion_bridge=bridge2,
            role_gate=gate2,
        )
        r_std = await orch2.run_once(is_background=True)
        assert r_std.status == "shared"
        assert r_std.text_result is not None and r_std.text_result.channel == "standalone"
        # 普通用户收到推荐文案 + 无加密文件（共 2 条消息），MC 独立直写成功
        assert len(sent_msgs) == 2
        assert len(mc_direct_calls) == 1
        assert mc_direct_calls[0]["source_plugin"] == "astrbot_plugin_music_companion"
        await dlv2.close()
    finally:
        await store_std.close()
        srv.shutdown()


@pytest.mark.asyncio
async def test_owner_llm_tool_permission_and_dry_run(tmp_path: Path) -> None:
    plugin = MusicCompanionPlugin(
        context=None,
        config={
            "delivery": {"temp_dir": str(tmp_path / "t")},
            "companion": {"owner_only_browse_tool": True, "owner_user_ids": ["99999"]},
        },
    )
    plugin.data_dir = tmp_path / "data"
    await plugin._ensure_initialized()
    try:
        stranger_ev = types.SimpleNamespace(
            get_sender_id=lambda: "11111",
            is_admin=lambda: False,
            unified_msg_origin="aiocqhttp:FriendMessage:11111",
        )
        denied = json.loads(await plugin.music_hub_proactive_browse(stranger_ev))
        assert denied["ok"] is False
        assert denied["reason"] == "owner_only_tool"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_music_hub_real_contract_duration_playlist_and_raw_size() -> None:
    """回归：兼容 music_hub 真实返回结构（duration='MM:SS'+dtMs、playlist_songs、raw.size）。"""

    class _RealLikeNcmClient:
        async def daily_recommend(self) -> list[dict[str, Any]]:
            return [
                {
                    "index": 1,
                    "source": "ncm",
                    "sid": "32705301",
                    "sid2": "",
                    "name": "夏日寒风",
                    "artist": "谭咏麟",
                    "album": "雷霆精选",
                    "duration": "04:10",
                    "dtMs": 250000,
                },
                {
                    "index": 2,
                    "source": "ncm",
                    "sid": "32705302",
                    "name": "仅字符串时长",
                    "artist": "测试歌手",
                    "duration": "03:45",
                },
                {
                    "index": 3,
                    "source": "ncm",
                    "sid": "32705303",
                    "name": "异常时长容错",
                    "artist": "测试歌手",
                    "duration": "N/A",
                },
            ]

        async def recommend_playlists(self) -> list[dict[str, Any]]:
            return [{"id": "pl-1", "name": "精选歌单"}]

        async def playlist_songs(self, pid: str, limit: int = 30) -> list[dict[str, Any]]:
            assert pid == "pl-1"
            return [
                {
                    "source": "ncm",
                    "sid": "88001",
                    "name": "Horizon Dreamer",
                    "artist": "测试",
                    "duration": "04:01",
                    "dtMs": 241000,
                }
            ]

        async def playlist_detail(self, _pid: str) -> dict[str, Any]:
            # 模拟真实 music_hub 的 playlist_detail 不含曲目列表
            return {"id": "pl-1", "name": "精选歌单", "desc": "仅简介"}

        async def song_url_best(self, _song: dict[str, Any], preferred: str = "auto") -> dict[str, Any]:
            return {
                "url": "https://example.com/master.flac",
                "quality": "jymaster",
                "qualityLabel": "超清母带",
                "ext": "flac",
                "raw": {"size": 170261522},
            }

    class _RealLikeHub:
        config = types.SimpleNamespace(src_enabled=lambda s: s == "ncm")

        def client_of(self, _src: str) -> Any:
            return _RealLikeNcmClient()

        async def search_songs(self, keyword: str, source: str, limit: int = 10) -> tuple[list[dict[str, Any]], str]:
            assert keyword == "轻快"
            return (
                [
                    {
                        "source": "ncm",
                        "sid": "99001",
                        "name": "Treasure Pleasure",
                        "artist": "GRANRODEO",
                        "duration": "04:49",
                        "dtMs": 289000,
                    }
                ],
                source,
            )

    cfg = MusicCompanionConfig.from_mapping({})
    sb = MusicSourceBridge(None, cfg, music_hub_service=_RealLikeHub())

    cands = await sb.discover_candidates(
        sources=("ncm",), channels=("daily_recommend", "recommend_playlist"), limit=20
    )
    by_sid = {c.sid: c for c in cands}
    assert set(by_sid.keys()) == {"32705301", "32705302", "32705303", "88001"}
    assert by_sid["32705301"].duration_ms == 250000
    assert by_sid["32705302"].duration_ms == 225000
    assert by_sid["32705303"].duration_ms == 0
    assert by_sid["88001"].discovery_channel == "recommend_playlist"

    kw_cands = await sb.discover_candidates(keyword="轻快", sources=("ncm",), limit=10)
    assert len(kw_cands) == 1
    assert kw_cands[0].name == "Treasure Pleasure"

    stream = await sb.resolve_stream(by_sid["32705301"], preferred_quality="jymaster")
    assert stream is not None
    assert stream.size_bytes == 170261522
    assert stream.quality_label == "超清母带"


@pytest.mark.asyncio
async def test_foreground_tool_no_duplicate_text_and_pc_governance_no_ooc_fallback(tmp_path: Path) -> None:
    """回归：前台刷歌不抢发推荐语、不触发下载；PC 治理拒绝时不降级发 standalone OOC 气泡。"""
    sent_msgs: list[tuple[str, Any]] = []
    pc_contacts: list[dict[str, Any]] = []
    w2_calls: list[Any] = []
    resolve_called = {"count": 0}

    class _FakeNcm:
        async def daily_recommend(self) -> list[dict[str, Any]]:
            return [
                {
                    "source": "ncm",
                    "sid": "187215",
                    "name": "难念的经",
                    "artist": "周华健",
                    "duration": "04:47",
                    "dtMs": 287000,
                }
            ]

        async def song_url_best(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            resolve_called["count"] += 1
            return {"url": "https://example.com/a.flac", "ext": "flac"}

    class _FakeHub:
        config = types.SimpleNamespace(src_enabled=lambda s: s == "ncm")

        def client_of(self, _src: str) -> Any:
            return _FakeNcm()

    class _DeniedProactive:
        def is_authorized(self, _ctx: Any) -> bool:
            return False

        async def submit_external_share(self, **kw: Any) -> dict[str, Any]:
            pc_contacts.append(kw)
            return {"accepted": False, "reason": "proactive_denied"}

    class _FakeApp:
        proactive = _DeniedProactive()
        memory_push = types.SimpleNamespace(push=lambda rec: w2_calls.append(rec) or "mem-1")
        role_life = types.SimpleNamespace(add_activity=lambda _a: True)

        def role_state_snapshot(self, _ctx: Any) -> dict[str, bool]:
            return {"sleeping": False, "busy": False, "dnd": False, "share_cooldown": False}

    class _FakePcApi:
        def list_target_user_ids(self) -> list[str]:
            return ["10001"]

        def mobile_target_context(self, uid: str) -> tuple[Any, Any, Any]:
            scope = types.SimpleNamespace(platform="aiocqhttp", native_scope_id=uid)
            tctx = types.SimpleNamespace(scope=scope, role_binding=None)
            return None, _FakeApp(), tctx

    class _FakeCtx:
        async def send_message(self, umo: str, chain: Any) -> bool:
            sent_msgs.append((umo, chain))
            return True

    store = MusicCompanionStore(tmp_path / "fg.db")
    await store.initialize()
    try:
        cfg = MusicCompanionConfig.from_mapping(
            {
                "delivery": {"share_carrier_mode": "message_only", "include_url_in_text": True},
                "companion": {"companion_mode": "auto", "role_gate_mode": "auto"},
            }
        )
        sb = MusicSourceBridge(_FakeCtx(), cfg, music_hub_service=_FakeHub())
        dlv = MusicCarrierDeliverer(_FakeCtx(), cfg, sb, tmp_path / "dl", allow_private_hosts=True)
        bridge = MusicCompanionBridge(_FakeCtx(), cfg, store, pc_api_override=_FakePcApi())
        gate = MusicRoleGate(cfg, bridge)
        orch = MusicProactiveOrchestrator(
            context=_FakeCtx(),
            config=cfg,
            store=store,
            source_bridge=sb,
            deliverer=dlv,
            companion_bridge=bridge,
            role_gate=gate,
        )

        # 1) 前台工具触发 + message_only -> 绝不抢发多余气泡、绝不下载、默认跳过重复写入长期记忆
        r_fg = await orch.run_once(
            bypass_browse_gate=True,
            ignore_foreground_busy=True,
            reply_in_foreground=True,
            target_umos_override=["aiocqhttp:FriendMessage:10001"],
            user_id="10001",
        )
        tool_out = r_fg.to_tool_dict()
        assert tool_out["ok"] is True
        assert tool_out["reply_in_foreground"] is True
        assert tool_out["song"]["url"] == "https://music.163.com/song?id=187215"
        assert sent_msgs == []
        assert pc_contacts == []
        assert resolve_called["count"] == 0
        assert w2_calls == []
        assert r_fg.memory_result is not None and r_fg.memory_result.w3_recorded is True

        # 2) 后台定时推送且 PC 治理拒绝 -> 严格尊重 PC 拒绝，绝不降级发 standalone 小模型气泡！
        r_bg = await orch.run_once(
            is_background=True,
            bypass_browse_gate=True,
            target_umos_override=["aiocqhttp:FriendMessage:10001"],
        )
        assert r_bg.status == "share_not_delivered"
        assert r_bg.text_result is not None
        assert r_bg.text_result.channel == "private_companion"
        assert sent_msgs == []
        await dlv.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_memory_anti_pollution_gates_boundary_and_daily_cap(tmp_path: Path) -> None:
    """回归：对标 VW 防污染护栏——高分门槛、前台免重复、纯客观边界无主观评语、每日上限 2 条。"""
    mc_calls: list[dict[str, Any]] = []

    class _FakeMc:
        async def record_persona_life(self, **kw: Any) -> str:
            mc_calls.append(kw)
            return f"mc-{len(mc_calls)}"

    store = MusicCompanionStore(tmp_path / "mem.db")
    await store.initialize()
    try:
        cfg = MusicCompanionConfig.from_mapping(
            {
                "companion": {
                    "record_memory": True,
                    "record_pc_activity": False,
                    "memory_min_score": 8.5,
                    "skip_memory_in_foreground": True,
                    "daily_memory_write_cap": 2,
                }
            }
        )
        bridge = MusicCompanionBridge(None, cfg, store, mc_bridge_override=_FakeMc())
        s1 = SongCandidate(source="ncm", sid="1001", name="难念的经", artist="周华健", album="生·生活")
        s2 = SongCandidate(source="ncm", sid="1002", name="当年情", artist="张国荣", album="戏魅")
        s3 = SongCandidate(source="ncm", sid="1003", name="海阔天空", artist="Beyond")

        # 1) 低于 8.5 分 -> 拒绝晋升长期记忆
        r_low = await bridge.record_music_activity_and_memory(
            s1, silent=False, score=8.0, taste_reason="不应出现的主观评语"
        )
        assert r_low.ok is False
        assert r_low.status == "below_memory_min_score"
        assert mc_calls == []

        # 2) 前台高分 -> 默认跳过长期记忆避免与主对话重复
        r_fg = await bridge.record_music_activity_and_memory(
            s1, silent=False, score=9.5, taste_reason="不应出现的主观评语", foreground=True
        )
        assert r_fg.ok is False
        assert r_fg.status == "foreground_skipped"
        assert mc_calls == []

        # 3) 后台高分分享 -> 写入纯客观边界记录，绝不含主观评语，权重严格为 0.44
        r_hi1 = await bridge.record_music_activity_and_memory(
            s1,
            silent=False,
            score=9.2,
            taste_reason="能勾住你偏好沧桑共情的耳朵",
            foreground=False,
        )
        assert r_hi1.ok is True
        assert len(mc_calls) == 1
        c1 = mc_calls[0]
        assert "[第三方听歌记录，非角色亲身经历]" in c1["content"]
        assert "勾住你偏好" not in c1["content"]
        assert "third_party_listened" in c1["tags"]
        assert c1["importance"] == 0.44

        # 4) 后台高分静默 -> 写入权重严格为 0.38，达到每日上限 2 条
        r_hi2 = await bridge.record_music_activity_and_memory(
            s2, silent=True, score=8.8, taste_reason="主观评语", foreground=False
        )
        assert r_hi2.ok is True
        assert len(mc_calls) == 2
        assert mc_calls[1]["importance"] == 0.38

        # 5) 当日第 3 首高分 -> 被每日上限 2 条拦截
        r_cap = await bridge.record_music_activity_and_memory(
            s3, silent=False, score=9.8, foreground=False
        )
        assert r_cap.ok is False
        assert r_cap.status == "daily_cap_reached"
        assert len(mc_calls) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_qq_https_to_http_fallback_and_three_source_channels_and_kg_url(tmp_path: Path) -> None:
    """回归：酷狗网页链接、QQ/酷狗日常通道（未登录静默跳过）、QQ 下载 https->http 兜底。"""
    # 1) 酷狗单曲链接
    kg_song = SongCandidate(source="kg", sid="AF31AEBBE9E7FB6D", name="测试歌", artist="歌手")
    assert kg_song.canonical_url() == "https://www.kugou.com/song/#hash=AF31AEBBE9E7FB6D"

    # 2) 三音源日常发现 + 未登录酷狗静默跳过
    kg_daily_called = {"count": 0}

    class _FakeQqCli:
        async def daily_recommend(self) -> list[dict[str, Any]]:
            return [{"source": "qq", "sid": "Q001", "name": "QQ日推", "artist": "A", "dtMs": 200000}]

        async def recommend_playlists(self) -> list[dict[str, Any]]:
            return [{"id": "qpl-1", "name": "QQ精选"}]

        async def songlist_songs(self, pid: str, limit: int = 30) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            assert pid == "qpl-1"
            return {"id": pid}, [{"source": "qq", "sid": "Q002", "name": "QQ歌单曲", "artist": "B", "dtMs": 180000}]

    class _FakeKgCli:
        async def daily_recommend(self) -> list[dict[str, Any]]:
            kg_daily_called["count"] += 1
            return [{"source": "kg", "sid": "K001", "name": "酷狗日推", "artist": "C", "dtMs": 210000}]

        async def personal_fm(self) -> list[dict[str, Any]]:
            return [{"source": "kg", "sid": "K002", "name": "酷狗FM", "artist": "D", "dtMs": 190000}]

    class _MultiHub:
        def __init__(self, logged_cookies: dict[str, str]) -> None:
            self.config = types.SimpleNamespace(
                src_enabled=lambda s: s in ("qq", "kg"),
                src_cookie=lambda s: logged_cookies.get(s, ""),
            )
            self.https_failures: list[tuple[dict[str, Any], str]] = []

        def client_of(self, s: str) -> Any:
            return _FakeQqCli() if s == "qq" else _FakeKgCli()

        def mark_https_failure(self, song_dict: dict[str, Any], url: str) -> None:
            self.https_failures.append((song_dict, url))

    # 酷狗未登录时自动跳过日推，QQ 已登录则正常拉取日推 + 歌单
    hub_partial = _MultiHub({"qq": "uin=123"})
    sb1 = MusicSourceBridge(None, MusicCompanionConfig.from_mapping({}), music_hub_service=hub_partial)
    cands1 = await sb1.discover_candidates(
        sources=("qq", "kg"), channels=("daily_recommend", "recommend_playlist"), limit=20
    )
    assert {c.sid for c in cands1} == {"Q001", "Q002"}
    assert kg_daily_called["count"] == 0

    # 酷狗登录后日推 + 私人 FM 均可发现
    hub_full = _MultiHub({"qq": "uin=123", "kg": "token=abc"})
    sb2 = MusicSourceBridge(None, MusicCompanionConfig.from_mapping({}), music_hub_service=hub_full)
    cands2 = await sb2.discover_candidates(
        sources=("qq", "kg"), channels=("daily_recommend", "personal_fm"), limit=20
    )
    assert {c.sid for c in cands2} == {"Q001", "K001", "K002"}

    # 3) QQ 音乐 HTTPS 下载失败自动切 HTTP 兜底并回写 mark_https_failure
    payload = _make_fake_flac(64 * 1024)
    srv, http_url, _ = _start_range_http_server(payload, support_range=False)
    https_url = "https://" + http_url[len("http://") :]
    try:
        cfg = MusicCompanionConfig.from_mapping({"delivery": {"keep_temp_file_s": 10}})
        sb_qq = MusicSourceBridge(None, cfg, music_hub_service=hub_full)
        dlv = MusicCarrierDeliverer(None, cfg, sb_qq, tmp_path / "qq_dl", allow_private_hosts=True)
        qq_song = SongCandidate(source="qq", sid="0039MnYb0qxYhV", name="晴天", artist="周杰伦")
        stream = ResolvedStream(
            url=https_url, source="qq", quality="128", quality_label="标准 128K", ext="flac"
        )
        dl, _q, paths = await dlv._download_with_oversize_healing(qq_song, stream)
        assert dl is not None
        assert dl.size_bytes == len(payload)
        assert len(hub_full.https_failures) == 1
        assert hub_full.https_failures[0][1] == https_url
        for p in paths:
            p.unlink(missing_ok=True)
        await dlv.close()
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_kugou_music_api_direct_optional_adapter() -> None:
    """回归：可选 KuGouMusicApi 独立直连（/register/dev、日推、搜索、公开新歌兜底与音质 hash 取流）。"""
    seen_paths: list[str] = []
    seen_hashes: list[str] = []

    class _KgHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            pass

        def do_GET(self) -> None:
            from urllib.parse import parse_qs, urlsplit

            parts = urlsplit(self.path)
            qs = parse_qs(parts.query)
            seen_paths.append(parts.path)
            body: dict[str, Any] = {}
            if parts.path == "/register/dev":
                body = {"status": 1, "data": {"dfid": "test_dfid_123"}}
            elif parts.path == "/everyday/recommend":
                body = {
                    "status": 1,
                    "data": {
                        "song_list": [
                            {
                                "hash": "HASH128_A",
                                "SQFileHash": "HASHFLAC_A",
                                "HQFileHash": "HASH320_A",
                                "songname": "红日",
                                "singername": "李克勤",
                                "album_name": "红日",
                                "timelength": 286000,
                            }
                        ]
                    },
                }
            elif parts.path == "/search":
                body = {
                    "status": 1,
                    "data": {
                        "lists": [
                            {
                                "FileHash": "HASH128_B",
                                "SQFileHash": "HASHFLAC_B",
                                "SongName": "海阔天空",
                                "SingerName": "Beyond",
                                "AlbumName": "乐与怒",
                                "Duration": 326000,
                            }
                        ]
                    },
                }
            elif parts.path == "/top/song":
                body = {
                    "status": 1,
                    "data": [
                        {
                            "hash": "HASH128_PUB",
                            "FileName": "周深 - 公开新歌",
                            "timelength": 210000,
                        }
                    ],
                }
            elif parts.path == "/song/url":
                seen_hashes.append((qs.get("hash") or [""])[0])
                body = {
                    "status": 1,
                    "url": ["https://example.com/kg_lossless.flac"],
                    "extName": "flac",
                    "fileSize": 32_000_000,
                }
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _KgHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1) 已配登录 Cookie 的 kg_direct：日推 + 搜索 + 按 flac 选 SQFileHash 解析直链
        cfg = MusicCompanionConfig.from_mapping(
            {
                "discovery": {
                    "music_backend": "kg_direct",
                    "kg_direct_api_base": base,
                    "kg_direct_cookie": "token=abc; userid=123",
                    "enabled_sources": ["kg"],
                }
            }
        )
        sb = MusicSourceBridge(None, cfg)
        assert sb.active_backend_name() == "kg_direct"

        daily = await sb.discover_candidates(sources=("kg",), channels=("daily_recommend",), limit=5)
        assert len(daily) == 1
        assert daily[0].name == "红日"
        assert daily[0].artist == "李克勤"
        assert daily[0].canonical_url() == "https://www.kugou.com/song/#hash=HASH128_A"

        searched = await sb.discover_candidates(keyword="Beyond", sources=("kg",), limit=5)
        assert len(searched) == 1
        assert searched[0].name == "海阔天空"

        stream = await sb.resolve_stream(daily[0], preferred_quality="lossless")
        assert stream is not None
        assert stream.quality == "flac"
        assert stream.ext == "flac"
        assert stream.size_bytes == 32_000_000
        assert seen_hashes == ["HASHFLAC_A"]
        # /register/dev 应被 dfid 缓存复用，仅调用 1 次
        assert seen_paths.count("/register/dev") == 1

        # 2) 未配 Cookie 时自动回退公开新歌榜 /top/song
        cfg_anon = MusicCompanionConfig.from_mapping(
            {
                "discovery": {
                    "music_backend": "kg_direct",
                    "kg_direct_api_base": base,
                    "kg_direct_cookie": "",
                    "enabled_sources": ["kg"],
                }
            }
        )
        sb_anon = MusicSourceBridge(None, cfg_anon)
        pub = await sb_anon.discover_candidates(sources=("kg",), channels=("daily_recommend",), limit=5)
        assert len(pub) == 1
        assert pub[0].name == "公开新歌"
        assert pub[0].artist == "周深"
    finally:
        srv.shutdown()
