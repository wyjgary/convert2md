#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
convert2md.py — 将 .doc / .pdf / .jpg 文件批量转换为 Markdown 格式

支持格式：
  - .doc / .docx   通过 macOS 自带 textutil 转 HTML 后解析为 Markdown（保留标题、段落、列表等基本结构）
  - .pdf           通过 PyMuPDF 按页提取文本（扫描件 PDF 无文本层时会在输出中提示）
  - .jpg / .jpeg / .png  通过 macOS Vision 框架 OCR 识别文字（简体中文 + 英文，高精度模式）

依赖安装（一次性）：
  pip3 install --user "pymupdf==1.24.14" pyobjc-framework-Vision pyobjc-framework-Quartz

用法：
  python3 convert2md.py 文件1.doc 文件2.pdf          # 转换指定文件
  python3 convert2md.py /path/to/目录                # 转换目录内全部支持的文件
  python3 convert2md.py /path/to/目录 -r             # 递归包含子目录
  python3 convert2md.py 文件.pdf -o /path/to/输出目录  # 指定输出目录（默认与源文件同目录）

输出：与源文件同名的 .md 文件；单个文件失败不影响其余文件，结束时打印汇总。
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from html.parser import HTMLParser

DOC_EXTS = {".doc", ".docx"}
PDF_EXTS = {".pdf"}
IMG_EXTS = {".jpg", ".jpeg", ".png"}
ALL_EXTS = DOC_EXTS | PDF_EXTS | IMG_EXTS


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def md_header(src_path: str) -> str:
    """生成 Markdown 文件头部的来源注释（不污染正文显示效果）。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    return f"<!-- 由 convert2md.py 转换 | 源文件: {os.path.basename(src_path)} | 转换时间: {ts} -->\n\n"


def normalize_blank_lines(text: str) -> str:
    """压缩 3 个以上连续空行为 1 个空行，并去掉行尾空白。"""
    text = re.sub(r"[ \t]+$", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


# ---------------------------------------------------------------------------
# DOC / DOCX → Markdown（textutil + 标准库 HTML 解析）
# ---------------------------------------------------------------------------

class _HTML2MD(HTMLParser):
    """把 textutil 生成的 HTML 转换为简版 Markdown。

    支持：h1-h6、p、br、ul/ol/li、b/strong、i/em、table/tr/th/td。
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []            # 输出片段
        self.list_stack = []     # 列表嵌套栈，元素为 "ul" 或 "ol"
        self.skip_depth = 0      # 位于 style/script 内的深度
        self.bold = False
        self.italic = False

    # -- 工具 --
    def _w(self, s: str):
        self.out.append(s)

    def _ensure_block_break(self):
        """确保块级元素前有空行分隔。"""
        cur = "".join(self.out)
        if cur and not cur.endswith("\n\n"):
            if cur.endswith("\n"):
                self._w("\n")
            else:
                self._w("\n\n")

    # -- 标签处理 --
    def handle_starttag(self, tag, attrs):
        # 注意：<meta> 是 void 元素，不会触发 endtag，不能计入 skip_depth
        if tag in ("style", "script", "head", "title"):
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._ensure_block_break()
            self._w("#" * int(tag[1]) + " ")
        elif tag == "p":
            self._ensure_block_break()
        elif tag == "br":
            self._w("\n")
        elif tag in ("ul", "ol"):
            self.list_stack.append(tag)
            self._ensure_block_break()
        elif tag == "li":
            self._w("\n")
            indent = "  " * max(0, len(self.list_stack) - 1)
            self._w(indent + "- ")
        elif tag in ("b", "strong"):
            self._w("**")
        elif tag in ("i", "em"):
            self._w("*")
        elif tag in ("tr",):
            self._w("\n")
        elif tag in ("td", "th"):
            cur = "".join(self.out)
            if cur and not cur.endswith(("\n", " ")):
                self._w(" | ")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head", "title"):
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "table"):
            self._w("\n\n")
        elif tag in ("ul", "ol"):
            if self.list_stack:
                self.list_stack.pop()
            self._w("\n")
        elif tag in ("b", "strong"):
            self._w("**")
        elif tag in ("i", "em"):
            self._w("*")

    def handle_data(self, data):
        if self.skip_depth:
            return
        # 合并连续空白，保留单个空格
        text = re.sub(r"\s+", " ", data)
        self._w(text)

    def get_markdown(self) -> str:
        return normalize_blank_lines("".join(self.out))


