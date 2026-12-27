"""多载体弹性音频投递器：无加密母带大文件直传、语音条、音乐卡片与超限自愈。

核心防坑设计：
1. 超过 base64_inline_max_mb（默认 18MB）的音频绝不转 base64 撑爆内存，
   自动走本地绝对路径 file:// 调 OneBot upload_private_file / upload_group_file 或 Comp.File；
2. 独立大文件上传超时（file_upload_timeout_s，默认 180s），不会被 60s 默认超时掐断；
3. 支持 max_file_mb 与 oversize_strategy（downgrade_quality / transcode / fallback_card_link / force_send），
   即使 100MB+ 母带触碰平台上限也能优雅自愈，绝不直接抛文件大小报错；
4. 临时文件在所有上传 await 完成后才开始 keep_temp_file_s 延迟清理倒计时。
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import SOURCE_LABELS, TAG
from .config import MusicCompanionConfig, is_unlimited_cap
from .downloader import (
    DownloadResult,
    download_audio_multithread,
    sanitize_filename,
    transcode_audio,
)
from .source_bridge import MusicSourceBridge, ResolvedStream, next_lower_qualities
from .store import SongCandidate

logger = logging.getLogger(TAG)

_NATIVE_CARD_TYPE = {"qq": "qq", "kg": "kugou", "ncm": "163"}


@dataclass(slots=True)
class CarrierDeliveryResult:
    """载体投递结果。"""

    ok: bool
    delivered_carriers: list[str] = field(default_factory=list)
    quality_used: str = ""
    file_size_bytes: int = 0
    reason: str = ""
    fallback_text: str = ""


class MusicCarrierDeliverer:
    """按用户配置的载体模式与大文件策略，将歌曲投递至指定会话 UMO。"""

    def __init__(
        self,
        context: Any,
        config: MusicCompanionConfig,
        source_bridge: MusicSourceBridge,
        temp_dir: Path,
        *,
        allow_private_hosts: bool = False,
    ) -> None:
        self._context = context
        self.config = config
        self._source_bridge = source_bridge
        self._temp_dir = temp_dir
        self._allow_private_hosts = allow_private_hosts
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    def _schedule_delayed_cleanup(self, *paths: Path | None) -> None:
        keep_s = max(10, int(self.config.keep_temp_file_s))
        valid = [p for p in paths if p is not None]
        if not valid:
            return

        async def _cleaner() -> None:
            try:
                await asyncio.sleep(float(keep_s))
            except asyncio.CancelledError:
                pass
            for p in valid:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            task = asyncio.create_task(_cleaner())
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)
        except RuntimeError:
            for p in valid:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    async def close(self) -> None:
        for task in list(self._cleanup_tasks):
            task.cancel()
        if self._cleanup_tasks:
            await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
        self._cleanup_tasks.clear()

    def _resolve_onebot_bot_and_target(self, umo: str) -> tuple[Any | None, str, str]:
        """从 AstrBot context 与 UMO 解析 OneBot bot 实例与目标类型/ID。

        返回 ``(bot, kind["private"|"group"|""], target_id)``。
        """
        parts = umo.split(":")
        if len(parts) < 3 or self._context is None:
            return None, "", ""
        plat_id, msg_type, target_id = parts[0], parts[1], parts[-1]
        kind = "group" if "group" in msg_type.lower() else "private"
        getter = getattr(self._context, "get_platform_inst", None)
        if not callable(getter):
            return None, "", ""
        try:
            inst = getter(plat_id)
        except Exception:
            inst = None
        if inst is None:
            return None, "", ""
        bot = getattr(inst, "bot", None)
        if bot is None and callable(getattr(inst, "get_client", None)):
            try:
                bot = inst.get_client()
            except Exception:
                bot = None
        if bot is None or not callable(getattr(bot, "call_action", None)):
            return None, "", ""
        return bot, kind, target_id

    async def _send_native_card(self, umo: str, song: SongCandidate) -> bool:
        """发送 OneBot 原生音乐卡片（不支持时返回 False 供瀑布降级）。"""
        bot, kind, target_id = self._resolve_onebot_bot_and_target(umo)
        card_type = _NATIVE_CARD_TYPE.get(song.source)
        if bot is None or not card_type:
            return False
        native_id = (song.sid2 or song.sid) if song.source == "qq" else (song.sid or song.sid2)
        if not native_id:
            return False
        action = "send_group_msg" if kind == "group" else "send_private_msg"
        target_kw = {"group_id": target_id} if kind == "group" else {"user_id": target_id}
        try:
            await asyncio.wait_for(
                bot.call_action(
                    action,
                    message=[{"type": "music", "data": {"type": card_type, "id": str(native_id)}}],
                    **target_kw,
                ),
                timeout=min(60.0, float(self.config.file_upload_timeout_s)),
            )
            return True
        except Exception as exc:
            logger.debug("%s 原生音乐卡片发送失败（降级）：%s", TAG, exc)
            return False

    async def _send_file_to_umo(self, umo: str, path: Path, display_name: str) -> bool:
        """大文件安全发送：超过 base64 阈值绝不读入内存，直接走磁盘路径上传。"""
        abs_path = str(path.resolve())
        size_bytes = path.stat().st_size
        b64_limit = max(0, int(self.config.base64_inline_max_mb)) * 1024 * 1024
        upload_timeout = float(self.config.file_upload_timeout_s)

        # 1. OneBot 优先使用原生 upload_private_file / upload_group_file（大文件母带最稳！）
        bot, kind, target_id = self._resolve_onebot_bot_and_target(umo)
        if bot is not None and target_id:
            if size_bytes > b64_limit or b64_limit == 0:
                upload_action = "upload_group_file" if kind == "group" else "upload_private_file"
                target_kw = {"group_id": target_id} if kind == "group" else {"user_id": target_id}
                try:
                    await asyncio.wait_for(
                        bot.call_action(
                            upload_action,
                            file=abs_path,
                            name=display_name,
                            **target_kw,
                        ),
                        timeout=upload_timeout,
                    )
                    return True
                except Exception as exc:
                    logger.warning(
                        "%s OneBot %s 大文件直传失败（%.1fMB），尝试组件通道：%s",
                        TAG,
                        upload_action,
                        size_bytes / (1024 * 1024),
                        exc,
                    )
            else:
                # 体积在阈值内时可走 base64 内联（兼容跨容器协议端）
                try:
                    b64 = await asyncio.to_thread(
                        lambda: base64.b64encode(path.read_bytes()).decode("ascii")
                    )
                    msg_action = "send_group_msg" if kind == "group" else "send_private_msg"
                    target_kw = {"group_id": target_id} if kind == "group" else {"user_id": target_id}
                    await asyncio.wait_for(
                        bot.call_action(
                            msg_action,
                            message=[{"type": "file", "data": {"file": f"base64://{b64}", "name": display_name}}],
                            **target_kw,
                        ),
                        timeout=upload_timeout,
                    )
                    return True
                except Exception as exc:
                    logger.debug("%s OneBot base64 文件发送失败，转组件通道：%s", TAG, exc)

        # 2. 通用 AstrBot MessageChain File 通道（适配全部平台）
        send_fn = getattr(self._context, "send_message", None)
        if not callable(send_fn):
            return False
        try:
            import astrbot.api.message_components as Comp
            from astrbot.api.event import MessageChain

            chain = MessageChain(chain=[Comp.File(name=display_name, file=abs_path)])
        except ImportError:
            chain = {"type": "file", "name": display_name, "file": abs_path}

        try:
            sent = await asyncio.wait_for(send_fn(umo, chain), timeout=upload_timeout)
            return sent is not False
        except Exception as exc:
            logger.warning("%s 通用文件组件发送失败（%.1fMB）：%s", TAG, size_bytes / (1024 * 1024), exc)
            return False

    async def _send_voice_to_umo(self, umo: str, path: Path) -> bool:
        """发送语音条（超大母带先自动压缩为紧凑 MP3 防协议端拒收）。"""
        abs_path = str(path.resolve())
        upload_timeout = float(self.config.file_upload_timeout_s)
        send_fn = getattr(self._context, "send_message", None)
        if not callable(send_fn):
            return False
        try:
            import astrbot.api.message_components as Comp
            from astrbot.api.event import MessageChain

            chain = MessageChain(chain=[Comp.Record.fromFileSystem(abs_path)])
        except ImportError:
            chain = {"type": "record", "file": abs_path}
        try:
            sent = await asyncio.wait_for(send_fn(umo, chain), timeout=upload_timeout)
            return sent is not False
        except Exception as exc:
            logger.debug("%s 语音条发送失败：%s", TAG, exc)
            return False

    async def _send_text_to_umo(self, umo: str, text: str) -> bool:
        send_fn = getattr(self._context, "send_message", None)
        if not callable(send_fn):
            return False
        try:
            from astrbot.api.event import MessageChain

            chain = MessageChain().message(text)
        except ImportError:
            chain = {"type": "text", "text": text}
        try:
            sent = await asyncio.wait_for(send_fn(umo, chain), timeout=60.0)
            return sent is not False
        except Exception as exc:
            logger.warning("%s 文本发送失败：%s", TAG, exc)
            return False

    async def _download_with_oversize_healing(
        self,
        song: SongCandidate,
        initial_stream: ResolvedStream,
    ) -> tuple[DownloadResult | None, str, list[Path]]:
        """下载音频并按 max_file_mb + oversize_strategy 自动完成超限自愈。

        返回 ``(最终可发 DownloadResult 或 None, 实际音质标签, 所有待清理临时文件路径)``。
        """
        all_paths: list[Path] = []
        max_bytes = (
            -1
            if is_unlimited_cap(self.config.max_file_mb)
            else max(1, int(self.config.max_file_mb)) * 1024 * 1024
        )
        strategy = self.config.oversize_strategy
        current_stream: ResolvedStream | None = initial_stream
        lower_queue = list(next_lower_qualities(song.source, initial_stream.quality))

        while current_stream is not None:
            # 预判已知流体积是否超限：如果 strategy=downgrade_quality 且已知体积超限，直接跳下一档省流量！
            if (
                max_bytes > 0
                and current_stream.size_bytes > max_bytes
                and strategy == "downgrade_quality"
                and lower_queue
            ):
                next_q = lower_queue.pop(0)
                logger.info(
                    "%s %s (%s) 预估 %.1fMB > 上限 %dMB，自动降档重试 %s",
                    TAG,
                    song.name,
                    current_stream.quality,
                    current_stream.size_bytes / (1024 * 1024),
                    self.config.max_file_mb,
                    next_q,
                )
                current_stream = await self._source_bridge.resolve_stream(
                    song, preferred_quality=next_q
                )
                continue

            if (
                max_bytes > 0
                and current_stream.size_bytes > max_bytes
                and strategy == "fallback_card_link"
            ):
                return None, current_stream.quality_label or current_stream.quality, all_paths

            async def _dl_once(target_url: str) -> DownloadResult:
                return await download_audio_multithread(
                    target_url,
                    self._temp_dir,
                    filename_stem=f"{song.source}_{song.sid}",
                    preferred_ext=current_stream.ext,
                    referer=current_stream.referer,
                    threads=self.config.download_threads,
                    chunk_mb=self.config.download_chunk_mb,
                    timeout_s=self.config.download_timeout_s,
                    verify_magic=self.config.verify_unencrypted_magic,
                    allow_private_hosts=self._allow_private_hosts,
                )

            try:
                dl = await _dl_once(current_stream.url)
                all_paths.append(dl.path)
            except Exception as exc:
                # QQ 音乐部分 CDN 节点 HTTPS 证书与 IP 不匹配或 404，自动回写标记并切 HTTP 重试
                if song.source == "qq" and current_stream.url.lower().startswith("https://"):
                    self._source_bridge.mark_https_failure(song, current_stream.url)
                    http_url = "http://" + current_stream.url[8:]
                    try:
                        logger.info(
                            "%s QQ 音源 %s HTTPS 下载失败（%s），自动切 HTTP 兜底重试",
                            TAG,
                            song.name,
                            type(exc).__name__,
                        )
                        dl = await _dl_once(http_url)
                        all_paths.append(dl.path)
                    except Exception as exc2:
                        logger.warning(
                            "%s QQ 音源 %s HTTP 兜底下载仍失败：%s", TAG, song.name, exc2
                        )
                        dl = None
                else:
                    dl = None
                    logger.warning(
                        "%s 下载 %s (%s) 失败：%s", TAG, song.name, current_stream.quality, exc
                    )
                if dl is None:
                    if lower_queue:
                        next_q = lower_queue.pop(0)
                        current_stream = await self._source_bridge.resolve_stream(
                            song, preferred_quality=next_q
                        )
                        continue
                    return None, current_stream.quality_label or current_stream.quality, all_paths

            # 实际落盘体积达标，或配置不限制 / 强制发送
            if max_bytes <= 0 or dl.size_bytes <= max_bytes or strategy == "force_send":
                return dl, current_stream.quality_label or current_stream.quality, all_paths

            # 实际体积超限，按策略自愈
            if strategy == "downgrade_quality" and lower_queue:
                next_q = lower_queue.pop(0)
                logger.info(
                    "%s %s 实测 %.1fMB > 上限 %dMB，自动降档至 %s",
                    TAG,
                    song.name,
                    dl.size_bytes / (1024 * 1024),
                    self.config.max_file_mb,
                    next_q,
                )
                current_stream = await self._source_bridge.resolve_stream(
                    song, preferred_quality=next_q
                )
                continue

            if strategy == "transcode":
                transcoded = await transcode_audio(
                    dl.path,
                    target_format=self.config.transcode_format,
                    timeout_s=self.config.download_timeout_s,
                )
                if transcoded is not None:
                    all_paths.append(transcoded)
                    new_size = transcoded.stat().st_size
                    if new_size <= max_bytes:
                        return (
                            DownloadResult(
                                path=transcoded,
                                size_bytes=new_size,
                                detected_ext=transcoded.suffix.lstrip(".").lower(),
                                used_multithread=dl.used_multithread,
                                threads_used=dl.threads_used,
                                elapsed_s=dl.elapsed_s,
                            ),
                            f"{self.config.transcode_format}",
                            all_paths,
                        )
                return None, current_stream.quality_label or current_stream.quality, all_paths

            # fallback_card_link 或已降到最低档仍超限
            return None, current_stream.quality_label or current_stream.quality, all_paths

        return None, "", all_paths

    def format_link_fallback(self, song: SongCandidate, *, quality_label: str = "") -> str:
        src_cn = SOURCE_LABELS.get(song.source, song.source)
        q_part = f" · {quality_label}" if quality_label else ""
        url = song.canonical_url()
        lines = [f"♪ 《{song.name}》- {song.artist}（{src_cn}{q_part}）"]
        if url:
            lines.append(url)
        return "\n".join(lines)

    async def deliver_carrier(
        self,
        umo: str,
        song: SongCandidate,
        *,
        carrier_mode: str | None = None,
        send_link_fallback_if_needed: bool = True,
    ) -> CarrierDeliveryResult:
        """执行可配载体投递，确保不会因为大文件直接报错中断。"""
        mode = (carrier_mode or self.config.share_carrier_mode).strip().lower()
        if mode in ("off", "message_only"):
            return CarrierDeliveryResult(ok=True, delivered_carriers=[], reason=mode)

        delivered: list[str] = []
        cleanup_paths: list[Path] = []
        quality_used = ""
        file_size = 0

        try:
            # 1. 纯卡片模式或双发模式先发原生卡
            if mode in ("card_only", "file_and_card"):
                if await self._send_native_card(umo, song):
                    delivered.append("card")
                if mode == "card_only":
                    if delivered:
                        return CarrierDeliveryResult(ok=True, delivered_carriers=delivered, reason="card_sent")
                    if send_link_fallback_if_needed:
                        fb = self.format_link_fallback(song)
                        if await self._send_text_to_umo(umo, fb):
                            return CarrierDeliveryResult(
                                ok=True,
                                delivered_carriers=["link_fallback"],
                                reason="card_failed_link_fallback",
                                fallback_text=fb,
                            )
                    return CarrierDeliveryResult(ok=False, reason="card_failed")

            # 2. 需要音频文件的载体模式（file_only / voice_only / file_and_card / smart_*）
            need_file = mode in ("file_only", "file_and_card", "smart_file_card_link")
            need_voice = mode in ("voice_only", "smart_voice_card_link")
            if need_file or need_voice:
                stream = await self._source_bridge.resolve_stream(song)
                if stream is not None:
                    dl, quality_used, paths = await self._download_with_oversize_healing(song, stream)
                    cleanup_paths.extend(paths)
                    if dl is not None:
                        file_size = dl.size_bytes
                        if need_file:
                            display = sanitize_filename(song.artist, song.name, dl.detected_ext)
                            if await self._send_file_to_umo(umo, dl.path, display):
                                delivered.append("file")
                            elif self.config.oversize_strategy == "downgrade_quality":
                                # 协议端真实拒收大文件时：再自动尝试一次降档重拉并发送！
                                lowers = next_lower_qualities(song.source, stream.quality)
                                for q in lowers:
                                    s2 = await self._source_bridge.resolve_stream(song, preferred_quality=q)
                                    if s2 is None:
                                        continue
                                    dl2, q2, p2 = await self._download_with_oversize_healing(song, s2)
                                    cleanup_paths.extend(p2)
                                    if dl2 is not None:
                                        d2 = sanitize_filename(song.artist, song.name, dl2.detected_ext)
                                        if await self._send_file_to_umo(umo, dl2.path, d2):
                                            delivered.append("file_downgraded")
                                            quality_used = q2
                                            file_size = dl2.size_bytes
                                            break
                        elif need_voice:
                            voice_src = dl.path
                            # 语音条遇到超大母带自动压缩一份紧凑 MP3，防语音长度/大小拒收
                            if dl.size_bytes > 5 * 1024 * 1024:
                                compact = await transcode_audio(
                                    dl.path, target_format="mp3_192", timeout_s=self.config.download_timeout_s
                                )
                                if compact is not None:
                                    cleanup_paths.append(compact)
                                    voice_src = compact
                            if await self._send_voice_to_umo(umo, voice_src):
                                delivered.append("voice")

            # 3. smart_* 瀑布降级：文件/语音未送达时依次尝试原生卡片 → 干净链接
            if not delivered and mode in ("smart_file_card_link", "smart_voice_card_link"):
                if await self._send_native_card(umo, song):
                    delivered.append("card_fallback")

            if not delivered and send_link_fallback_if_needed:
                fb = self.format_link_fallback(song, quality_label=quality_used)
                if await self._send_text_to_umo(umo, fb):
                    delivered.append("link_fallback")
                    return CarrierDeliveryResult(
                        ok=True,
                        delivered_carriers=delivered,
                        quality_used=quality_used,
                        file_size_bytes=file_size,
                        reason="carrier_fallback_to_link",
                        fallback_text=fb,
                    )

            return CarrierDeliveryResult(
                ok=bool(delivered),
                delivered_carriers=delivered,
                quality_used=quality_used,
                file_size_bytes=file_size,
                reason="+".join(delivered) if delivered else "all_carriers_failed",
            )
        finally:
            if cleanup_paths:
                self._schedule_delayed_cleanup(*cleanup_paths)
