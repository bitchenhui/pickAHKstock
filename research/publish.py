"""日更刷新量价。仅渲染发布复用已提交的公开 HTML，不上传原始行情缓存。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def fingerprint(cards):
    # 仅排除随日期重建的说明文字，状态、行情、证据等变化均需重新核验。
    data = [c.to_dict() for c in sorted(cards, key=lambda c: (c.market, c.code))]
    for row in data:
        row.pop("plain", None)
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def verify_page(html, cards):
    rows = re.findall(r'<article data-key="([^"]+)"[^>]*data-known="([01])"', html)
    expected = {f"{c.market}_{c.code}" for c in cards}
    if (len(rows) != len(expected) or {key for key, _ in rows} != expected
            or f'data-cards="{fingerprint(cards)}"' not in html
            or not any(ok == "1" for _, ok in rows)):
        raise RuntimeError("缺少有效量价或卡片已变化，停止发布并保留线上版")
    print(f"已核对 {sum(ok == '1' for _, ok in rows)}/{len(rows)} 份量价")


def prepare(cards, path):
    """只有日常 workflow 允许抓取，其他仅渲染任务绝不将旧快照重新标为今天。"""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule" and (
            str((event.get("inputs") or {}).get("render_only", True)).lower() != "false"):
        verify_page(path.read_text(), cards)
        print("仅渲染发布沿用已验证首页，保留原始生成日与跨日保护")
        return False
    subprocess.run([sys.executable, "-m", "research.tape"], timeout=480, check=True)
    return True
