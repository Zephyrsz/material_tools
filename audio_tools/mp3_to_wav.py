#!/usr/bin/env python3
"""Convert one MP3 file to WAV (PCM) with ffmpeg."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

CODEC_BY_BIT_DEPTH = {
    16: "pcm_s16le",
    24: "pcm_s24le",
    32: "pcm_s32le",
}


class ConvertError(Exception):
    """The input cannot be converted, or ffmpeg failed."""


@dataclass(frozen=True)
class ConvertResult:
    """Paths and the ffmpeg settings used for one conversion."""

    source: Path
    output: Path
    sample_rate: int | None
    channels: int | None
    bit_depth: int


def default_output_path(source: Path) -> Path:
    """Write ``raw/name.mp3`` to the sibling ``output/name.wav``."""

    wav_name = source.with_suffix(".wav").name
    if source.parent.name == "raw":
        return source.parent.parent / "output" / wav_name
    return source.with_suffix(".wav")


def convert_mp3_to_wav(
    source: Path,
    output: Path | None = None,
    *,
    sample_rate: int | None = None,
    channels: int | None = None,
    bit_depth: int = 16,
    overwrite: bool = False,
    ffmpeg: str = "ffmpeg",
) -> ConvertResult:
    """Decode ``source`` to a PCM WAV file and return the written path."""

    source = source.expanduser().resolve()
    if not source.is_file():
        raise ConvertError(f"找不到文件：{source}")
    if source.suffix.lower() != ".mp3":
        raise ConvertError(f"输入不是 MP3：{source.name}")

    codec = CODEC_BY_BIT_DEPTH.get(bit_depth)
    if codec is None:
        raise ConvertError("位深只支持 16、24、32")
    if sample_rate is not None and sample_rate < 1:
        raise ConvertError("采样率必须是正整数")
    if channels is not None and channels not in (1, 2):
        raise ConvertError("声道只支持 1（单声道）或 2（立体声）")

    destination = (output or default_output_path(source)).expanduser().resolve()
    if destination == source:
        raise ConvertError("输出路径不能和输入文件相同")
    if destination.exists() and not overwrite:
        raise ConvertError(f"输出已存在：{destination}。加上 --overwrite 覆盖")
    if destination.suffix.lower() != ".wav":
        raise ConvertError(f"输出需要是 .wav 文件：{destination.name}")

    ffmpeg_path = shutil.which(ffmpeg)
    if ffmpeg_path is None:
        raise ConvertError("找不到 ffmpeg。请先安装后再转换")

    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [ffmpeg_path, "-hide_banner", "-loglevel", "error"]
    command.append("-y" if overwrite else "-n")
    command.extend(["-i", str(source), "-vn", "-c:a", codec])
    if sample_rate is not None:
        command.extend(["-ar", str(sample_rate)])
    if channels is not None:
        command.extend(["-ac", str(channels)])
    command.append(str(destination))

    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        message = f"转换失败：{source.name}"
        if detail:
            message = f"{message}\n{detail}"
        raise ConvertError(message)
    if not destination.is_file() or destination.stat().st_size < 44:
        raise ConvertError(f"没有写出有效的 WAV：{destination}")

    return ConvertResult(
        source=source,
        output=destination,
        sample_rate=sample_rate,
        channels=channels,
        bit_depth=bit_depth,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把一个 MP3 文件转换成 WAV（PCM）。")
    parser.add_argument("mp3", nargs="?", type=Path, help="输入 MP3 路径")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="输出 WAV 路径。默认写到与 raw 同级的 output 目录，文件名不变、扩展名为 .wav",
    )
    parser.add_argument("--sample-rate", type=int, help="重采样，例如 44100 或 16000。省略则保持原采样率")
    parser.add_argument("--channels", type=int, choices=(1, 2), help="1 为单声道，2 为立体声。省略则保持原声道")
    parser.add_argument(
        "--bit-depth",
        type=int,
        choices=tuple(CODEC_BY_BIT_DEPTH),
        default=16,
        help="PCM 位深。默认 16",
    )
    parser.add_argument("--overwrite", action="store_true", help="输出文件已存在时覆盖")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg 可执行文件。默认从 PATH 查找")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mp3 is None:
        print("请提供 MP3 路径", file=sys.stderr)
        return 2
    try:
        result = convert_mp3_to_wav(
            args.mp3,
            args.output,
            sample_rate=args.sample_rate,
            channels=args.channels,
            bit_depth=args.bit_depth,
            overwrite=args.overwrite,
            ffmpeg=args.ffmpeg,
        )
    except ConvertError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"写入 {result.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
