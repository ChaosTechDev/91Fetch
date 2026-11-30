from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from time import time, time_ns
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
import logging

import httpx

from .http import RateLimitedClient
from .models import SiteConfig, VideoItem
from .parser import parse_listing, parse_video_page


log = logging.getLogger(__name__)


def with_page(url: str, param: str, page: int) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query[param] = str(page)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def fresh_listing_url(url: str) -> str:
    return with_page(url, "_vkb", time_ns())


def listing_page_url(url: str, param: str, page: int, first_page: int = 1) -> str:
    return url if page == first_page else with_page(url, param, page)


def to_hd_url(url: str) -> str:
    """把普通视频页地址换成高清版地址；非视频页（不含 viewkey）原样返回。"""
    if "viewkey=" not in url:
        return url
    return url.replace("view_video.php", "view_video_hd.php")


class Crawler:
    def __init__(self, client: RateLimitedClient, config: SiteConfig):
        self.client = client
        self.config = config

    def crawl(self, start_url: str, max_pages: int = 0) -> Iterator[VideoItem]:
        seen: set[str] = set()
        page = self.config.first_page
        while not max_pages or page < self.config.first_page + max_pages:
            url = fresh_listing_url(listing_page_url(start_url, self.config.page_param, page, self.config.first_page))
            log.info("抓取列表页 %s", url)
            response = self.client.get(url)
            response.raise_for_status()
            items = parse_listing(response.text, str(response.url), self.config)
            new_items = [item for item in items if item.identity not in seen]
            if not new_items:
                log.info("第 %d 页没有新视频，停止翻页", page)
                break
            for item in new_items:
                seen.add(item.identity)
                item.listing_page = page
                yield item
            page += 1

    def resolve(self, item: VideoItem, prefer_hd: bool = False) -> VideoItem:
        if prefer_hd:
            hd_url = to_hd_url(item.page_url)
            if hd_url != item.page_url:
                try:
                    response = self.client.get(hd_url)
                    response.raise_for_status()
                except httpx.HTTPStatusError:
                    # 该视频没有高清版页面，回退普通页
                    log.info("高清页不存在，回退普通页 %s", item.page_url)
                else:
                    resolved = parse_video_page(response.text, str(response.url), item, self.config)
                    if resolved.stream_url:
                        return resolved
                    # 高清页存在但没有视频源：站点只向 VIP 登录会话提供高清流
                    log.info("高清页未返回视频地址（高清画质需要 VIP 登录），回退普通页 %s", item.page_url)
        response = self.client.get(item.page_url)
        response.raise_for_status()
        item = parse_video_page(response.text, str(response.url), item, self.config)
        if not item.stream_url:
            item = self.resolve_stream(item)
        if not item.stream_url:
            # 2026 起站点新规：发布 3 天内的新片只对登录用户开放，游客页干脆
            # 不放播放器（没有 strencode2）。这不是解析失败，要给出可照做的提示
            if "最新视频仅限登录用户观看" in response.text:
                raise RuntimeError(
                    "该视频是近 3 天内的新片，站点要求登录后观看："
                    "请先在浏览器登录 91porn 账号，再到设置中心导入 Cookie"
                )
            # 静默返回空地址的话，下载层会把视频页 HTML 当媒体拉下来，
            # 报成莫名其妙的「CDN 空响应」（yt-dlp 时代则是 Piracy 报错）
            raise RuntimeError(
                "视频页里没有找到视频地址：站点可能已改版，或页面实际是验证页；"
                "若提示过人机验证，请先在设置中心导入 Cookie"
            )
        return item

    def resolve_stream(self, item: VideoItem) -> VideoItem:
        """走站点的 JSON 播放接口取地址（91pinse 系）。

        详情页里没有媒体地址，浏览器用的是 ``POST /api/videos/<id>/playback``，
        返回 ``{"url": "...m3u8", "fallback_url": ""}``。接口只认同源 Referer 和
        ``X-Requested-With``，所以必须先抓过详情页再调，顺序不能反。
        """
        config = self.config
        if config.stream_mode != "api" or not config.playback_url:
            return item
        target = urljoin(config.base_url, config.playback_url.format(viewkey=quote(item.viewkey, safe="")))
        headers = {"Referer": item.page_url, "Origin": config.base_url}
        headers.update(config.playback_headers or {})
        if config.playback_method.upper() == "GET":
            response = self.client.get(target, headers=headers)
        else:
            response = self.client.post(target, headers=headers)
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError("播放接口返回的不是 JSON，站点规则可能已变更") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("播放接口返回结构异常，站点规则可能已变更")
        for key in config.playback_url_keys:
            value = str(payload.get(key) or "").strip()
            if value.startswith("http"):
                item.stream_url = value
                if config.stream_ttl:
                    item.stream_expires = time() + config.stream_ttl
                return item
        message = str(payload.get("detail") or payload.get("message") or "").strip()
        raise RuntimeError(
            "播放接口没有返回可用的视频地址"
            + (f"（{message[:60]}）" if message else "，可能是登录/VIP 限制或站点规则已变更")
        )


def append_manifest(path: Path, item: VideoItem) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(item.to_json() + "\n")
