"""检查上传目录只包含预期页面，无明显凭证或本机路径。"""
from pathlib import Path
import re

root = Path("cards")
pages = root / "notes"
expected = {"index.html"} | {p.stem + ".html" for m in ("A", "HK") for p in root.glob(m + "_*.json")}
if expected != {p.name for p in pages.iterdir()}:
    raise SystemExit("上传目录存在额外文件或缺页")
for path in pages.iterdir():
    if path.is_symlink():
        raise SystemExit(path.name + " 符号链接")
    text = path.read_text()
    if re.search(r"sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[\w]{24,}|github_pat_|/Users/|BEGIN .*PRIVATE KEY|account\.json|Bearer [\w.-]{12,}", text):
        raise SystemExit(path.name + " 疑似敏感字段")
    if "非投资建议" not in text or "今日推荐" in text:
        raise SystemExit(path.name + " 页面边界异常")
print(len(expected), "pages checked")
