#!/usr/bin/env python3
"""Turn a Chinese EPUB into numbered subtitle lines.

Japanese books are handled by ``epub_to_subtitles_ja.py``.

Page numbers follow the EPUB spine (reading order). This book has no
print page map, so page 1 is the first spine document.

A line looks like the sample transcript::

    000001:曼德勒的宫殿建在一个大广场内。

Sentences shorter than ``--min-chars`` content characters are dropped.
Punctuation and whitespace do not count toward that length.
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from posixpath import join, normpath
from urllib.parse import unquote
from xml.etree import ElementTree

OPF_NS = "http://www.idpf.org/2007/opf"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"

ENDERS = frozenset("。！？!?…")
CLOSERS = frozenset("\"”’』」）】〉》)]")
SKIP_CLASSES = frozenset({"note"})
SKIP_TAGS = frozenset({"script", "style", "sup"})
BLOCK_TAGS = frozenset({"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr"})

_CONTENT_DROP = re.compile(
    r"[\s"
    r"，。！？、；：…"
    r"\"“”‘’「」『』《》〈〉（）()\[\]【】"
    r".,!?;:：—～~·・\-—]"
    r"+"
)
_SPACE_BETWEEN_CJK = re.compile(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([，。！？、；：）】》」』”’])")
_SPACE_AFTER_OPEN = re.compile(r"([（【《「『“‘])\s+")
_FOOTNOTE_MARK = re.compile(r"[\[［]\d+[\]］]")


@dataclass(frozen=True)
class Page:
    """One spine document, numbered from 1 in reading order."""

    number: int
    href: str
    title: str


@dataclass(frozen=True)
class ConvertResult:
    """Subtitle lines plus counts for the run summary."""

    lines: list[str]
    pages: list[Page]
    kept: int
    skipped_short: int


class EpubError(Exception):
    """The EPUB is missing, unreadable, or has no spine."""


def content_length(text: str) -> int:
    """Count characters that are not punctuation or whitespace."""

    return len(_CONTENT_DROP.sub("", text))


def normalize(text: str) -> str:
    """Collapse whitespace and drop leftover footnote markers."""

    cleaned = unescape(text).replace("\u3000", " ").replace("\xa0", " ")
    cleaned = cleaned.replace("\u200b", "").replace("\ufeff", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _SPACE_BETWEEN_CJK.sub("", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT.sub(r"\1", cleaned)
    cleaned = _SPACE_AFTER_OPEN.sub(r"\1", cleaned)
    cleaned = _FOOTNOTE_MARK.sub("", cleaned)
    return cleaned.strip()


def split_sentences(text: str) -> list[str]:
    """Split on Chinese sentence enders, keeping the closer quotes."""

    sentences: list[str] = []
    buf: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        buf.append(char)
        index += 1
        if char not in ENDERS:
            continue
        while index < length and text[index] in ENDERS:
            buf.append(text[index])
            index += 1
        while index < length and text[index] in CLOSERS:
            buf.append(text[index])
            index += 1
        sentence = "".join(buf).strip()
        buf = []
        if sentence:
            sentences.append(sentence)
    tail = "".join(buf).strip()
    if tail:
        sentences.append(tail)
    return sentences


class _ParagraphExtractor(HTMLParser):
    """Collect visible block text, skipping notes, headings metadata, and footnotes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self._buf: list[str] = []
        self._skip_tag = 0
        self._in_head = False
        self._skip_block = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        classes = set(attr.get("class", "").split())
        if tag == "head":
            self._flush()
            self._in_head = True
            return
        if tag in SKIP_TAGS:
            self._skip_tag += 1
            return
        if tag in BLOCK_TAGS:
            self._flush()
            self._skip_block = bool(classes & SKIP_CLASSES)

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._in_head = False
            return
        if tag in SKIP_TAGS and self._skip_tag:
            self._skip_tag -= 1
            return
        if tag in BLOCK_TAGS:
            self._flush()
            self._skip_block = False

    def handle_data(self, data: str) -> None:
        if self._in_head or self._skip_tag or self._skip_block:
            return
        self._buf.append(data)

    def close(self) -> None:
        self._flush()
        super().close()

    def _flush(self) -> None:
        text = normalize("".join(self._buf))
        self._buf = []
        if text:
            self.paragraphs.append(text)


