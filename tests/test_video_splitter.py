# -*- coding: utf-8 -*-
"""modules.video_splitter 分段决策与 ffmpeg 命令构造的单元测试。

不依赖真实 ffmpeg：probe_duration 与 subprocess.run 都被替换掉，
只校验「什么时候分段、分几段、命令怎么下、结果怎么聚合」。
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules import video_splitter


class _FakeCompleted(object):
    def __init__(self, returncode=0, stderr=''):
        self.returncode = returncode
        self.stdout = ''
        self.stderr = stderr


class SplitVideoTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='split-test-')
        self.video = os.path.join(self.tmpdir, 'long.mp4')
        with open(self.video, 'wb') as fh:
            fh.write(b'fake')

    def tearDown(self):
        for name in os.listdir(self.tmpdir):
            try:
                os.remove(os.path.join(self.tmpdir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.tmpdir)
        except OSError:
            pass

    def _run(self, total_seconds, max_part_seconds, part_count_written=None, returncode=0):
        """跑一次 split_video，ffmpeg 用假实现按 pattern 写出分段文件。"""
        captured = {}

        def fake_run(cmd, **kwargs):
            captured['cmd'] = cmd
            pattern = cmd[-1]
            count = part_count_written
            if count is None:
                count = max(2, -(-int(total_seconds) // int(max_part_seconds)))
            for i in range(1, count + 1):
                path = pattern.replace('%03d', '%03d' % i)
                with open(path, 'wb') as fh:
                    fh.write(b'part')
            return _FakeCompleted(returncode=returncode, stderr='boom' if returncode else '')

        # 第一段：源文件时长；后续：每个分段文件探测出的时长。
        durations = [float(total_seconds)]

        def fake_probe(path, logger=None):
            if path == self.video:
                return durations[0]
            return float(total_seconds) / max(2, -(-int(total_seconds) // int(max_part_seconds)))

        with mock.patch.object(video_splitter, 'probe_duration', side_effect=fake_probe), \
                mock.patch.object(video_splitter, '_resolve_binaries', return_value=('/usr/bin/ffmpeg', '/usr/bin/ffprobe')), \
                mock.patch.object(video_splitter.subprocess, 'run', side_effect=fake_run):
            parts = video_splitter.split_video(self.video, max_part_seconds)
        return parts, captured

    def test_short_video_not_split(self):
        # 5 小时 < 9.95 小时：不分段，直接返回空列表让调用方整段上传。
        parts, captured = self._run(total_seconds=5 * 3600, max_part_seconds=9.95 * 3600)
        self.assertEqual(parts, [])
        self.assertNotIn('cmd', captured)

    def test_unknown_duration_not_split(self):
        with mock.patch.object(video_splitter, 'probe_duration', return_value=None):
            self.assertEqual(video_splitter.split_video(self.video, 9.95 * 3600), [])

    def test_invalid_max_seconds_not_split(self):
        self.assertEqual(video_splitter.split_video(self.video, 0), [])
        self.assertEqual(video_splitter.split_video(self.video, -10), [])

    def test_twelve_hours_split_evenly_in_two(self):
        # 12 小时 / 9.95 小时 → 2 段，每段 6 小时（均分，不是 9.95 + 2.05）。
        parts, captured = self._run(total_seconds=12 * 3600, max_part_seconds=9.95 * 3600)
        self.assertEqual(len(parts), 2)
        self.assertEqual([p['index'] for p in parts], [1, 2])
        self.assertAlmostEqual(parts[0]['start'], 0.0)
        self.assertAlmostEqual(parts[1]['start'], 6 * 3600, delta=1.0)

        cmd = captured['cmd']
        segment_seconds = int(cmd[cmd.index('-segment_time') + 1])
        self.assertEqual(segment_seconds, 6 * 3600)
        # 必须是流拷贝，不能重编码。
        self.assertEqual(cmd[cmd.index('-c') + 1], 'copy')
        self.assertIn('segment', cmd)
        self.assertTrue(cmd[-1].endswith('long__part%03d.mp4'))

    def test_twenty_hours_split_in_three(self):
        parts, _ = self._run(total_seconds=20 * 3600, max_part_seconds=9.95 * 3600)
        self.assertEqual(len(parts), 3)
        for part in parts:
            self.assertLessEqual(part['duration'], 9.95 * 3600)

    def test_ffmpeg_failure_returns_empty(self):
        parts, _ = self._run(total_seconds=12 * 3600, max_part_seconds=9.95 * 3600, returncode=1)
        self.assertEqual(parts, [])

    def test_single_part_result_treated_as_failure(self):
        # ffmpeg 只吐出一个文件说明切点没生效，回退整段上传而不是把半截当分段。
        parts, _ = self._run(total_seconds=12 * 3600, max_part_seconds=9.95 * 3600, part_count_written=1)
        self.assertEqual(parts, [])

    def test_old_parts_cleaned_before_split(self):
        stale = os.path.join(self.tmpdir, 'long__part001.mp4')
        with open(stale, 'wb') as fh:
            fh.write(b'stale')
        parts, _ = self._run(total_seconds=12 * 3600, max_part_seconds=9.95 * 3600)
        self.assertEqual(len(parts), 2)
        # 旧分段数量与新分段不一致时不能残留脏文件：新生成的 2 段都在。
        self.assertTrue(all(os.path.exists(p['path']) for p in parts))


if __name__ == '__main__':
    unittest.main()