def convert_doc(src: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        html_path = os.path.join(tmp, "out.html")
        subprocess.run(
            ["textutil", "-convert", "html", src, "-output", html_path],
            check=True, capture_output=True, text=True,
        )
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
    parser = _HTML2MD()
    parser.feed(html)
    md = parser.get_markdown()
    if not md.strip():
        raise RuntimeError("未能从文档中提取到文字内容（文档可能为空）")
    return md


# ---------------------------------------------------------------------------
# PDF → Markdown（PyMuPDF 按页提取）
# ---------------------------------------------------------------------------

def convert_pdf(src: str) -> str:
    import pymupdf  # 延迟导入，未处理 PDF 时不强制依赖

    parts = []
    empty_pages = 0
    with pymupdf.open(src) as doc:
        total = len(doc)
        for i, page in enumerate(doc, start=1):
            text = page.get_text("text").strip()
            if text:
                parts.append(f"<!-- 第 {i}/{total} 页 -->\n\n{text}")
            else:
                empty_pages += 1
                parts.append(f"<!-- 第 {i}/{total} 页：未提取到文本，"
                             f"该页可能是扫描图片，需另行 OCR -->")
    if not parts:
        raise RuntimeError("PDF 无页面")
    if empty_pages == total:
        raise RuntimeError(
            "全部页面均无文本层，该 PDF 很可能是扫描件，"
            "请先转图片后用 OCR 工具处理"
        )
    return normalize_blank_lines("\n\n".join(parts))


# ---------------------------------------------------------------------------
# JPG / PNG → Markdown（macOS Vision OCR）
# ---------------------------------------------------------------------------

def convert_image(src: str) -> str:
    import Quartz
    import Vision
    from Foundation import NSURL

    url = NSURL.fileURLWithPath_(os.path.abspath(src))
    ci_image = Quartz.CIImage.imageWithContentsOfURL_(url)
    if ci_image is None:
        raise RuntimeError("无法读取图片文件")

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(True)

    handler = Vision.VNImageRequestHandler.alloc().initWithCIImage_options_(
        ci_image, None
    )
    ok, err = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"OCR 识别失败: {err}")

    lines = []
    for obs in request.results() or []:
        cands = obs.topCandidates_(1)
        if cands and len(cands):
            lines.append(str(cands[0].string()))
    if not lines:
        raise RuntimeError("OCR 未识别到任何文字")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 调度与入口
# ---------------------------------------------------------------------------

def plan_outputs(files: list[str], out_dir: str | None) -> dict[str, str]:
    """为每个源文件规划输出路径。

    同目录下若出现同名不同扩展名的文件（如 sample.pdf 与 sample.jpg），
    默认输出会互相覆盖；此时改用 "sample.pdf.md" 形式加以区分。
    """
    def target_dir(f: str) -> str:
        return out_dir if out_dir else os.path.dirname(os.path.abspath(f))

    counts: dict[tuple[str, str], int] = {}
    for f in files:
        base = os.path.splitext(os.path.basename(f))[0]
        key = (target_dir(f), base.lower())  # macOS 文件系统大小写不敏感
        counts[key] = counts.get(key, 0) + 1

    plans: dict[str, str] = {}
    for f in files:
        base = os.path.splitext(os.path.basename(f))[0]
        ext = os.path.splitext(f)[1].lower()
        key = (target_dir(f), base.lower())
        name = f"{base}{ext}.md" if counts[key] > 1 else f"{base}.md"
        plans[f] = os.path.join(target_dir(f), name)
    return plans


def convert_one(src: str, dst: str) -> tuple[bool, str]:
    """转换单个文件，返回 (是否成功, 输出路径或错误信息)。"""
    ext = os.path.splitext(src)[1].lower()
    os.makedirs(os.path.dirname(dst), exist_ok=True)

    try:
        if ext in DOC_EXTS:
            body = convert_doc(src)
        elif ext in PDF_EXTS:
            body = convert_pdf(src)
        elif ext in IMG_EXTS:
            body = convert_image(src)
        else:
            return False, f"不支持的格式: {ext}"
        with open(dst, "w", encoding="utf-8") as f:
            f.write(md_header(src) + body)
        return True, dst
    except Exception as e:  # 单文件失败不中断批量任务
        return False, f"{os.path.basename(src)}: {e}"


def collect_files(paths: list[str], recursive: bool) -> list[str]:
    files = []
    for p in paths:
        if os.path.isfile(p):
            if os.path.splitext(p)[1].lower() in ALL_EXTS:
                files.append(p)
            else:
                print(f"[跳过] 不支持的格式: {p}")
        elif os.path.isdir(p):
            if recursive:
                for root, _, names in os.walk(p):
                    for n in sorted(names):
                        if os.path.splitext(n)[1].lower() in ALL_EXTS:
                            files.append(os.path.join(root, n))
            else:
                for n in sorted(os.listdir(p)):
                    fp = os.path.join(p, n)
                    if os.path.isfile(fp) and os.path.splitext(n)[1].lower() in ALL_EXTS:
                        files.append(fp)
        else:
            print(f"[跳过] 路径不存在: {p}")
    # 去重并保持顺序
    seen, uniq = set(), []
    for f in files:
        af = os.path.abspath(f)
        if af not in seen:
            seen.add(af)
            uniq.append(f)
    return uniq


def main():
    ap = argparse.ArgumentParser(
        description="将 .doc/.docx/.pdf/.jpg/.jpeg/.png 转换为 Markdown"
    )
    ap.add_argument("paths", nargs="+", help="文件或目录路径（可多个）")
    ap.add_argument("-o", "--out-dir", help="输出目录（默认与源文件同目录）")
    ap.add_argument("-r", "--recursive", action="store_true", help="递归处理子目录")
    args = ap.parse_args()

    files = collect_files(args.paths, args.recursive)
    if not files:
        print("未找到可转换的文件。")
        sys.exit(1)

    print(f"共找到 {len(files)} 个文件，开始转换...\n")
    plans = plan_outputs(files, args.out_dir)
    ok_list, fail_list = [], []
    for i, f in enumerate(files, start=1):
        ok, msg = convert_one(f, plans[f])
        tag = "成功" if ok else "失败"
        print(f"[{i}/{len(files)}] {tag}  {os.path.basename(f)}"
              + (f" -> {msg}" if ok else f"\n        原因: {msg}"))
        (ok_list if ok else fail_list).append(msg)

    print(f"\n完成：成功 {len(ok_list)} 个，失败 {len(fail_list)} 个。")
    if fail_list:
        sys.exit(2)


if __name__ == "__main__":
    main()