def paragraphs_from_html(html: str) -> list[str]:
    """Return normalized paragraphs from one XHTML document."""

    parser = _ParagraphExtractor()
    parser.feed(html)
    parser.close()
    return parser.paragraphs


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _opf_path(archive: zipfile.ZipFile) -> str:
    try:
        root = ElementTree.fromstring(archive.read("META-INF/container.xml"))
    except KeyError as exc:
        raise EpubError("EPUB is missing META-INF/container.xml") from exc
    for node in root.iter(f"{{{CONTAINER_NS}}}rootfile"):
        full_path = node.attrib.get("full-path")
        if full_path:
            return unquote(full_path)
    raise EpubError("EPUB container has no rootfile")


def _html_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return normalize(re.sub(r"<[^>]+>", "", match.group(1)))


def load_pages(epub_path: Path) -> tuple[zipfile.ZipFile, list[Page]]:
    """Open the EPUB and return spine documents numbered from 1."""

    try:
        archive = zipfile.ZipFile(epub_path)
    except FileNotFoundError as exc:
        raise EpubError(f"找不到文件：{epub_path}") from exc
    except zipfile.BadZipFile as exc:
        raise EpubError(f"不是有效的 EPUB：{epub_path}") from exc

    opf_path = _opf_path(archive)
    opf_dir = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""
    try:
        package = ElementTree.fromstring(archive.read(opf_path))
    except KeyError as exc:
        archive.close()
        raise EpubError(f"找不到 OPF：{opf_path}") from exc

    manifest: dict[str, str] = {}
    for node in package.iter():
        if _local(node.tag) != "item":
            continue
        item_id = node.attrib.get("id")
        href = node.attrib.get("href")
        if item_id and href:
            relative = unquote(href.split("#", 1)[0])
            manifest[item_id] = normpath(join(opf_dir, relative)) if opf_dir else normpath(relative)

    pages: list[Page] = []
    for node in package.iter():
        if _local(node.tag) != "itemref":
            continue
        item_id = node.attrib.get("idref", "")
        href = manifest.get(item_id)
        if not href:
            continue
        try:
            html = archive.read(href).decode("utf-8")
        except KeyError as exc:
            archive.close()
            raise EpubError(f"spine 指向缺失文件：{href}") from exc
        pages.append(Page(number=len(pages) + 1, href=href, title=_html_title(html)))

    if not pages:
        archive.close()
        raise EpubError("EPUB spine 是空的")
    return archive, pages


def select_pages(pages: list[Page], start_page: int, end_page: int | None) -> list[Page]:
    """Slice spine pages. ``end_page`` is inclusive."""

    if start_page < 1:
        raise EpubError("--start-page 从 1 开始")
    if start_page > len(pages):
        raise EpubError(f"--start-page {start_page} 超出总页数 {len(pages)}")
    last = len(pages) if end_page is None else end_page
    if last < start_page:
        raise EpubError("--end-page 不能小于 --start-page")
    if last > len(pages):
        raise EpubError(f"--end-page {last} 超出总页数 {len(pages)}")
    return pages[start_page - 1 : last]


def iter_sentences(archive: zipfile.ZipFile, pages: list[Page]) -> list[str]:
    """Extract sentences from the selected pages, in reading order."""

    sentences: list[str] = []
    for page in pages:
        html = archive.read(page.href).decode("utf-8")
        for paragraph in paragraphs_from_html(html):
            sentences.extend(split_sentences(paragraph))
    return sentences


def to_subtitle_lines(sentences: list[str], min_chars: int) -> tuple[list[str], int]:
    """Number the sentences that meet the minimum length."""

    lines: list[str] = []
    skipped = 0
    for sentence in sentences:
        if content_length(sentence) < min_chars:
            skipped += 1
            continue
        lines.append(f"{len(lines) + 1:06d}:{sentence}")
    return lines, skipped


def convert_epub(
    epub_path: Path,
    start_page: int,
    end_page: int | None,
    min_chars: int,
) -> ConvertResult:
    """Read an EPUB and return subtitle lines for the chosen page range."""

    archive, pages = load_pages(epub_path)
    try:
        chosen = select_pages(pages, start_page, end_page)
        sentences = iter_sentences(archive, chosen)
    finally:
        archive.close()
    lines, skipped = to_subtitle_lines(sentences, min_chars)
    return ConvertResult(lines=lines, pages=chosen, kept=len(lines), skipped_short=skipped)


