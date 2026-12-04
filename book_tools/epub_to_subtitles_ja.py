#!/usr/bin/env python3
"""Turn a Japanese EPUB into numbered sentence lines.

Chinese books are handled by ``epub_to_subtitles.py``.

Page numbers follow the EPUB spine (reading order). Page 1 is the first
spine document.

A line looks like::

    000001:そう、人々はそこでは影を連れて生きていた。

Sentence breaks follow Japanese writing, not Chinese punctuation:

- A sentence ends at 「。」「！」「？」 outside the decision below.
- 「、」 「……」 「――」 do not end a sentence.
- A period inside 「」 or 『』 still ends that quoted sentence, but the
  closing quote stays on it. 「……。」と私は言った。 stays one sentence.
- 「資格？」と私は思った。 stays one sentence. 「。」とても stays two,
  because とても starts the next sentence.
- A period inside （） stays in the aside.
- Furigana inside ``<rt>`` is dropped. Paragraph indents are removed.
  A two-dot ellipsis is 「……」, and a two-em dash is 「――」.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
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

CLOSE_QUOTES = frozenset("」』")
ENDERS = frozenset("。！？")
# Characters that must not start the next line (禁則).
CLOSERS = frozenset("」』）〉》】〕〗〟”’\"'")
SKIP_CLASSES = frozenset({"note"})
SKIP_TAGS = frozenset({"script", "style", "sup", "rt", "rp"})
BLOCK_TAGS = frozenset({"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr"})

# 「。」のあとに来たら次の文。引用の「と」とは区別する。長い語を先に見る。
_NOT_QUOTATIVE = (
    "とはいうものの",
    "とは言うものの",
    "というわけ",
    "というより",
    "ということは",
    "というもの",
    "というのは",
    "といっても",
    "といったら",
    "ところどころ",
    "とどのつまり",
    "ときとして",
    "と同時に",
    "とはいえ",
    "とすると",
    "とすれば",
    "としたら",
    "というか",
    "とにかく",
    "ともかく",
    "ところが",
    "ところで",
    "ときおり",
    "ときどき",
    "ときには",
    "とくに",
    "ときに",
    "とても",
    "とりわけ",
    "とたんに",
)

_JA_CORE = (
    r"\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff"
    r"\u4e00-\u9fff\u3400-\u4dbf々〻ゝゞー"
)
_SPACE_BETWEEN_JA = re.compile(rf"(?<=[{_JA_CORE}]) +(?=[{_JA_CORE}])")
_SPACE_BEFORE_PUNCT = re.compile(r" +([。、！？）」』〉》】〕、・：；])")
_SPACE_AFTER_OPEN = re.compile(r"([「『（〈《【〔]) +")
_DASH_RUN = re.compile(r"[─—―–−－]{2,}")
_DIGIT_BAR = re.compile(r"(?<=[0-9０-９])─(?=[0-9０-９])")
_ELLIPSIS_RUN = re.compile(r"(?:\.{3,}|‥+|⋯+|・{3,}|…+)")
_FOOTNOTE_MARK = re.compile(r"[\[［]\d+[\]］]")
_IDEOGRAPHIC_SPACE = "\ue000"
_CONTENT_DROP = re.compile(
    r"[\s"
    r"。、！？…‥⋯・：；，．"
    r"―─—–−－〜～＊※★☆●○◆◇■□▲△▼▽"
    r"「」『』〈〉《》（）()\[\]【】〔〕〖〗｢｣"
    r"\"“”‘'"
    r".,!?;:]+"
)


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


def _widen_halfwidth_kana(text: str) -> str:
    """Turn halfwidth katakana into fullwidth, including dakuten."""

    parts: list[str] = []
    kana: list[str] = []

    def flush() -> None:
        if kana:
            parts.append(unicodedata.normalize("NFKC", "".join(kana)))
            kana.clear()

    for char in text:
        if "\uff61" <= char <= "\uff9f":
            kana.append(char)
        else:
            flush()
            parts.append(char)
    flush()
    return "".join(parts)


def _replace_ellipsis(match: re.Match[str]) -> str:
    token = match.group()
    if set(token) == {"…"} and len(token) >= 2:
        return token
    return "……"


def normalize(text: str) -> str:
    """Apply Japanese spacing and punctuation conventions."""

    cleaned = unescape(text).replace("\u200b", "").replace("\ufeff", "")
    cleaned = cleaned.replace("\xa0", " ")
    cleaned = _widen_halfwidth_kana(cleaned)
    # Keep a real fullwidth gap (見出しの「壁　目次」). Drop the indent later.
    cleaned = cleaned.replace("\u3000", _IDEOGRAPHIC_SPACE)
    cleaned = re.sub(r"[ \t\r\n\f\v]+", " ", cleaned).strip()
    cleaned = _SPACE_BETWEEN_JA.sub("", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT.sub(r"\1", cleaned)
    cleaned = _SPACE_AFTER_OPEN.sub(r"\1", cleaned)
    cleaned = cleaned.strip(_IDEOGRAPHIC_SPACE + " ")
    cleaned = cleaned.replace(_IDEOGRAPHIC_SPACE, "\u3000")
    cleaned = _DASH_RUN.sub("――", cleaned)
    cleaned = _DIGIT_BAR.sub("－", cleaned)
    cleaned = _ELLIPSIS_RUN.sub(_replace_ellipsis, cleaned)
    cleaned = cleaned.replace("～", "〜")
    cleaned = _widen_ascii_punct(cleaned)
    cleaned = _FOOTNOTE_MARK.sub("", cleaned)
    return cleaned.strip()


def _widen_ascii_punct(text: str) -> str:
    """Use fullwidth ！？ when the mark sits against Japanese letters."""

    chars = list(text)
    for index, char in enumerate(chars):
        if char not in "!?":
            continue
        previous = chars[index - 1] if index else ""
        following = chars[index + 1] if index + 1 < len(chars) else ""
        if _is_japanese_letter(previous) or _is_japanese_letter(following):
            chars[index] = "！" if char == "!" else "？"
    return "".join(chars)


def _is_japanese_letter(char: str) -> bool:
    if not char:
        return False
    code = ord(char)
    return (
        0x3040 <= code <= 0x30FF
        or 0x31F0 <= code <= 0x31FF
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or char in "々〻ゝゞー"
    )


def _preceding_ender(buf: list[str]) -> str:
    for char in reversed(buf):
        if char in ENDERS:
            return char
        if char in CLOSERS or char == " ":
            continue
        break
    return ""


def _ends_with_close_quote(buf: list[str]) -> bool:
    for char in reversed(buf):
        if char in CLOSE_QUOTES:
            return True
        if char in ENDERS or char in CLOSERS or char == " ":
            continue
        return False
    return False


def _continues_sentence(text: str, index: int, buf: list[str]) -> bool:
    """True when the ender is still inside the same Japanese sentence."""

    while index < len(text) and text[index] in " \u3000\t":
        index += 1
    if index >= len(text):
        return False
    rest = text[index:]
    if rest[0] in "、，":
        return True
    if not (rest.startswith("と") or rest.startswith("って")):
        return False
    for word in _NOT_QUOTATIVE:
        if rest.startswith(word):
            return False
    if _ends_with_close_quote(buf):
        return True
    return _preceding_ender(buf) in "！？"


def split_sentences(text: str) -> list[str]:
    """Split one paragraph into Japanese sentences."""

    sentences: list[str] = []
    buf: list[str] = []
    paren = 0
    index = 0
    length = len(text)

    def emit() -> None:
        sentence = "".join(buf).strip()
        buf.clear()
        if sentence:
            sentences.append(sentence)

    while index < length:
        char = text[index]
        buf.append(char)
        if char == "（":
            paren += 1
        elif char == "）":
            paren = max(0, paren - 1)
        # A period inside （） belongs to the aside, not a new sentence.
        if char not in ENDERS or paren:
            index += 1
            continue
        index += 1
        while index < length and text[index] in ENDERS:
            buf.append(text[index])
            index += 1
        while index < length and text[index] in CLOSERS:
            buf.append(text[index])
            index += 1
        if _continues_sentence(text, index, buf):
            continue
        emit()
        while index < length and text[index] in " \u3000\t":
            index += 1
    emit()
    return sentences


class _ParagraphExtractor(HTMLParser):
    """Collect visible block text, skipping furigana, notes, and headings metadata."""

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
    assert normalize("　そう、人々は  影を連れていた。") == "そう、人々は影を連れていた。"
    assert normalize("街とその不確かな壁\u3000目次") == "街とその不確かな壁\u3000目次"
    assert normalize("誰にも──邪魔されたくない。") == "誰にも――邪魔されたくない。"
    assert "─" not in normalize("誰にも──邪魔されたくない。")
    assert normalize("そう...なのか。") == "そう……なのか。"
    assert normalize("そう……なのか。") == "そう……なのか。"
    assert normalize("ﾒｼﾞｬｰ") == "メジャー"
    assert normalize("Just One of Those Things") == "Just One of Those Things"
    assert normalize("〒１６２─８７１１") == "〒１６２－８７１１"
    assert content_length("沈黙。") == 2
    assert content_length("――") == 0

    quoted = split_sentences("「どうすればそこに入れるんだろう？」ときみは言う。")
    assert quoted == ["「どうすればそこに入れるんだろう？」ときみは言う。"], quoted

    two = split_sentences(
        "「街は高い壁に囲まれていて、中に入るのはとてもむずかしい」ときみは言う。"
        "「出て行くことは更にむずかしい」"
    )
    assert two == [
        "「街は高い壁に囲まれていて、中に入るのはとてもむずかしい」ときみは言う。",
        "「出て行くことは更にむずかしい」",
    ], two

    speech = split_sentences("「ただ望めばいいのよ。でも諦めないで。」")
    assert speech == ["「ただ望めばいいのよ。", "でも諦めないで。」"], speech

    assert split_sentences("雨が降り、風が吹いた。") == ["雨が降り、風が吹いた。"]
    assert split_sentences("そう……なのか。") == ["そう……なのか。"]
    assert split_sentences("春だ。とにかく行こう。") == ["春だ。", "とにかく行こう。"]
    assert split_sentences("資格？と私は思った。") == ["資格？と私は思った。"]
    assert split_sentences("亡霊？\u3000と私は尋ねようとしたが、声は出なかった。") == [
        "亡霊？\u3000と私は尋ねようとしたが、声は出なかった。"
    ]
    assert split_sentences("春だ。\u3000とにかく行こう。") == ["春だ。", "とにかく行こう。"]
    aside = "手紙が書けるといい（ほんとうにそう思っています。心から。深い深い心の底から）。次だ。"
    assert split_sentences(aside) == [
        "手紙が書けるといい（ほんとうにそう思っています。心から。深い深い心の底から）。",
        "次だ。",
    ], split_sentences(aside)
    assert split_sentences("本当だろうか？とはいえ、今は違う。") == [
        "本当だろうか？",
        "とはいえ、今は違う。",
    ]
    assert split_sentences("「図書館」なのだろう。") == ["「図書館」なのだろう。"]
    assert split_sentences("彼は走った。しかし転んだ。") == ["彼は走った。", "しかし転んだ。"]
    assert split_sentences("「できない」、門衛は私にそう告げた。") == [
        "「できない」、門衛は私にそう告げた。"
    ]
    assert split_sentences("「こんにちは。」彼は言った。") == [
        "「こんにちは。」",
        "彼は言った。",
    ]
    assert split_sentences("「そう」「そうよ」と彼は言った。") == ["「そう」「そうよ」と彼は言った。"]
    paren = split_sentences("（万年筆の話だ。以来愛用した）。次の文。")
    assert paren == ["（万年筆の話だ。以来愛用した）。", "次の文。"], paren

    html = """
    <html><head><title>街</title></head><body>
      <p>　門衛は私を暖かい<ruby><rb>日向</rb><rt>ひなた</rt></ruby>の中に立たせた。</p>
      <p>影は<ruby><rb>怯</rb><rt>おび</rt><rb>え</rb><rt>え</rt></ruby>て震えた。私は影を棄てた。</p>
      <p class="note">この注は出さない。</p>
      <p>「影を預けるか」と門衛は告げた。</p>
    </body></html>
    """
    paragraphs = paragraphs_from_html(html)
    assert "ひなた" not in "".join(paragraphs), paragraphs
    assert paragraphs[0] == "門衛は私を暖かい日向の中に立たせた。", paragraphs
    assert "この注は出さない" not in "".join(paragraphs)
    sentences = [sentence for item in paragraphs for sentence in split_sentences(item)]
    lines, skipped = to_subtitle_lines(sentences, min_chars=4)
    texts = [line.split(":", 1)[1] for line in lines]
    assert texts == [
        "門衛は私を暖かい日向の中に立たせた。",
        "影は怯えて震えた。",
        "私は影を棄てた。",
        "「影を預けるか」と門衛は告げた。",
    ], texts
    assert skipped == 0
    assert all(not text.startswith(("。", "、", "」", "と門衛")) for text in texts)

    import io
    import tempfile

    epub_buffer = io.BytesIO()
    with zipfile.ZipFile(epub_buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0"?>
            <container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
              <rootfiles>
                <rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>
              </rootfiles>
            </container>""",
        )
        archive.writestr(
            "content.opf",
            """<?xml version="1.0"?>
            <package xmlns="http://www.idpf.org/2007/opf">
              <manifest>
                <item id="c1" href="chap.xhtml" media-type="application/xhtml+xml"/>
              </manifest>
              <spine><itemref idref="c1"/></spine>
            </package>""",
        )
        archive.writestr(
            "chap.xhtml",
            "<html><head><title>一</title></head><body>"
            "<p>　春だ。とにかく行こう。</p>"
            "<p>「本当？」と彼女は聞いた。</p>"
            "</body></html>",
        )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sample.epub"
        path.write_bytes(epub_buffer.getvalue())
        result = convert_epub(path, start_page=1, end_page=None, min_chars=1)
    got = [line.split(":", 1)[1] for line in result.lines]
    assert got == ["春だ。", "とにかく行こう。", "「本当？」と彼女は聞いた。"], got
    assert result.kept == 3

    pages = [Page(number=index, href=f"p{index}", title="") for index in range(1, 6)]
    chosen = select_pages(pages, start_page=3, end_page=4)
    assert [page.number for page in chosen] == [3, 4]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "把日语 EPUB 正文切成 000001:句子。"
            "按「。」「！」「？」断句，不在「、」「……」「――」处断开；"
            "「……。」と私は言った 保持为一句。短于指定字数的句子会跳过。"
            "中文请用 epub_to_subtitles.py。"
        ),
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
        default=1,
        help="少于此字数的句子直接跳过。标点、括号、省略号和破折号不计入。默认 1",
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
