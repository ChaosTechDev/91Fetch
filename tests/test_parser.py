from viewkey_batch.crawler import fresh_listing_url, listing_page_url, with_page
from viewkey_batch.models import SiteConfig, VideoItem
from viewkey_batch.parser import parse_listing, parse_video_page


CONFIG = SiteConfig(
    base_url="https://example.test",
    category_urls={"latest": "/v.php?category=rf"},
    author_url="/uvideos.php?UID={author}",
)


def test_listing_extracts_and_deduplicates_viewkeys():
    html = """
    <a href="/view_video.php?viewkey=abc" title="One"></a>
    <a href="view_video.php?viewkey=abc">duplicate</a>
    <a href="/view_video.php?viewkey=xyz">Two</a>
    """
    items = parse_listing(html, "https://example.test/v.php?page=1", CONFIG)
    assert [(item.viewkey, item.title) for item in items] == [("abc", "One"), ("xyz", "Two")]


def test_listing_extracts_hd_video_links():
    html = '<a href="/view_video_hd.php?viewkey=hd123" title="HD video"></a>'
    items = parse_listing(html, "https://example.test/v.php?category=hd", CONFIG)
    assert [(item.viewkey, item.title) for item in items] == [("hd123", "HD video")]


def test_listing_extracts_card_metadata():
    html = """
    <div class="well">
      <a href="/view_video.php?viewkey=abc">
        <img src="https://cdn.test/thumb.jpg">
        <span class="duration">00:04:12</span>
        <span class="video-title">Demo title</span>
      </a>
      <span>From:</span> Alice <span>Views:</span> 12,345 <span>Favorites:</span> 5
    </div>
    """
    item = parse_listing(html, "https://example.test/v.php", CONFIG)[0]
    assert item.title == "Demo title"
    assert item.thumbnail_url == "https://cdn.test/thumb.jpg"
    assert item.duration == "00:04:12"
    assert item.author == "Alice"
    assert item.views == "12,345"


def test_listing_rejects_prefixed_decoy_duplicate():
    html = """
    <div class="well"><a href="/view_video.php?viewkey=abc&c=atoken"><img src="wrong.jpg"><span class="video-title">Wrong</span></a></div>
    <div class="well"><a href="/view_video.php?viewkey=abc&c=token"><img src="right.jpg"><span class="video-title">Right</span></a></div>
    """
    item = parse_listing(html, "https://example.test/v.php", CONFIG)[0]
    assert item.title == "Right"
    assert item.thumbnail_url == "https://example.test/right.jpg"
    assert "c=token" in item.page_url


def test_listing_rejects_page_level_decoy_with_different_viewkey():
    html = """
    <div class="well"><a href="/view_video.php?viewkey=wrong&c=atoken"><span class="video-title">Wrong</span></a></div>
    <div class="well"><a href="/view_video.php?viewkey=real&c=token"><span class="video-title">Right</span></a></div>
    """
    items = parse_listing(html, "https://example.test/v.php", CONFIG)
    assert [(item.viewkey, item.title) for item in items] == [("real", "Right")]


def test_video_page_extracts_escaped_hls_url():
    html = '''<h1>Demo</h1><script>player({file: "https:\\/\\/cdn.test\\/a.m3u8?token=x"})</script>'''
    item = parse_video_page(html, "https://example.test/view_video.php?viewkey=abc", VideoItem("u", "abc"), CONFIG)
    assert item.title == "Demo"
    assert item.stream_url == "https://cdn.test/a.m3u8?token=x"


def test_video_page_prefers_encoded_per_video_source():
    html = """
    <video><source src="https://cdn.test/shared-placeholder.mp4"></video>
    <script>document.write(strencode2("%3Csource%20src%3D%27https%3A%2F%2Fcdn.test%2Freal-123.mp4%3Ftoken%3Dabc%27%3E"));</script>
    """
    item = parse_video_page(html, "https://example.test/watch", VideoItem("u", "abc"), CONFIG)
    assert item.stream_url == "https://cdn.test/real-123.mp4?token=abc"


