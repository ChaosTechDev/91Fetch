import httpx
import respx

from viewkey_batch import downloader
from viewkey_batch.downloader import (
    MIN_MEDIA_BYTES,
    BatchDownloader,
    StalledError,
    finalize_media,
    is_mpeg_ts,
    is_mpeg_ts_head,
    parse_master_variant,
    parse_media_playlist,
    validate_media_file,
    validate_media_integrity,
)
from viewkey_batch.models import VideoItem


def test_rejects_tiny_mp4_shell(tmp_path):
    path = tmp_path / "empty.mp4"
    path.write_bytes(b"\x00\x00\x00 ftypisom\x00\x00\x00\x00mdat")

    valid, reason = validate_media_file(path)

    assert not valid
    assert "CDN 空响应" in reason


def test_accepts_sized_mp4_with_valid_header(tmp_path):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * MIN_MEDIA_BYTES)

    valid, reason = validate_media_file(path)

    assert valid
    assert reason == ""


def ts_bytes(packets: int = 400) -> bytes:
    """构造一段带 TS 同步字节的假数据，够触发格式判定。"""
    packet = b"\x47" + b"\x00" * 187
    return packet * packets


def test_detects_mpeg_ts_payload():
    head = ts_bytes(3)
    assert is_mpeg_ts_head(head)
    assert not is_mpeg_ts_head(b"\x00\x00\x00 ftypisom")
    assert not is_mpeg_ts_head(b"")


def test_accepts_mpeg_ts_even_when_named_mp4(tmp_path):
    """HLS 分片直接拼出来的流是 MPEG-TS，不能被当成坏文件删掉。"""
    path = tmp_path / "hls.mp4"
    path.write_bytes(ts_bytes(500))

    assert is_mpeg_ts(path)
    valid, reason = validate_media_file(path)
    assert valid, reason


def test_finalize_renames_ts_payload_to_ts_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_exe", lambda: "")
    path = tmp_path / "hls.mp4"
    path.write_bytes(ts_bytes(500))

    result = finalize_media(path)

    assert result.suffix == ".ts"
    assert result.exists()
    assert not path.exists()


def test_finalize_leaves_real_mp4_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_exe", lambda: "")
    path = tmp_path / "video.mp4"
    path.write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * MIN_MEDIA_BYTES)

    assert finalize_media(path) == path
    assert path.exists()


# ---- 下载引擎（yt-dlp 替代实现） ----

def make_mp4(payload_size: int = MIN_MEDIA_BYTES) -> bytes:
    """最小合法 MP4 封装：ftyp + mdat + moov，供完整性校验识别。"""
    ftyp = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12
    mdat = (payload_size + 8).to_bytes(4, "big") + b"mdat" + b"\x00" * payload_size
    moov = b"\x00\x00\x00\x08moov"
    return ftyp + mdat + moov


MP4_BODY = make_mp4()


def direct_item() -> VideoItem:
    return VideoItem(
        "https://example.test/watch?viewkey=a1",
        "a1",
        title="直链测试",
        stream_url="https://cdn.test/v.mp4",
    )


def test_master_playlist_picks_highest_bandwidth():
    text = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
        "low/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
        "hi/index.m3u8\n"
    )

    assert parse_master_variant(text, "https://cdn.test/master.m3u8") == "https://cdn.test/hi/index.m3u8"
    # 不是 master playlist 时返回 None
    assert parse_master_variant("#EXTM3U\n#EXTINF:6.0,\na.ts\n", "https://cdn.test/x.m3u8") is None


def test_media_playlist_resolves_relative_urls_and_ranges():
    text = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:41\n"
        "#EXTINF:6.0,\n"
        "seg41.ts\n"
        "#EXT-X-BYTERANGE:75232@288\n"
        "#EXTINF:6.0,\n"
        "seg42.ts\n"
        "#EXT-X-ENDLIST\n"
    )

    segments, sequence = parse_media_playlist(text, "https://cdn.test/hls/list.m3u8")

    assert sequence == 41
    assert [segment.url for segment in segments] == [
        "https://cdn.test/hls/seg41.ts",
        "https://cdn.test/hls/seg42.ts",
    ]
    assert segments[0].byterange is None
    assert segments[1].byterange == (75232, 288)


def test_direct_download_writes_file(tmp_path):
    item = direct_item()
    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(200, content=MP4_BODY))
        item, error = BatchDownloader(tmp_path).download_one(item)

    assert error is None
    assert (tmp_path / f"{item.filename}.mp4").read_bytes() == MP4_BODY


def test_client_reused_across_attempts(tmp_path):
    """同任务的会话要复用，只有身份材料变了才重建。"""
    from viewkey_batch.http import set_user_agent

    batch = BatchDownloader(tmp_path)
    first = batch._client_for("https://example.test/")
    assert batch._client_for("https://example.test/") is first

    set_user_agent("Mozilla/5.0 changed")
    second = batch._client_for("https://example.test/")
    assert second is not first
    batch._close_client()
    set_user_agent("")
    assert batch._client is None