def default_output_path(epub_path: Path) -> Path:
    """Standard transcript path. Writing this path replaces the previous file."""

    return Path(__file__).resolve().parent / "out" / epub_path.stem / "transcript_utf8.txt"


def format_page_list(epub_path: Path) -> str:
    """Render a reading-order page index for ``--list-pages``."""

    archive, pages = load_pages(epub_path)
    archive.close()
    rows = [f"{page.number:02d}  {page.href}  {page.title}" for page in pages]
    return "\n".join(rows)


def _self_test() -> None:
    html = """
    <html><head><title>八</title></head><body>
      <p class="body-title">八</p>
      <p>曼德勒的宫殿建在一个大广场内。他说。</p>
      <p>“你妻子有消息吗？”他问他。</p>
      <p>捕鲸船。已经开始。</p>
      <p class="note">[1] 这条注释不该出现。</p>
      <p>本杰明<a><sup>[1]</sup></a>家与他相遇。</p>
    </body></html>
    """
    paragraphs = paragraphs_from_html(html)
    assert paragraphs[0] == "八", paragraphs
    assert "这条注释不该出现" not in " ".join(paragraphs)
    assert all("[1]" not in item for item in paragraphs), paragraphs

    sentences = [sentence for item in paragraphs for sentence in split_sentences(item)]
    lines, skipped = to_subtitle_lines(sentences, min_chars=4)
    texts = [line.split(":", 1)[1] for line in lines]
    assert texts == [
        "曼德勒的宫殿建在一个大广场内。",
        "“你妻子有消息吗？”",
        "已经开始。",
        "本杰明家与他相遇。",
    ], texts
    assert skipped == 4  # 八 / 他说 / 他问他 / 捕鲸船
    assert lines[0] == "000001:曼德勒的宫殿建在一个大广场内。"
    assert content_length("已经开始。") == 4
    assert content_length("捕鲸船。") == 3
    wrapped = split_sentences("（她笑起来，是一出喜剧的幻象。）她决意报复他。")
    assert wrapped == [
        "（她笑起来，是一出喜剧的幻象。）",
        "她决意报复他。",
    ], wrapped

    pages = [Page(number=index, href=f"p{index}", title="") for index in range(1, 6)]
    chosen = select_pages(pages, start_page=3, end_page=4)
    assert [page.number for page in chosen] == [3, 4]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把中文 EPUB 正文切成 000001:句子 这样的字幕行。不足指定字数的句子会跳过。日文请用 epub_to_subtitles_ja.py。",
    )
    parser.add_argument("epub", nargs="?", type=Path, help="输入 EPUB 路径")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="输出 txt 路径。默认覆盖 book_tools/out/<书名>/transcript_utf8.txt",
    )
    parser.add_argument(
        "--start-page",
        type=int,
        default=1,
        help="从第几页开始（含）。页码是阅读顺序中的文档序号，从 1 起算",
    )
    parser.add_argument(
        "--end-page",
        type=int,
        default=None,
        help="到第几页结束（含）。省略则一直到最后一页",
    )
    parser.add_argument(
        "--min-chars",
        type=int,
        default=4,
        help="少于此字数的句子直接跳过。标点和空白不计入。默认 4",
    )
    parser.add_argument(
        "--list-pages",
        action="store_true",
        help="只列出页码、文件和标题。若同时指定了 --start-page 或 --end-page，则按该范围重新生成并覆盖输出文件",
    )
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        _self_test()
        print("self-test ok")
        return 0
    if args.epub is None:
        print("请提供 EPUB 路径", file=sys.stderr)
        return 2
    if args.min_chars < 1:
        print("--min-chars 至少为 1", file=sys.stderr)
        return 2
    list_only = args.list_pages and args.start_page == 1 and args.end_page is None
    try:
        if list_only:
            print(format_page_list(args.epub))
            return 0
        result = convert_epub(args.epub, args.start_page, args.end_page, args.min_chars)
    except EpubError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    payload = "\n".join(result.lines)
    if result.lines:
        payload += "\n"
    output = args.output or default_output_path(args.epub)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(payload, encoding="utf-8")

    first = result.pages[0]
    last = result.pages[-1]
    print(
        f"页 {first.number}–{last.number}（{first.title or first.href} → {last.title or last.href}）",
        file=sys.stderr,
    )
    print(
        f"保留 {result.kept} 条，跳过不足 {args.min_chars} 字的 {result.skipped_short} 条",
        file=sys.stderr,
    )
    print(f"覆盖写入 {output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
