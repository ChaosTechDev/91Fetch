"""下载引擎：直链 MP4 走 httpx 断点续传，HLS(m3u8) 自己按分片并发拉取。

历史上这里用 yt-dlp 当搬运引擎，但 yt-dlp 在 ``extractor/unsupported.py``
的 ``KnownPiracyIE`` 里把目标站点域名写进了黑名单，命中即抛
「no longer supported ... piracy」，升级版本也绕不过去。站点解析
（页面里拿直链 / 播放接口拿 m3u8）本来就是这个项目自己做的，yt-dlp
只负责把字节搬到磁盘，所以这里换成两个自包含的小引擎：

- 直链：httpx 流式下载，``Range`` 头从 .part 续传；
- HLS：自己解析 m3u8，分片并发下载、按序落盘，sidecar 文件记进度，
  中断后跳过已落盘的分片；收口的 TS→MP4 转封装仍由 finalize_media 做。

进度回调保持 yt-dlp 的字典形状（status/downloaded_bytes/total_bytes/
total_bytes_estimate/speed），web 和 cli 两层不用改。
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from functools import lru_cache
from urllib.parse import urljoin, urlparse
import json
import logging
from collections.abc import Callable
import re
import shutil
import struct
import subprocess
import threading
import time

import httpx

from .http import default_headers, load_cookies, system_proxy
from .models import VideoItem


log = logging.getLogger(__name__)
# 低于该阈值的文件视为 CDN 空响应壳。正常视频即使很短也很少小于 64KB，
# 之前的 256KB 阈值会误杀合法的小体积视频。
MIN_MEDIA_BYTES = 64 * 1024

# MPEG-TS 的包长与同步字节：HLS 分片常见形态，分片文件常被命名成 .jpg/.mp4
TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47

# 流式读取的块长：够小，停滞看门狗（40 秒窗口）才能及时看到字节增长的停顿
CHUNK_SIZE = 64 * 1024

# 直链续传/分片请求的超时：读超时对应原来 yt-dlp 的 socket_timeout=10，
# CDN 卡住时尽快让连接失败，配合上层的停滞看门狗一起用
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=15.0, read=10.0, write=30.0, pool=10.0)

# 分片级别的就地重试次数（对应 yt-dlp 的 fragment_retries=2），
# 超出后抛给上层做「整任务断线重连」
FRAGMENT_RETRIES = 2
FRAGMENT_RETRY_SLEEP = 3.0

# 能认作视频直链的扩展名；认不出来一律按 .mp4 落盘
MEDIA_SUFFIXES = {".mp4", ".m4v", ".mov", ".webm", ".ts", ".mkv"}


@lru_cache(maxsize=1)
def ffmpeg_exe() -> str:
    """找一个可用的 ffmpeg：PATH 里的优先，其次是 imageio-ffmpeg 自带的那个。

    HLS 站点（91pinse 系）拿到的是 m3u8，分片是 MPEG-TS，拼在一起本身
    就是可播的 TS 流；有 ffmpeg 就能无损 remux 成真正的 MP4。
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # 没装或装坏了都按「没有 ffmpeg」处理
        return ""


def is_mpeg_ts_head(head: bytes) -> bool:
    if not head:
        return False
    if head[0] != TS_SYNC_BYTE:
        return False
    if len(head) < TS_PACKET_SIZE * 2 + 1:
        return True
    return head[TS_PACKET_SIZE] == TS_SYNC_BYTE and head[TS_PACKET_SIZE * 2] == TS_SYNC_BYTE