def test_hls_resume_rejects_truncated_part(tmp_path, monkeypatch):
    """sidecar 说写了 1 个分片，但 .part 被截到几百字节：必须从零重下，不能错位拼接。"""
    monkeypatch.setattr(downloader, "ffmpeg_exe", lambda: "")
    item = hls_item()
    seg0, seg1 = ts_bytes(400), ts_bytes(420)
    (tmp_path / f"{item.filename}.mp4.part").write_bytes(b"x" * 100)
    (tmp_path / f"{item.filename}.mp4.part.meta").write_text(
        '{"url": "https://cdn.test/hls/list.m3u8", "written": 1}', encoding="utf-8"
    )
    with respx.mock:
        respx.get("https://cdn.test/hls/list.m3u8").mock(
            return_value=httpx.Response(200, text=hls_playlist())
        )
        route0 = respx.get("https://cdn.test/hls/seg0.ts").mock(
            return_value=httpx.Response(200, content=seg0)
        )
        respx.get("https://cdn.test/hls/seg1.ts").mock(return_value=httpx.Response(200, content=seg1))
        _, error = BatchDownloader(tmp_path, fragments=2).download_one(item)

    assert error is None
    assert route0.called, "被截断的 .part 不能被当成有效续传点"
    assert (tmp_path / f"{item.filename}.ts").read_bytes() == seg0 + seg1


def test_missing_stream_url_fails_fast(tmp_path):
    """没解析出视频地址时直接报错，绝不能把视频页 HTML 当媒体拉下来。"""
    item = VideoItem("https://example.test/watch?viewkey=a1", "a1", title="无地址")
    with respx.mock:
        _, error = BatchDownloader(tmp_path).download_one(item)

    assert "没有可用的视频地址" in error
    assert list(tmp_path.iterdir()) == []


def test_existing_download_is_skipped(tmp_path):
    """同 viewkey 已有完整成品时直接跳过，一个网络请求都不发。"""
    item = direct_item()
    (tmp_path / f"{item.filename}.mp4").write_bytes(MP4_BODY)
    with respx.mock:  # 不注册路由：一旦发请求就会报错
        batch = BatchDownloader(tmp_path)
        _, error = batch.download_one(item)

    assert error is None
    assert batch.last_stats["attempts"] == 1


def test_existing_file_in_other_subfolder_also_skips(tmp_path):
    """folder_mode 换了/标题改了也能认出来：按 [viewkey] 全局找。"""
    item = direct_item()
    nested = tmp_path / "2026-11-01"
    nested.mkdir()
    (nested / f"旧标题 [{item.identity}].mp4").write_bytes(MP4_BODY)
    with respx.mock:
        _, error = BatchDownloader(tmp_path, folder_mode="date").download_one(item)

    assert error is None


def test_invalid_existing_file_is_redownloaded(tmp_path):
    """残片/坏文件不算「已下载」，照常重下并覆盖。"""
    item = direct_item()
    (tmp_path / f"{item.filename}.mp4").write_bytes(b"tiny")
    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(200, content=MP4_BODY))
        _, error = BatchDownloader(tmp_path).download_one(item)

    assert error is None
    assert (tmp_path / f"{item.filename}.mp4").read_bytes() == MP4_BODY


def test_integrity_rejects_truncated_mp4(tmp_path):
    """文件头正常、也大于 64KB，但 mdat 声明长度超出文件末尾，必须判坏。"""
    path = tmp_path / "truncated.mp4"
    path.write_bytes(
        b"\x00\x00\x00\x18ftypisom" + b"\x00" * 12
        + (MIN_MEDIA_BYTES * 2).to_bytes(4, "big") + b"mdat" + b"\x00" * MIN_MEDIA_BYTES
    )
    valid, reason = validate_media_integrity(path)
    assert not valid
    assert "截断" in reason


def test_integrity_accepts_complete_mp4(tmp_path):
    path = tmp_path / "complete.mp4"
    path.write_bytes(MP4_BODY)
    valid, reason = validate_media_integrity(path)
    assert valid, reason


def test_direct_download_byte_count_mismatch_is_drop(tmp_path):
    """响应实际字节数小于 Content-Length 时按断线处理，不留下「完成」的假成品。"""
    item = direct_item()
    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(
            return_value=httpx.Response(
                200, content=MP4_BODY,
                headers={"Content-Length": str(len(MP4_BODY) + 4096)},
            )
        )
        batch = BatchDownloader(tmp_path, drop_retries=0)
        _, error = batch.download_one(item)

    assert error
    assert not (tmp_path / f"{item.filename}.mp4").exists()


