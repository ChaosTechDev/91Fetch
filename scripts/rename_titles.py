"""一次性维护：把「91porn [viewkey].mp4」这类站名文件改成真实标题。

只改文件名，不动内容；同步更新 state.json 里的标题与文件名记录。
[viewkey] 标记保持不变，已下载去重逻辑不受影响。
"""
from pathlib import Path
import json
import re
import sys
import time

sys.path.insert(0, "src")
from viewkey_batch import clearance
from viewkey_batch.crawler import Crawler
from viewkey_batch.http import build_client, load_cookies
from viewkey_batch.models import SiteConfig, VideoItem

COOKIES = Path("downloads/cookies.txt")
STATE = Path("downloads/state.json")
config = SiteConfig.load(Path("site.json"))
clearance.install(COOKIES)

state = json.loads(STATE.read_text(encoding="utf-8"))
videos = state.get("videos", {})
status = state.get("download_status", {})

files = [
    p for p in Path("downloads/videos").rglob("*")
    if p.is_file() and p.name.startswith("91porn [") and p.suffix.lower() in {".mp4", ".ts"}
]
print(f"待改名文件 {len(files)} 个")
renamed = 0
with build_client(config, load_cookies(COOKIES) if COOKIES.exists() else {}) as client:
    crawler = Crawler(client, config)
    for path in files:
        vk = path.name[len("91porn ["):].split("]")[0]
        page_url = (videos.get(vk) or {}).get("page_url") or (
            config.base_url.rstrip("/") + config.video_url.format(viewkey=vk)
        )
        try:
            item = crawler.resolve(VideoItem(page_url=page_url, viewkey=vk))
        except Exception as exc:
            print(f"  跳过 {vk[:8]}: {str(exc)[:60]}")
            continue
        title = item.title.strip()
        if not title or title.lower() == "91porn":
            print(f"  跳过 {vk[:8]}: 仍拿不到真实标题")
            continue
        target = path.with_name(f"{item.filename}{path.suffix}")
        if target.exists():
            print(f"  跳过 {vk[:8]}: 目标已存在 {target.name[:40]}")
            continue
        try:
            path.rename(target)
        except PermissionError:
            print(f"  跳过 {vk[:8]}: 文件被占用（播放器没关？），稍后重跑可继续")
            continue
        renamed += 1
        if vk in videos:
            videos[vk]["title"] = title
        if vk in status:
            status[vk]["file_name"] = target.name
        print(f"  {path.name[:36]} -> {target.name[:50]}")
        time.sleep(1)

# 收尾对账：以磁盘真实文件名为准更新所有 file_name 记录，
# 覆盖上一次运行已经改名成功的那些文件
for p in Path("downloads/videos").rglob("*"):
    if not p.is_file() or p.suffix.lower() not in {".mp4", ".ts"}:
        continue
    match = re.search(r"\[([0-9a-f]{16,})\]", p.name)
    if match:
        vk = match.group(1)
        if vk in status:
            status[vk]["file_name"] = p.name

STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
print(f"完成，改名 {renamed} 个")
