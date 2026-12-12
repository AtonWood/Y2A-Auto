# -*- coding: utf-8 -*-
"""超长视频分段工具（供分次投稿使用）。

B 站单个稿件硬限制：时长 ≤ 10 小时（普通账号单文件 ≤ 8GB）。
超过这个长度的视频在 task_manager 的上传阶段被切成若干段，
每段作为一条独立稿件提交。

切割用 ffmpeg 的 segment muxer + 流拷贝（-c copy），不重新编码：
  * 速度只受磁盘 IO 限制，十几 GB 的片子通常几分钟内完成；
  * 切点会吸附到最近的关键帧，因此单段实际时长可能比设定值略长几十秒，
    调用方必须自己留出安全余量（默认 9.95 小时 / 平台硬限 10 小时）。
"""

import glob
import math
import os
import shutil
import subprocess


def _resolve_binaries(logger=None):
    """优先用镜像内置 ffmpeg（/app/ffmpeg），退回 PATH 里的系统版本。"""
    ffmpeg_bin = None
    ffprobe_bin = None
    try:
        from modules.ffmpeg_manager import get_ffmpeg_path, get_ffprobe_path

        ffmpeg_bin = get_ffmpeg_path(logger=logger)
        if ffmpeg_bin:
            ffprobe_bin = get_ffprobe_path(ffmpeg_path=ffmpeg_bin, logger=logger)
    except Exception:
        pass
    if not ffmpeg_bin:
        ffmpeg_bin = shutil.which('ffmpeg')
    if not ffprobe_bin:
        ffprobe_bin = shutil.which('ffprobe')
    return ffmpeg_bin, ffprobe_bin


def probe_duration(video_path, logger=None):
    """返回视频时长（秒，float）；探测失败返回 None。"""
    _, ffprobe_bin = _resolve_binaries(logger)
    if not ffprobe_bin or not os.path.exists(video_path):
        return None
    cmd = [ffprobe_bin, '-v', 'quiet', '-print_format', 'json', '-show_format', video_path]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=60,
        )
        if result.returncode != 0:
            return None
        import json

        data = json.loads(result.stdout or '{}')
        duration = float((data.get('format') or {}).get('duration') or 0)
        return duration if duration > 0 else None
    except Exception:
        return None


def _cleanup_old_parts(pattern, logger=None):
    removed = 0
    for path in glob.glob(pattern):
        try:
            os.remove(path)
            removed += 1
        except OSError as exc:
            if logger:
                logger.warning(f"清理旧分段文件失败 {path}: {exc}")
    return removed


def split_video(video_path, max_part_seconds, logger=None):
    """把超长视频按等时长切成若干段（流拷贝，不重编码）。

    Args:
        video_path: 源视频路径。
        max_part_seconds: 单段时长上限（秒）。总时长不超过它时直接返回 []。
        logger: 可选 logger。

    Returns:
        [{'index': 1, 'path': ..., 'duration': ..., 'start': 0.0}, ...]
        按顺序排列；失败时返回 []（调用方回退整段上传）。
    """
    if not video_path or not os.path.exists(video_path):
        return []
    try:
        max_part_seconds = int(max_part_seconds)
    except (TypeError, ValueError):
        return []
    if max_part_seconds <= 0:
        return []

    total = probe_duration(video_path, logger)
    if not total:
        if logger:
            logger.warning(f"无法获取视频时长，跳过分段: {video_path}")
        return []
    if total <= max_part_seconds:
        return []

    ffmpeg_bin, ffprobe_bin = _resolve_binaries(logger)
    if not ffmpeg_bin:
        if logger:
            logger.error("未找到 ffmpeg，无法分段")
        return []

    # 均分：12 小时的片子切成 2 段各 6 小时，而不是 9.5 + 2.5。
    part_count = max(2, int(math.ceil(total / float(max_part_seconds))))
    per_part_seconds = total / float(part_count)
    segment_seconds = max(1, int(math.ceil(per_part_seconds)))

    out_dir = os.path.dirname(video_path) or '.'
    stem, ext = os.path.splitext(os.path.basename(video_path))
    if not ext:
        ext = '.mp4'
    pattern = os.path.join(out_dir, f'{stem}__part%03d{ext}')

    _cleanup_old_parts(os.path.join(out_dir, f'{stem}__part*{ext}'), logger)

    cmd = [
        ffmpeg_bin,
        '-hide_banner',
        '-nostdin',
        '-y',
        '-i', video_path,
        '-map', '0:v:0',
        '-map', '0:a?',
        '-c', 'copy',
        '-f', 'segment',
        '-segment_time', str(segment_seconds),
        '-segment_start_number', '1',
        '-reset_timestamps', '1',
        '-avoid_negative_ts', 'make_zero',
        pattern,
    ]
    if logger:
        logger.info(
            f"开始分段：总时长 {total / 3600:.2f} 小时 → {part_count} 段，"
            f"每段约 {segment_seconds / 3600:.2f} 小时（流拷贝）"
        )

    timeout_seconds = max(1800, int(total * 0.25))
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        if logger:
            logger.error(f"分段超时（>{timeout_seconds}s）: {video_path}")
        return []
    except Exception as exc:
        if logger:
            logger.error(f"分段执行异常: {exc}")
        return []

    if result.returncode != 0:
        tail = (result.stderr or '').strip().splitlines()[-5:]
        if logger:
            logger.error(f"分段失败（ffmpeg 返回 {result.returncode}）：" + ' | '.join(tail))
        return []

    part_paths = sorted(glob.glob(os.path.join(out_dir, f'{stem}__part*{ext}')))
    if len(part_paths) < 2:
        if logger:
            logger.error(f"分段结果异常：只得到 {len(part_paths)} 个文件")
        _cleanup_old_parts(os.path.join(out_dir, f'{stem}__part*{ext}'), logger)
        return []

    parts = []
    offset = 0.0
    for index, path in enumerate(part_paths, 1):
        duration = probe_duration(path, logger) if ffprobe_bin else None
        if duration is None:
            duration = float(segment_seconds)
        if logger and duration > max_part_seconds:
            logger.warning(
                f"第 {index} 段时长 {duration / 3600:.2f} 小时超过设定上限 "
                f"{max_part_seconds / 3600:.2f} 小时（关键帧吸附导致），上传可能被平台拒绝"
            )
        parts.append({'index': index, 'path': path, 'duration': duration, 'start': offset})
        offset += duration

    if logger:
        summary = '；'.join(
            f"第{p['index']}段 {p['duration'] / 60:.1f} 分钟" for p in parts
        )
        logger.info(f"分段完成：{summary}")
    return parts