def test_page_parameter_preserves_existing_query():
    assert with_page("https://x.test/v.php?category=hot", "page", 3) == "https://x.test/v.php?category=hot&page=3"


def test_first_listing_page_preserves_category_and_gets_cache_buster():
    first = listing_page_url("https://x.test/v.php?category=mr&viewtype=basic", "page", 1)
    fresh = fresh_listing_url(first)
    assert "category=mr" in fresh
    assert "viewtype=basic" in fresh
    assert "page=" not in fresh
    assert "_vkb=" in fresh


def test_video_page_title_comes_from_videodetails_h4():
    """2026 改版后的真实结构：没有 h1，<title> 只有站名，h2 是分享框。"""
    html = """
    <html><head><title>91porn</title></head><body>
    <div id="videodetails" class="videodetails-yakov">
      <h4 class="login_register_header" align="left"><img src="images/91.png">
        真实视频标题
      </h4>
    </div>
    <h2>Link</h2><h2>Embed</h2><h2>Social</h2>
    </body></html>
    """
    item = parse_video_page(html, "https://example.test/view_video.php?viewkey=abc", VideoItem("u", "abc"), CONFIG)
    assert item.title == "真实视频标题"


def test_clean_card_title_strips_hd_badge_and_duration():
    from viewkey_batch.parser import clean_card_title

    assert clean_card_title("HD 00:02:45 这样的标题") == "这样的标题"
    assert clean_card_title("00:12:34 只有时长") == "只有时长"
    assert clean_card_title("超清 12:34 中文徽章") == "中文徽章"
    assert clean_card_title("HD 91 00:02:07 [原创] 真实标题") == "真实标题"
    assert clean_card_title("91 00:03:05 [原创] 没有徽章的版本") == "没有徽章的版本"
    assert clean_card_title("HD 91 00:04:05 （原创）全角括号") == "全角括号"
    assert clean_card_title("HD video") == "HD video", "没有时长的正常标题不能误伤"
    assert clean_card_title("普通标题") == "普通标题"
    assert clean_card_title("") == ""


def test_listing_card_titles_are_cleaned():
    html = '<div class="well"><a href="/view_video.php?viewkey=abc"><span class="video-title">HD 00:02:45 真实标题</span></a></div>'
    items = parse_listing(html, "https://example.test/v.php", CONFIG)
    assert items[0].title == "真实标题"


def test_video_page_keeps_listing_title_when_title_is_only_brand():
    """详情页 <title> 只剩站名时，保留列表卡片的真实标题（文件名靠它）。"""
    config = SiteConfig(base_url="https://91porn.com", category_urls={}, author_url="")
    item = VideoItem("u", "abc", title="列表里的真实标题")
    html = "<html><head><title>91porn</title></head><body></body></html>"

    item = parse_video_page(html, "https://91porn.com/view_video.php?viewkey=abc", item, config)

    assert item.title == "列表里的真实标题"


def test_video_page_h1_title_wins():
    config = SiteConfig(base_url="https://91porn.com", category_urls={}, author_url="")
    item = VideoItem("u", "abc", title="列表标题")
    html = "<html><head><title>91porn</title></head><body><h1>详情页真标题</h1></body></html>"

    item = parse_video_page(html, "https://91porn.com/view_video.php?viewkey=abc", item, config)

    assert item.title == "详情页真标题"


def test_video_page_brand_title_fills_empty_listing_title():
    """列表也没标题时才落回站名，保持原有兜底行为。"""
    config = SiteConfig(base_url="https://91porn.com", category_urls={}, author_url="")
    item = VideoItem("u", "abc")
    html = "<html><head><title>91porn</title></head><body></body></html>"

    item = parse_video_page(html, "https://91porn.com/view_video.php?viewkey=abc", item, config)

    assert item.title == "91porn"
