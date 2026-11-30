"""音频类型校验（``W051``）。

拼错的 ``kind``（``"musci"``）以前会静默变成「非 music」：既不循环也不进 ducking，
用户听不出哪里不对，只觉得「配乐好像怪怪的」。这类错误必须在 ``validate`` 就说话。
"""
import unittest

from cutwright.schema import Shotlist, validate


def _shotlist(**audio):
    """造一条最小分镜表，只关心那段音频。"""
    raw = {
        "name": "kind-probe",
        "canvas": {"width": 320, "height": 180},
        "fps": 30,
        "video_segments": [{"file": "a.mp4", "src_dur": 2.0}],
        "audio_segments": [audio],
    }
    return Shotlist.from_dict(raw)


class AudioKindTest(unittest.TestCase):
    def test_known_kinds_are_quiet(self):
        for kind in ("music", "sfx", "vo"):
            with self.subTest(kind=kind):
                codes = [i.code for i in
                         validate(_shotlist(file="m.mp3", tl_dur=1.0, kind=kind))]
                self.assertNotIn("W051", codes)

    def test_unknown_kind_warns(self):
        issues = validate(_shotlist(file="m.mp3", tl_dur=1.0, kind="musci"))
        hits = [i for i in issues if i.code == "W051"]
        self.assertEqual(len(hits), 1, "拼错的 kind 必须报 W051：%r" % issues)
        self.assertEqual(hits[0].level, "warn")
        self.assertIn("musci", hits[0].message)
        self.assertIn("audio_segments[0]", str(hits[0]))

    def test_kind_is_normalised_and_reaches_the_timeline(self):
        """``" MUSIC "`` 该被当成 music——大小写与空格不该改变语义。"""
        shotlist = _shotlist(file="m.mp3", tl_dur=1.0, kind=" MUSIC ")
        self.assertEqual(shotlist.audio_segments[0].kind, "music")
        codes = [i.code for i in validate(shotlist)]
        self.assertNotIn("W051", codes)


if __name__ == "__main__":
    unittest.main()