def is_mpeg_ts(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return is_mpeg_ts_head(handle.read(TS_PACKET_SIZE * 3))
    except OSError:
        return False


def finalize_media(path: Path) -> Path:
    """收尾 HLS 产物：``.mp4`` 外壳里其实是 MPEG-TS 时，改回真实格式。

    有 ffmpeg 就 remux 成真 MP4（``-c copy`` 不重编码，几秒完事）；
    没有就只把后缀改成 ``.ts``——内容本来就是 TS，VLC / PotPlayer / mpv 都能直接播，
    总比留下一个播放器打不开的假 MP4、或者被校验逻辑当成坏文件删掉要好。
    """
    if path.suffix.lower() != ".mp4" or not is_mpeg_ts(path):
        return path
    target = path.with_suffix(".ts")
    try:
        path.replace(target)
    except OSError:
        return path
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        log.info("HLS 分片已按原始 MPEG-TS 保存为 %s（装 ffmpeg 可自动转成 MP4）", target.name)
        return target
    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                "-i", str(target),
                "-c", "copy", "-movflags", "+faststart",
                str(path),
            ],
            capture_output=True,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError):
        return target
    if result.returncode == 0 and path.exists() and path.stat().st_size > 0:
        target.unlink(missing_ok=True)
        return path
    return target


def validate_media_file(path: Path) -> tuple[bool, str]:
    try:
        size = path.stat().st_size
        if size < MIN_MEDIA_BYTES:
            return False, f"媒体文件只有 {size} B，疑似 CDN 空响应"
        with path.open("rb") as handle:
            head = handle.read(1024)
        lowered = head.lstrip().lower()
        if lowered.startswith((b"<!doctype", b"<html", b"<?xml")):
            return False, "CDN 返回了 HTML/XML 错误页"
        # HLS 分片拼出来的流是 MPEG-TS，别拿 MP4 的 ftyp 去要求它
        if is_mpeg_ts_head(head):
            return True, ""
        if path.suffix.lower() == ".mp4" and b"ftyp" not in head[:64]:
            return False, "MP4 文件头无效"
        return True, ""
    except OSError as exc:
        return False, f"无法校验媒体文件：{exc}"


def validate_mp4_structure(path: Path) -> tuple[bool, str]:
    """检查 MP4 顶层 box 是否完整，识别「头正常但尾部没下完」的文件。

    只检查封装边界和必需的 moov/mdat，不做完整解码（大文件解码可能要好几分钟）。
    支持 64 位 box 长度和最后一个 mdat 长度为 0（延伸到文件尾）的合法形态。
    """
    try:
        size = path.stat().st_size
        offset = 0
        kinds: list[bytes] = []
        with path.open("rb") as handle:
            while offset + 8 <= size:
                handle.seek(offset)
                head = handle.read(16)
                if len(head) < 8:
                    return False, "MP4 尾部数据不完整"
                declared, kind = struct.unpack(">I4s", head[:8])
                header_size = 8
                if declared == 1:
                    if len(head) < 16:
                        return False, "MP4 的 64 位 box 头不完整"
                    declared = struct.unpack(">Q", head[8:16])[0]
                    header_size = 16
                elif declared == 0:
                    declared = size - offset
                if declared < header_size:
                    return False, f"MP4 box {kind!r} 长度异常"
                if offset + declared > size:
                    return False, "MP4 尾部被截断（box 超出文件末尾）"
                kinds.append(kind)
                offset += declared
        if offset != size:
            return False, "MP4 末尾有无法识别的残字节"
        if b"moov" not in kinds or b"mdat" not in kinds:
            return False, "MP4 缺少 moov/mdat 主结构"
        return True, ""
    except OSError as exc:
        return False, f"无法检查 MP4 结构：{exc}"


def validate_media_integrity(path: Path) -> tuple[bool, str]:
    """成品完整性校验：基础内容检查 + MP4 结构检查，供下载收口和去重使用。"""
    valid, reason = validate_media_file(path)
    if not valid:
        return valid, reason
    if path.suffix.lower() == ".mp4" and not is_mpeg_ts(path):
        return validate_mp4_structure(path)
    return True, ""


class StalledError(RuntimeError):
    """连接被 CDN 掐到几乎不动（典型是几十 B/s 且永不超时）。

    读超时只在完全收不到字节时触发；CDN 把速率压到 100 B/s 时每 20 秒
    仍能收到约 2KB，超时永远不触发，任务会一直挂着。上层看门狗发现后
    主动抛异常中断传输，让上层重新建连并从 .part 续传。
    """


def is_stalled_error(error: BaseException | str) -> bool:
    if isinstance(error, StalledError):
        return True
    return "连接停滞" in str(error)


