"""Run with python3 scripts/test_source_geometry.py (NumPy and FFmpeg 6+)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import proc
import render
import tracking


class SourceGeometry(unittest.TestCase):
    def test_display_size(self):
        for sar, rotation, expected in [
            ("1:1", 0, (120, 80)), ("N/A", 180, (120, 80)),
            ("2:1", 90, (80, 240)), ("1:2", -90, (80, 60)),
            ("0:1", 270, (80, 120)),
        ]:
            with self.subTest(sar=sar, rotation=rotation):
                stream = dict(width=120, height=80, sample_aspect_ratio=sar,
                              side_data_list=[{"rotation": rotation}])
                self.assertEqual(proc.display_size(stream), expected)

    def test_rotated_anamorphic_audio_video(self):
        ff = shutil.which("ffmpeg") or str(render.FFMPEG)
        fp = shutil.which("ffprobe") or str(proc.FFPROBE)
        with tempfile.TemporaryDirectory() as tmp, patch.object(proc, "FFPROBE", fp), \
                patch.object(render, "FFMPEG", ff), patch.object(tracking, "FFMPEG", ff):
            work = Path(tmp)
            source, rotated = work / "source.mp4", work / "rotated.mp4"
            subprocess.run([ff, "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=red:s=120x80:r=10,drawbox=x=60:y=0:w=60:h=80:c=blue:t=fill,setsar=2",
                            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2",
                            "-c:v", "libx264", "-c:a", "aac", source], check=True)
            subprocess.run([ff, "-loglevel", "error", "-display_rotation", "90", "-i", source,
                            "-c", "copy", rotated], check=True)
            info = proc.probe(rotated)
            size = info["width"], info["height"]
            self.assertEqual(size, (80, 240))
            frames = list(tracking._frames(rotated, 0.3, 0.2, *size, proc.Job()))
            frame = frames[0][1]  # BGR, blue at the top and red at the bottom
            self.assertEqual(frame.shape, (1920, 640, 3))
            self.assertGreater(frame[480, 320, 0], 200)
            self.assertGreater(frame[1440, 320, 2], 200)

            for segments in ([], [[0.2, 0.7], [1, 1.5]]):
                clip = dict(id="geometry", resolution="720p", format="landscape", start_s=0.2,
                            end_s=1.2, subtitle_on=0, segments=segments)
                out = work / "clip.mp4"
                render.render_clip(rotated, *size, clip, [], out, work, proc.Job())
                streams = json.loads(subprocess.check_output(
                    [fp, "-v", "error", "-show_streams", "-of", "json", out]))["streams"]
                video, audio = streams
                self.assertEqual(video["sample_aspect_ratio"], "1:1")
                self.assertEqual(audio["codec_type"], "audio")
                for stream in streams:
                    self.assertAlmostEqual(float(stream["duration"]), 1, delta=0.1)
                    self.assertAlmostEqual(float(stream["start_time"]), 0, delta=0.03)
                pixels = subprocess.check_output([ff, "-loglevel", "error", "-i", out, "-frames:v", "1",
                                                  "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
                frame = np.frombuffer(pixels, np.uint8).reshape(720, 1280, 3)
                # A 1:3 image covers x=520..759 in the letterboxed output.
                self.assertLess(frame[180, 510].max(), 15)
                self.assertGreater(frame[180, 530, 2], 200)
                self.assertGreater(frame[540, 750, 0], 200)
                self.assertLess(frame[540, 770].max(), 15)

            clip.update(format="gaming916", segments=[], gaming_crop=json.dumps({
                "mode": "manual", "facecam": [0, 0.67, 1, 0.33], "gameplay": [0, 0, 1, 0.33],
            }))
            render.render_clip(rotated, *size, clip, [], out, work, proc.Job())
            pixels = subprocess.check_output([ff, "-loglevel", "error", "-i", out, "-frames:v", "1",
                                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
            frame = np.frombuffer(pixels, np.uint8).reshape(1280, 720, 3)
            self.assertGreater(frame[256, 360, 0], 200)
            self.assertGreater(frame[900, 360, 2], 200)


if __name__ == "__main__":
    unittest.main()