def test_direct_download_resumes_from_part(tmp_path):
    """.part 已有一段时带 Range 头续传，而不是从头重下。"""
    item = direct_item()
    first = MP4_BODY[:40000]
    rest = MP4_BODY[40000:]
    (tmp_path / f"{item.filename}.mp4.part").write_bytes(first)

    def responder(request):
        assert request.headers.get("Range") == "bytes=40000-"
        return httpx.Response(206, content=rest)

    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(side_effect=responder)
        _, error = BatchDownloader(tmp_path).download_one(item)

    assert error is None
    assert (tmp_path / f"{item.filename}.mp4").read_bytes() == MP4_BODY


def test_resume_progress_starts_at_offset(tmp_path):
    """断线续传时进度从已下载字节起算，界面上百分比不能倒退。"""
    item = direct_item()
    first = MP4_BODY[:40000]
    rest = MP4_BODY[40000:]
    (tmp_path / f"{item.filename}.mp4.part").write_bytes(first)
    seen: list[int] = []
    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(206, content=rest))
        _, error = BatchDownloader(
            tmp_path, progress_callback=lambda _item, data: seen.append(data["downloaded_bytes"])
        ).download_one(item)

    assert error is None
    assert seen and seen[0] >= 40000, f"续传进度应从已下载量起算，实际 {seen[:3]}"


def test_connect_error_classified_as_drop(tmp_path):
    """连不上属于断线重连范畴：错误归类 drop，不能直接判任务失败。"""
    item = direct_item()
    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(side_effect=httpx.ConnectError("refused"))
        batch = BatchDownloader(tmp_path, drop_retries=1, drop_backoff=0)
        _, error = batch.download_one(item)

    assert "connection closed" in error.lower()
    assert batch.last_stats["drops"] == 1


def test_stall_abort_propagates_without_retry(tmp_path):
    """看门狗抛的停滞中断要原样上传，不能被分片/网络重试吞掉。"""
    item = direct_item()

    def callback(_item, _data):
        raise StalledError("连接停滞（0.1 KB/s）")

    with respx.mock:
        respx.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(200, content=MP4_BODY))
        _, error = BatchDownloader(tmp_path, stall_retries=0, progress_callback=callback).download_one(item)

    assert "连接停滞" in error


def hls_item() -> VideoItem:
    return VideoItem(
        "https://example.test/v/1",
        "v1",
        title="HLS 测试",
        stream_url="https://cdn.test/hls/list.m3u8",
    )


def hls_playlist(count: int = 2) -> str:
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:6"]
    lines += ["#EXTINF:6.0,\nseg%d.ts" % index for index in range(count)]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def test_hls_download_concatenates_segments(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "ffmpeg_exe", lambda: "")  # 无 ffmpeg 时保留 .ts
    item = hls_item()
    seg0, seg1 = ts_bytes(400), ts_bytes(420)
    with respx.mock:
        respx.get("https://cdn.test/hls/list.m3u8").mock(
            return_value=httpx.Response(200, text=hls_playlist())
        )
        respx.get("https://cdn.test/hls/seg0.ts").mock(return_value=httpx.Response(200, content=seg0))
        respx.get("https://cdn.test/hls/seg1.ts").mock(return_value=httpx.Response(200, content=seg1))
        _, error = BatchDownloader(tmp_path, fragments=2).download_one(item)

    assert error is None
    output = tmp_path / f"{item.filename}.ts"
    assert output.read_bytes() == seg0 + seg1


def test_hls_resume_skips_written_segments(tmp_path, monkeypatch):
    """中断后重连：sidecar 里记过的分片不再请求，直接从下一个分片续。"""
    monkeypatch.setattr(downloader, "ffmpeg_exe", lambda: "")
    item = hls_item()
    seg0, seg1 = ts_bytes(400), ts_bytes(420)
    (tmp_path / f"{item.filename}.mp4.part").write_bytes(seg0)
    (tmp_path / f"{item.filename}.mp4.part.meta").write_text(
        '{"url": "https://cdn.test/hls/list.m3u8", "written": 1}', encoding="utf-8"
    )
    respx.mock.assert_all_called = False  # seg0 注册了但绝不该被请求
    try:
        with respx.mock:
            respx.get("https://cdn.test/hls/list.m3u8").mock(
                return_value=httpx.Response(200, text=hls_playlist())
            )
            route0 = respx.get("https://cdn.test/hls/seg0.ts").mock(
                return_value=httpx.Response(200, content=seg0)
            )
            respx.get("https://cdn.test/hls/seg1.ts").mock(return_value=httpx.Response(200, content=seg1))
            _, error = BatchDownloader(tmp_path, fragments=2).download_one(item)
    finally:
        respx.mock.assert_all_called = True

    assert error is None
    assert not route0.called, "已落盘的分片不该重复请求"
    assert (tmp_path / f"{item.filename}.ts").read_bytes() == seg0 + seg1