# CDN 侧主动掐断连接（或读取超时）的常见报错特征。
# 这不是任务失败，重新建连并从 .part 续传即可——实测站点 CDN 每传
# 25~50 MB 就会掐一次连接，重连后还能再跑一段满速。
DROP_MARKERS = (
    "remote protocol error",
    "remoteprotocolerror",
    "connection reset",
    "connection aborted",
    "connection closed",
    "peer closed connection",
    "server disconnected",
    "incomplete read",
    "incompleteread",
    "read timed out",
    "the read operation timed out",
    "unable to download webpage",
)

# 这些异常类型本身就是「连接被掐/连不上」，不用再看消息文本——
# Windows 上 socket 层报错是本地化的（如 WinError 10054 的中文描述），
# 只靠英文特征串会漏判。
DROP_EXCEPTIONS = (
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.ReadTimeout,
    httpx.WriteError,
    httpx.WriteTimeout,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    ConnectionError,
    TimeoutError,
)


def is_drop_error(error: BaseException | str) -> bool:
    if isinstance(error, StalledError):
        return False
    if isinstance(error, DROP_EXCEPTIONS):
        return True
    text = str(error).lower()
    return any(marker in text for marker in DROP_MARKERS)


def _is_abort(error: BaseException) -> bool:
    """进度回调主动抛的中断（暂停/停滞看门狗），不能当普通网络错误重试。"""
    return is_stalled_error(error) or "任务已暂停或删除" in str(error)


def is_hls_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".m3u8")


def media_suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in MEDIA_SUFFIXES else ".mp4"


def find_existing_media(output_dir: Path, item: VideoItem) -> Path | None:
    """按 [viewkey] 标记找这条视频已下载的成品文件。

    文件名里的 ``[identity]`` 是全局唯一定位点：标题改了、folder_mode 换了
    （文件在别的子目录）、甚至状态记录丢了，都能认出来。校验过大小/文件头
    才算数——上次失败的残片不算「已下载」。
    """
    marker = f"[{item.identity}]"
    try:
        candidates = [
            path
            for path in output_dir.rglob("*")
            if path.is_file() and marker in path.name and path.suffix.lower() in MEDIA_SUFFIXES
        ]
    except OSError:
        return None
    # 多个历史副本时认最新的那个
    for path in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        valid, _ = validate_media_integrity(path)
        if valid:
            return path
    return None


class _Progress:
    """按 yt-dlp 进度字典的形状回传，上层（web 看门狗/状态存储）不用改。

    速度用滑动窗口 + EMA 平滑；HLS 分片失败重试时多报的字节用 rollback
    扣回，保证完成时 downloaded_bytes 不超真实落盘量。
    """

    def __init__(self, callback: Callable[[VideoItem, dict], None] | None, item: VideoItem):
        self.callback = callback
        self.item = item
        self.downloaded = 0
        self.total = 0
        self.estimate = 0
        self._speed = 0.0
        self._last_bytes = 0
        self._last_at = time.monotonic()
        self._lock = threading.Lock()

    def add(self, size: int) -> None:
        with self._lock:
            self.downloaded += size
            self._tick()
        self._emit("downloading")

    def rollback(self, size: int) -> None:
        with self._lock:
            self.downloaded = max(0, self.downloaded - size)

    def reset(self, downloaded: int) -> None:
        """续传时把已有字节计入进度：重连后进度条从已下载量继续，不倒退回 0。"""
        with self._lock:
            self.downloaded = downloaded
            self._last_bytes = downloaded
            self._last_at = time.monotonic()
            self._speed = 0.0

    def set_estimate(self, estimate: int) -> None:
        with self._lock:
            self.estimate = estimate

    def finish(self) -> None:
        self._emit("finished")

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_at
        if elapsed < 0.2:
            return
        rate = (self.downloaded - self._last_bytes) / elapsed
        self._speed = rate if not self._speed else self._speed * 0.6 + rate * 0.4
        self._last_bytes = self.downloaded
        self._last_at = now

    def _emit(self, status: str) -> None:
        if not self.callback:
            return
        with self._lock:
            data = {
                "status": status,
                "downloaded_bytes": self.downloaded,
                "total_bytes": self.total or None,
                "total_bytes_estimate": self.estimate or None,
                "speed": self._speed,
            }
        # 回调里可能抛 StalledError / 暂停中断，让它原样向上传播
        self.callback(self.item, data)


