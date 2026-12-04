# book_tools

把 EPUB 正文切成字幕行，一行一句，形如 `000001:句子`。中文和日文各用一个脚本。在仓库根目录执行，需要 Python 3。

页码是 EPUB 阅读顺序里的文档序号，从 1 开始，不是纸书页码。不写 `-o` 时，结果覆盖 `book_tools/out/<书名>/transcript_utf8.txt`。只写 `--list-pages` 时只列页码，不改文件；再加上 `--start-page` 或 `--end-page` 就会按该范围重新生成并覆盖。

## 中文

```bash
python3 book_tools/epub_to_subtitles.py --list-pages book_tools/raw/兰贝斯的丽莎.epub

python3 book_tools/epub_to_subtitles.py book_tools/raw/兰贝斯的丽莎.epub \
  --start-page 4 --end-page 6
```

按 `。！？…` 断句。标点和空白不计入字数，默认跳过不足 4 字的句子。上面第二条会覆盖 `book_tools/out/兰贝斯的丽莎/transcript_utf8.txt`。

## 日文

```bash
python3 book_tools/epub_to_subtitles_ja.py --list-pages "book_tools/raw/街とその不確かな壁.epub"

python3 book_tools/epub_to_subtitles_ja.py --list-pages --start-page 10 \
  "book_tools/raw/街とその不確かな壁.epub"
```

按 `。！？` 断句，不在 `、`、`……`、`――` 处断开。`「……。」と私は言った。` 保持为一句。振假名会去掉。默认 `--min-chars 1`，短句保留。上面第二条从第 10 页起重新生成，并覆盖 `book_tools/out/街とその不確かな壁/transcript_utf8.txt`。

## 自测

```bash
python3 book_tools/epub_to_subtitles.py --self-test
python3 book_tools/epub_to_subtitles_ja.py --self-test
```
