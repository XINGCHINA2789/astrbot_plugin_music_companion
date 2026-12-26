"""多线程 HTTP Range 分片下载器、无加密魔数校验与可选 ffmpeg 转码。

专为 80~120MB 超清母带（jymaster / master / flac）音频设计：
- 先探测 Accept-Ranges 与 Content-Length，支持 Range 时并发多片下载并校验总字节数；
- 上游不支持 Range 时自动平滑回退为流式单连接下载；
- 校验音频文件头魔数，阻断加密壳（.ncm / .qmc / .mgg / .kgm）或错误 HTML 页面；
- 内置 SSRF 内网地址拦截与可选异步 ffmpeg 压缩转码。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import TAG

logger = logging.getLogger(TAG)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_SAFE_STEM_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)

# 已知加密音乐壳魔数头（检测到立即拒发，避免发给用户无法播放的加密文件）
_ENCRYPTED_SHELL_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"CTENFDAM", "ncm_encrypted"),
    (b"\x7c\xd5\x32\xeb", "kgm_encrypted"),
    (b"\x05\x28\xbc\x96", "vpr_encrypted"),
)

# 已知错误页前缀（CDN 鉴权过期或风控拦截时常见）
_ERROR_PAGE_PREFIXES: tuple[bytes, ...] = (
    b"<!doctype",
    b"<html",
    b"<?xml",
    b'{"code"',
    b'{"msg"',
)


@dataclass(slots=True)
class DownloadResult:
    """下载完成后的本地音频产物描述。"""

    path: Path
    size_bytes: int
    detected_ext: str
    used_multithread: bool
    threads_used: int
    elapsed_s: float


def sanitize_filename(artist: str, title: str, ext: str) -> str:
    """生成跨平台安全且可读的歌曲文件名。"""
    raw_stem = f"{artist} - {title}".strip(" -") or "music_track"
    stem = _SAFE_STEM_RE.sub("_", raw_stem).strip(". ")[:96] or "music_track"
    if stem.upper() in _WIN_RESERVED:
        stem = f"track_{stem}"
    clean_ext = ext.lstrip(".").lower() or "mp3"
    return f"{stem}.{clean_ext}"


def detect_unencrypted_audio_magic(header: bytes) -> tuple[bool, str]:
    """检查前 64 字节魔数头，判断是否为真·无加密可播放音频。

    返回 ``(is_valid_unencrypted, detected_ext_or_reason)``。
    """
    if len(header) < 12:
        return False, "file_too_small"
    low = header[:32].lstrip().lower()
    for err_prefix in _ERROR_PAGE_PREFIXES:
        if low.startswith(err_prefix):
            return False, "html_or_json_error_page"
    for enc_prefix, label in _ENCRYPTED_SHELL_PREFIXES:
        if header.startswith(enc_prefix):
            return False, label

    if header.startswith(b"fLaC"):
        return True, "flac"
    if header.startswith(b"ID3"):
        return True, "mp3"
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        # MPEG Audio Frame Sync（MP3 或 ADTS AAC）
        layer = (header[1] >> 1) & 0x03
        return True, ("aac" if layer == 0 else "mp3")
    if header[4:8] == b"ftyp":
        return True, "m4a"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return True, "wav"
    if header.startswith(b"OggS"):
        return True, "ogg"
    if header.startswith(b"#!AMR"):
        return True, "amr"
    if header.startswith(b"#!SILK") or header[1:7] == b"#!SILK":
        return True, "silk"
    return False, "unknown_or_encrypted_magic"


def verify_audio_file_magic(path: Path) -> tuple[bool, str]:
    """读取文件头并校验无加密音频魔数。"""
    try:
        with path.open("rb") as f:
            head = f.read(64)
        return detect_unencrypted_audio_magic(head)
    except OSError as exc:
        return False, f"io_error:{exc}"


async def _is_private_or_loopback_host(host: str) -> bool:
    """异步 DNS 解析并检查目标主机是否为内网或回环地址（不阻塞事件循环）。"""
    h = (host or "").strip().lower()
    if not h:
        return True
    if h in ("localhost", "ip6-localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except ValueError:
        pass
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(h, None)
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return True
    except OSError:
        return False
    return False


async def download_audio_multithread(
    url: str,
    dest_dir: Path,
    *,
    filename_stem: str = "track",
    preferred_ext: str = "",
    referer: str = "",
    threads: int = 8,
    chunk_mb: int = 4,
    timeout_s: int = 180,
    verify_magic: bool = True,
    allow_private_hosts: bool = False,
) -> DownloadResult:
    """下载音频到本地临时目录；支持 HTTP Range 时自动启用多线程并发分片下载。"""
    started = time.monotonic()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"不支持的下载协议：{parsed.scheme}")
    if not allow_private_hosts and await _is_private_or_loopback_host(parsed.hostname or ""):
        raise ValueError("拒绝访问内网或回环地址（SSRF 防护）")

    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
    headers = {"User-Agent": _DEFAULT_UA}
    if referer:
        headers["Referer"] = referer

    eff_threads = max(1, min(16, int(threads)))
    chunk_bytes = max(1, int(chunk_mb)) * 1024 * 1024

    timeout = httpx.Timeout(connect=15.0, read=float(timeout_s), write=30.0, pool=15.0)
    tmp_path = dest_dir / f".dl_{int(time.time() * 1000)}_{os.getpid()}.part"

    used_mt = False
    threads_used = 1
    total_size = 0
    accept_ranges = False

    async with httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        follow_redirects=True,
        max_redirects=5,
    ) as client:
        # 1. 探测目标总大小与 Range 能力
        try:
            head_resp = await client.head(url)
            if head_resp.status_code < 400:
                if not allow_private_hosts and await _is_private_or_loopback_host(
                    head_resp.url.host or ""
                ):
                    raise ValueError("重定向目标命中内网地址（SSRF 防护）")
                cl = head_resp.headers.get("content-length")
                if cl and cl.isdigit():
                    total_size = int(cl)
                ar = str(head_resp.headers.get("accept-ranges") or "").lower()
                accept_ranges = "bytes" in ar
        except ValueError:
            raise
        except Exception:
            total_size = 0
            accept_ranges = False

        # 部分 CDN 禁止 HEAD 或不回 Accept-Ranges：发 1 字节 Range 探测
        if (not accept_ranges or total_size <= 0) and eff_threads > 1:
            try:
                probe = await client.get(url, headers={"Range": "bytes=0-0"})
                if probe.status_code == 206:
                    cr = str(probe.headers.get("content-range") or "")
                    if "/" in cr:
                        tail = cr.rsplit("/", 1)[-1].strip()
                        if tail.isdigit():
                            total_size = int(tail)
                            accept_ranges = True
            except Exception:
                pass

        # 2. 决定多线程分片 vs 单流下载
        if eff_threads > 1 and accept_ranges and total_size >= max(512 * 1024, chunk_bytes):
            used_mt = True
            # 动态按块大小切分任务区间
            num_chunks = max(eff_threads, (total_size + chunk_bytes - 1) // chunk_bytes)
            step = (total_size + num_chunks - 1) // num_chunks
            ranges: list[tuple[int, int, int]] = []
            idx = 0
            pos = 0
            while pos < total_size:
                end = min(total_size - 1, pos + step - 1)
                ranges.append((idx, pos, end))
                idx += 1
                pos = end + 1
            threads_used = min(eff_threads, len(ranges))

            # 预分配输出文件
            def _preallocate() -> None:
                with tmp_path.open("wb") as f:
                    f.truncate(total_size)

            await asyncio.to_thread(_preallocate)
            sem = asyncio.Semaphore(threads_used)
            write_lock = asyncio.Lock()

            async def _fetch_chunk(_idx: int, start: int, end: int) -> None:
                expected = end - start + 1
                last_err: Exception | None = None
                for attempt in range(3):
                    try:
                        async with sem:
                            async with client.stream(
                                "GET", url, headers={"Range": f"bytes={start}-{end}"}
                            ) as resp:
                                if resp.status_code not in (200, 206):
                                    raise RuntimeError(f"分片 HTTP {resp.status_code}")
                                buf = bytearray()
                                async for piece in resp.aiter_bytes(256 * 1024):
                                    buf.extend(piece)
                                if len(buf) != expected:
                                    # 某些服务端忽略 Range 返回整包（200）：截出对应区间
                                    if resp.status_code == 200 and len(buf) >= end + 1:
                                        buf = buf[start : end + 1]
                                    else:
                                        raise RuntimeError(
                                            f"分片字节不匹配：期望 {expected} 实际 {len(buf)}"
                                        )
                                async with write_lock:
                                    await asyncio.to_thread(_write_slice, tmp_path, start, bytes(buf))
                                return
                    except Exception as exc:
                        last_err = exc
                        if attempt < 2:
                            await asyncio.sleep(0.4 * (attempt + 1))
                raise RuntimeError(f"分片 {_idx} 下载失败：{last_err}")

            try:
                await asyncio.wait_for(
                    asyncio.gather(*(_fetch_chunk(i, s, e) for i, s, e in ranges)),
                    timeout=float(timeout_s),
                )
            except BaseException:
                await asyncio.to_thread(_safe_unlink, tmp_path)
                raise
        else:
            # 单流下载回退（按 1MB 缓冲走线程池落盘，不阻塞事件循环）
            try:
                async def _single_stream() -> None:
                    await asyncio.to_thread(_init_empty_file, tmp_path)
                    buf = bytearray()
                    async with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        async for piece in resp.aiter_bytes(256 * 1024):
                            buf.extend(piece)
                            if len(buf) >= 1024 * 1024:
                                chunk = bytes(buf)
                                buf.clear()
                                await asyncio.to_thread(_append_bytes, tmp_path, chunk)
                    if buf:
                        await asyncio.to_thread(_append_bytes, tmp_path, bytes(buf))

                await asyncio.wait_for(_single_stream(), timeout=float(timeout_s))
            except BaseException:
                await asyncio.to_thread(_safe_unlink, tmp_path)
                raise

    actual_size = await asyncio.to_thread(_file_size, tmp_path)
    if actual_size < 256:
        await asyncio.to_thread(_safe_unlink, tmp_path)
        raise RuntimeError(f"下载文件异常过小（{actual_size} B）")
    if total_size > 0 and actual_size != total_size:
        await asyncio.to_thread(_safe_unlink, tmp_path)
        raise RuntimeError(f"下载文件完整性校验失败：期望 {total_size} B 实际 {actual_size} B")

    detected_ext = preferred_ext.lstrip(".").lower() or "mp3"
    if verify_magic:
        ok, magic_info = await asyncio.to_thread(verify_audio_file_magic, tmp_path)
        if not ok:
            await asyncio.to_thread(_safe_unlink, tmp_path)
            raise RuntimeError(f"音频无加密魔数校验未通过：{magic_info}")
        detected_ext = magic_info

    clean_stem = _SAFE_STEM_RE.sub("_", filename_stem).strip(". ")[:64] or "track"
    final_path = dest_dir / f"{clean_stem}_{int(time.time() * 1000)}.{detected_ext}"
    await asyncio.to_thread(tmp_path.replace, final_path)

    return DownloadResult(
        path=final_path,
        size_bytes=actual_size,
        detected_ext=detected_ext,
        used_multithread=used_mt,
        threads_used=threads_used,
        elapsed_s=round(time.monotonic() - started, 2),
    )


def _init_empty_file(path: Path) -> None:
    with path.open("wb"):
        pass


def _append_bytes(path: Path, data: bytes) -> None:
    with path.open("ab") as f:
        f.write(data)


def _file_size(path: Path) -> int:
    return path.stat().st_size


def _write_slice(path: Path, offset: int, data: bytes) -> None:
    with path.open("r+b") as f:
        f.seek(offset)
        f.write(data)


def _safe_unlink(path: Path | str | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


async def transcode_audio(
    src_path: Path,
    *,
    target_format: str = "mp3_320",
    timeout_s: int = 180,
) -> Path | None:
    """使用 ffmpeg 将超大母带音频压制为更紧凑的无加密音频（失败返回 None）。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("%s 未找到 ffmpeg，跳过转码", TAG)
        return None

    fmt = (target_format or "mp3_320").lower()
    if fmt == "flac_16bit":
        out_path = src_path.with_suffix(".16bit.flac")
        cmd = [
            ffmpeg, "-y", "-i", str(src_path),
            "-vn", "-ar", "44100", "-sample_fmt", "s16", "-c:a", "flac",
            str(out_path),
        ]
    elif fmt == "mp3_192":
        out_path = src_path.with_suffix(".192k.mp3")
        cmd = [
            ffmpeg, "-y", "-i", str(src_path),
            "-vn", "-c:a", "libmp3lame", "-b:a", "192k",
            str(out_path),
        ]
    else:
        out_path = src_path.with_suffix(".320k.mp3")
        cmd = [
            ffmpeg, "-y", "-i", str(src_path),
            "-vn", "-c:a", "libmp3lame", "-b:a", "320k",
            str(out_path),
        ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        rc = await asyncio.wait_for(proc.wait(), timeout=float(timeout_s))
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _safe_unlink(out_path)
        return None

    if rc == 0 and out_path.exists() and out_path.stat().st_size > 256:
        return out_path
    _safe_unlink(out_path)
    return None