class _Throttle:
    """全局限速（字节/秒）：按「已传字节应有耗时」补足睡眠，HLS 分片线程共享。"""

    def __init__(self, rate: int):
        self.rate = rate
        self.bytes = 0
        self.started = time.monotonic()
        self._lock = threading.Lock()

    def consume(self, size: int) -> None:
        if self.rate <= 0:
            return
        with self._lock:
            self.bytes += size
            expected = self.bytes / self.rate
            delay = expected - (time.monotonic() - self.started)
        if delay > 0:
            time.sleep(min(delay, 1.0))


@dataclass(slots=True)
class _Segment:
    url: str
    byterange: tuple[int, int | None] | None  # (长度, 起始偏移)
    key: tuple[str, bytes | None] | None      # (密钥地址, 显式 IV)


def parse_master_variant(playlist: str, base_url: str) -> str | None:
    """master playlist 里挑带宽最高的一路；不是 master 时返回 None。"""
    best_url: str | None = None
    best_bandwidth = -1
    pending_bandwidth: int | None = None
    for raw in playlist.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            match = re.search(r"BANDWIDTH=(\d+)", line)
            pending_bandwidth = int(match.group(1)) if match else 0
        elif line and not line.startswith("#") and pending_bandwidth is not None:
            if pending_bandwidth > best_bandwidth:
                best_bandwidth = pending_bandwidth
                best_url = urljoin(base_url, line)
            pending_bandwidth = None
    return best_url


def _parse_key(line: str) -> tuple[str | None, bytes | None]:
    """解析 #EXT-X-KEY；METHOD=NONE 返回 (None, None)，不支持的加密方式抛错。"""
    attrs = dict(
        (key.strip(), value.strip().strip('"'))
        for key, _, value in (
            field.partition("=") for field in line.split(":", 1)[1].split(",")
        )
    )
    method = attrs.get("METHOD", "NONE").upper()
    if method == "NONE":
        return None, None
    if method != "AES-128":
        raise RuntimeError(f"HLS 流使用了不支持的加密方式 {method}")
    uri = attrs.get("URI", "")
    if not uri:
        raise RuntimeError("HLS 加密分片缺少密钥地址")
    iv = attrs.get("IV", "")
    return uri, bytes.fromhex(iv[2:] if iv.lower().startswith("0x") else iv) if iv else None


def parse_media_playlist(playlist: str, base_url: str) -> tuple[list[_Segment], int]:
    """解析 media playlist，返回 (分片列表, 起始 MEDIA-SEQUENCE)。"""
    segments: list[_Segment] = []
    media_sequence = 0
    byterange: tuple[int, int | None] | None = None
    key: tuple[str, bytes | None] | None = None
    for raw in playlist.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE"):
            media_sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-KEY"):
            uri, iv = _parse_key(line)
            key = (uri, iv) if uri else None
        elif line.startswith("#EXT-X-BYTERANGE"):
            spec = line.split(":", 1)[1]
            length, _, offset = spec.partition("@")
            byterange = (int(length), int(offset) if offset else None)
        elif line and not line.startswith("#"):
            segments.append(_Segment(urljoin(base_url, line), byterange, key))
            byterange = None
    return segments, media_sequence


def _aes_cbc_decryptor():
    """AES-128-CBC 解密函数；没装 pycryptodome 时给出能照做的报错。"""
    try:
        from Crypto.Cipher import AES

        return AES
    except ImportError:
        pass
    try:
        from Cryptodome.Cipher import AES

        return AES
    except ImportError:
        raise RuntimeError(
            "HLS 流使用 AES-128 加密，需要 pycryptodome 才能解密；"
            "请执行 pip install pycryptodome 后重试"
        )


class BatchDownloader:
    def __init__(
        self,
        output_dir: Path,
        workers: int = 2,
        fragments: int = 4,
        cookies: Path | None = None,
        rate_limit: int = 0,
        folder_mode: str = "flat",
        progress_callback: Callable[[VideoItem, dict], None] | None = None,
        proxy: str = "",
        stall_retries: int = 2,
        stall_backoff: float = 10.0,
        drop_retries: int = 4,
        drop_backoff: float = 2.0,
        retry_callback: Callable[[VideoItem, int, int], None] | None = None,
    ):
        self.output_dir = output_dir
        self.workers = workers
        self.fragments = fragments
        self.cookies = cookies
        self.rate_limit = rate_limit
        self.folder_mode = folder_mode
        self.progress_callback = progress_callback
        self.proxy = proxy
        self.stall_retries = max(0, stall_retries)
        self.stall_backoff = stall_backoff
        self.drop_retries = max(0, drop_retries)
        self.drop_backoff = drop_backoff
        self.retry_callback = retry_callback
        # 供上层记录「这条任务为什么慢」：尝试次数、停滞/断线重连次数、用时
        self.last_stats: dict[str, float] = {}
        # 同任务内跨重连复用的会话（连接池不再每次重连整个丢掉）
        self._client: httpx.Client | None = None
        self._client_signature: tuple = ()
        output_dir.mkdir(parents=True, exist_ok=True)

    def _new_client(self, referer: str) -> httpx.Client:
        headers = {**default_headers(), "Referer": referer}
        options: dict = {
            "headers": headers,
            "cookies": load_cookies(self.cookies) if self.cookies else {},
            "follow_redirects": True,
            "timeout": DOWNLOAD_TIMEOUT,
            # 与浏览器/采集端保持一致的 HTTP 指纹（站点开了 Cloudflare，HTTP/1.1 批量请求更容易被风控）
            "http2": True,
        }
        proxy = self.proxy or system_proxy()
        if proxy:
            options["proxy"] = proxy
        try:
            return httpx.Client(**options)
        except ImportError as exc:  # httpx 的 SOCKS 支持需要 socksio
            raise RuntimeError(
                "当前代理是 SOCKS 协议，但缺少 socks 依赖；请改用 HTTP 代理（如 127.0.0.1:7897）"
                "或重新安装依赖（pip install \"httpx[socks]\"）"
            ) from exc
        except ValueError as exc:
            raise RuntimeError(f"代理地址无法使用：{exc}") from exc

    def _client_for(self, referer: str) -> httpx.Client:
        """同任务内复用会话；Cookie/UA 被自动过验证更新后才重建。

        断线重连由 httpx 连接池自己剔除坏连接，不需要我们换 Client；
        只有身份材料（cf_clearance、UA）变了才必须换。
        """
        cookies = load_cookies(self.cookies) if self.cookies else {}
        signature = (default_headers().get("User-Agent", ""), tuple(sorted(cookies.items())))
        if self._client is not None and self._client_signature == signature:
            return self._client
        if self._client is not None:
            self._client.close()
        self._client = self._new_client(referer)
        self._client_signature = signature
        return self._client

    def _close_client(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
            self._client_signature = ()

    def _download_one(self, item: VideoItem) -> tuple[VideoItem, str | None]:
        """下载单个视频，分两类重连：

        - 断线（CDN 主动掐断 / 读取超时）：短退避后立刻从 .part 续传，
          这类是站点 CDN 的常态，不能当任务失败；
        - 停滞（连接活着但几乎不动）：长退避，重连后会重新握手到新的边缘节点。

        两种情况都保留 .part，不会从头重下。
        """
        stall_left = self.stall_retries
        drop_left = self.drop_retries
        stalls = drops = attempts = 0
        started = time.time()
        error = ""
        try:
            while True:
                attempts += 1
                error, kind = self._attempt(item)
                if not error:
                    break
                if kind == "stall" and stall_left > 0:
                    stall_left -= 1
                    stalls += 1
                    delay = self.stall_backoff * (stalls)
                elif kind == "drop" and drop_left > 0:
                    drop_left -= 1
                    drops += 1
                    delay = self.drop_backoff * (drops)
                else:
                    break
                if self.retry_callback:
                    # (第几次尝试, 总预算)：停滞与断线共用同一个尝试预算
                    self.retry_callback(item, attempts, 1 + self.stall_retries + self.drop_retries)
                log.info(
                    "%s %s，%.0f 秒后从 .part 续传（%s）",
                    "连接停滞" if kind == "stall" else "连接被掐断",
                    f"{attempts} 次尝试", delay, item.title[:24],
                )
                time.sleep(delay)
        finally:
            self._close_client()
        self.last_stats = {
            "attempts": attempts,
            "stalls": stalls,
            "drops": drops,
            "seconds": round(time.time() - started, 1),
        }
        return item, (error or None)

    def _attempt(self, item: VideoItem) -> tuple[str, str]:
        """执行一次下载尝试，返回 (错误信息, 错误类型)："stall" / "drop" / ""。"""
        existing = find_existing_media(self.output_dir, item)
        if existing is not None:
            # 同一条视频（按 viewkey 认）已经有完整成品，直接跳过不重复下载；
            # 用户想重下时先删掉本地文件即可
            log.info("已下载过，跳过：%s", existing.name)
            return "", ""
        url = item.stream_url
        if not url:
            # 自己的引擎不会解析页面，绝不能把视频页 HTML 当媒体拉下来
            # （yt-dlp 时代这种条目会以 Piracy 报错收场，更早暴露问题）
            return "该条目没有可用的视频地址，请重新采集后再下载", ""
        target_dir = self.output_dir
        date_folder = datetime.now().strftime("%Y-%m-%d")
        category_folder = re.sub(r'[^A-Za-z0-9._-]+', "_", item.source or "uncategorized").strip("._") or "uncategorized"
        if self.folder_mode == "date":
            target_dir /= date_folder
        elif self.folder_mode == "category":
            target_dir /= category_folder
        elif self.folder_mode == "date_category":
            target_dir = target_dir / date_folder / category_folder
        target_dir.mkdir(parents=True, exist_ok=True)
        suffix = ".mp4" if is_hls_url(url) else media_suffix(url)
        final = target_dir / f"{item.filename}{suffix}"
        try:
            self._fetch(url, final, item)
            # HLS 站点会把 MPEG-TS 分片直接拼成「.mp4」，这里按真实内容纠正格式
            output = finalize_media(final)
            valid, reason = validate_media_integrity(output)
            if not valid:
                try:
                    output.unlink()
                except OSError:
                    pass
                return reason, ""
            return "", ""
        except Exception as exc:
            error = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
            if is_stalled_error(exc):
                return error, "stall"
            if _is_abort(exc):
                return error, ""
            if isinstance(exc, DROP_EXCEPTIONS):
                # 消息里补一个英文特征词，web 层的 is_drop_error 按字符串也能判成断线
                return f"connection closed ({type(exc).__name__}: {error})", "drop"
            if is_drop_error(exc):
                return error, "drop"
            return error, ""

    def _fetch(self, url: str, final: Path, item: VideoItem) -> None:
        """按地址形态分发到两个引擎之一；测试里也可以替换这个方法做桩。"""
        progress = _Progress(self.progress_callback, item)
        throttle = _Throttle(self.rate_limit)
        client = self._client_for(item.page_url)
        if is_hls_url(url):
            self._download_hls(client, url, final, progress, throttle)
        else:
            self._download_file(client, url, final, progress, throttle)
        progress.finish()

    # ---- 直链下载：Range 续传 ----

    def _download_file(
        self,
        client: httpx.Client,
        url: str,
        final: Path,
        progress: _Progress,
        throttle: _Throttle,
    ) -> None:
        part = final.with_name(final.name + ".part")
        # 对应 yt-dlp 的 overwrites=True：已有成品就从零重下
        final.unlink(missing_ok=True)
        offset = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        with client.stream("GET", url, headers=headers) as response:
            if offset and response.status_code == 200:
                # 服务器不认 Range：从头重下，别往旧 .part 后面追加出双份内容
                offset = 0
                part.unlink(missing_ok=True)
            elif response.status_code == 416 and offset:
                # 本地 .part 已不小于远端文件，多半是上次收尾前中断：重来一遍
                offset = 0
                part.unlink(missing_ok=True)
                headers = {}
                response.close()
                self._download_file(client, url, final, progress, throttle)
                return
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            if "mpegurl" in content_type:
                # 播放接口偶尔直接回一个播放列表而不是媒体流
                response.read()
                response.close()
                self._download_hls_playlist(client, response.text, url, final, progress, throttle)
                return
            length = int(response.headers.get("Content-Length") or 0)
            progress.total = length + offset
            # 媒体响应一般不压缩；有压缩时 Content-Length 是压缩后的长度，不能拿来核对成品
            encoding = response.headers.get("Content-Encoding", "").lower()
            expected_total = progress.total if length and encoding in ("", "identity") else 0
            mode = "ab" if offset else "wb"
            # 续传：进度从 .part 已有字节起算，重连后界面百分比不倒退
            progress.reset(offset)
            with part.open(mode) as handle:
                for chunk in response.iter_bytes(CHUNK_SIZE):
                    handle.write(chunk)
                    throttle.consume(len(chunk))
                    progress.add(len(chunk))
        # 某些 CDN 异常收尾时 httpx 不一定抛 IncompleteRead，落盘字节数再兜一道；
        # 不一致按断线处理，下次从 .part 继续，绝不能直接改名报成功
        actual_total = part.stat().st_size
        if expected_total and actual_total != expected_total:
            raise httpx.RemoteProtocolError(
                f"peer closed connection：文件字节数不符（{actual_total}/{expected_total}）"
            )
        part.replace(final)

    # ---- HLS 下载：分片并发、按序落盘、sidecar 记进度 ----

    def _download_hls(
        self,
        client: httpx.Client,
        url: str,
        final: Path,
        progress: _Progress,
        throttle: _Throttle,
    ) -> None:
        response = client.get(url)
        response.raise_for_status()
        self._download_hls_playlist(client, response.text, url, final, progress, throttle)

    def _download_hls_playlist(
        self,
        client: httpx.Client,
        playlist: str,
        playlist_url: str,
        final: Path,
        progress: _Progress,
        throttle: _Throttle,
    ) -> None:
        variant = parse_master_variant(playlist, playlist_url)
        if variant is not None:
            response = client.get(variant)
            response.raise_for_status()
            playlist, playlist_url = response.text, variant
        segments, media_sequence = parse_media_playlist(playlist, playlist_url)
        if not segments:
            raise RuntimeError("HLS 播放列表里没有可用分片")

        final.unlink(missing_ok=True)
        part = final.with_name(final.name + ".part")
        meta_path = final.with_name(final.name + ".part.meta")
        written = self._hls_resume_offset(meta_path, playlist_url, part, len(segments))

        progress.downloaded = part.stat().st_size if written else 0
        keys = self._hls_load_keys(client, segments)
        referer = client.headers.get("Referer", "")

        def fetch_one(index: int) -> tuple[int, bytes]:
            segment = segments[index]
            headers = {"Referer": referer} if referer else {}
            if segment.byterange:
                length, start = segment.byterange
                headers["Range"] = f"bytes={start or 0}-{(start or 0) + length - 1}"
            last_error: Exception | None = None
            for retry in range(FRAGMENT_RETRIES + 1):
                received = 0
                try:
                    with client.stream("GET", segment.url, headers=headers) as resp:
                        resp.raise_for_status()
                        buffer = bytearray()
                        for chunk in resp.iter_bytes(CHUNK_SIZE):
                            buffer += chunk
                            received += len(chunk)
                            throttle.consume(len(chunk))
                            progress.add(len(chunk))
                    data = bytes(buffer)
                    return index, self._hls_decrypt(segment, data, media_sequence + index, keys)
                except Exception as exc:
                    progress.rollback(received)
                    if _is_abort(exc):
                        raise
                    last_error = exc
                    if retry < FRAGMENT_RETRIES:
                        time.sleep(FRAGMENT_RETRY_SLEEP)
            assert last_error is not None
            raise last_error

        next_submit = written
        next_write = written
        pending: dict[int, bytes] = {}
        pool = ThreadPoolExecutor(max_workers=max(1, self.fragments))
        try:
            futures = {}
            with part.open("ab" if written else "wb") as handle:
                while next_write < len(segments):
                    while next_submit < len(segments) and len(futures) < max(1, self.fragments) * 2:
                        futures[pool.submit(fetch_one, next_submit)] = next_submit
                        next_submit += 1
                    done, _ = wait(futures, return_when=FIRST_COMPLETED)
                    for future in done:
                        index = futures.pop(future)
                        pending[index] = future.result()[1]
                    while next_write in pending:
                        data = pending.pop(next_write)
                        handle.write(data)
                        handle.flush()
                        next_write += 1
                        self._hls_save_offset(meta_path, playlist_url, next_write)
                        done_bytes = handle.tell()
                        remaining = len(segments) - next_write
                        average = done_bytes / next_write if next_write else 0
                        progress.set_estimate(int(done_bytes + average * remaining))
        finally:
            # 中断/失败时尽量取消还没起跑的分片任务，正在跑的把当前响应读完就停
            pool.shutdown(wait=False, cancel_futures=True)
        part.replace(final)
        meta_path.unlink(missing_ok=True)

    @staticmethod
    def _hls_resume_offset(meta_path: Path, playlist_url: str, part: Path, count: int) -> int:
        """读 sidecar 里的已落盘分片数；地址变了或数据对不上就从零开始。"""
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        part_size = part.stat().st_size if part.exists() else 0
        if (
            not meta
            or meta.get("url") != playlist_url
            or not isinstance(meta.get("written"), int)
            or not 0 <= meta["written"] <= count
            or not part.exists()
            # .part 被外部截断/清空过时，按 sidecar 跳分片会拼出错位文件：
            # 每个分片实际都不止 1KB，小于这个数说明内容对不上，必须从零重下
            or (meta["written"] > 0 and part_size < meta["written"] * 1024)
        ):
            part.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            return 0
        return meta["written"]

    @staticmethod
    def _hls_save_offset(meta_path: Path, playlist_url: str, written: int) -> None:
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"url": playlist_url, "written": written}), encoding="utf-8")
            tmp.replace(meta_path)
        except OSError:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _hls_load_keys(client: httpx.Client, segments: list[_Segment]) -> dict[str, bytes]:
        keys: dict[str, bytes] = {}
        for segment in segments:
            if segment.key and segment.key[0] not in keys:
                uri = urljoin(segments[0].url, segment.key[0])
                response = client.get(uri)
                response.raise_for_status()
                keys[segment.key[0]] = response.content
        return keys

    @staticmethod
    def _hls_decrypt(
        segment: _Segment,
        data: bytes,
        sequence: int,
        keys: dict[str, bytes],
    ) -> bytes:
        if not segment.key:
            return data
        uri, iv = segment.key
        key = keys.get(uri)
        if not key:
            raise RuntimeError("HLS 加密分片缺少密钥")
        # 没给 IV 时按规范用分片的 MEDIA-SEQUENCE 序号充当
        iv_bytes = iv or sequence.to_bytes(16, "big")
        aes = _aes_cbc_decryptor()
        decrypted = aes.new(key, aes.MODE_CBC, iv_bytes).decrypt(data)
        # 去掉 PKCS7 填充
        pad = decrypted[-1] if decrypted else 0
        if 0 < pad <= 16 and decrypted.endswith(bytes([pad]) * pad):
            decrypted = decrypted[:-pad]
        return decrypted

    def download_one(self, item: VideoItem) -> tuple[VideoItem, str | None]:
        """下载单条视频（带停滞重连）。全局调度器按并发上限逐条调用它。"""
        return self._download_one(item)

    def download(self, items: list[VideoItem]) -> list[tuple[VideoItem, str | None]]:
        results: list[tuple[VideoItem, str | None]] = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {pool.submit(self._download_one, item): item for item in items}
            for future in as_completed(futures):
                item, error = future.result()
                log.error("下载失败 %s: %s", item.page_url, error) if error else log.info("完成 %s", item.filename)
                results.append((item, error))
        return results
