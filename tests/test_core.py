"""核心链路测试：schema → timeline → planner → qc → cli。

这些用例一条 ffmpeg 都不用跑，所以永远能在 CI 里跑。真渲染的用例在
``test_ffmpeg_backend.py``（那个会 skip）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest

from . import tmpdir

from cutwright import Shotlist, cli, planner, qc
from cutwright.schema import validate
from cutwright.timeline import Timeline, TimelineError


def _mini_shotlist(**over):
    base = {
        "name": "mini",
        "canvas": {"width": 1080, "height": 1920},
        "fps": 30,
        "video_segments": [
            {"file": "a.mp4", "src_start": 0.0, "src_dur": 2.0},
            {"file": "b.mp4", "src_start": 1.0, "src_dur": 3.0},
            {"file": "c.mp4", "src_start": 0.0, "src_dur": 1.5, "speed": 1.5},
        ],
        "text_segments": [
            {"text": "开头|第一个关键词", "tl_start": 0.2, "tl_dur": 1.8,
             "style": "caption"},
        ],
        "vo_segments": [
            {"text": "旁白不该出现在画面上", "tl_start": 0.5, "tl_dur": 2.0,
             "style": "vo_hidden"},
        ],
        "styles": {
            "caption": {"font_height_px": 145, "bottom_margin_px": 520,
                        "max_chars_per_line": 10},
            "vo_hidden": {"invisible": True},
        },
    }
    base.update(over)
    return Shotlist.from_dict(base)


class TestSchema(unittest.TestCase):
    def test_unknown_fields_survive_roundtrip(self):
        """用户自定义键不能被吃掉——同一个文件还要喂给别的工具。"""
        sl = Shotlist.from_dict({
            "name": "x", "note": "我自己加的备注", "tags": ["a"],
            "video_segments": [{"file": "a.mp4", "src_dur": 1.0, "shot": 7}],
        })
        out = sl.to_dict()
        self.assertEqual(out["note"], "我自己加的备注")
        self.assertEqual(out["tags"], ["a"])

    def test_segment_accepts_src_alias_and_end(self):
        """``src`` 与 ``src_end`` 两种写法都要认，手写分镜表容错第一。"""
        sl = Shotlist.from_dict({"video_segments": [
            {"src": "a.mp4", "src_start": 1.0, "src_end": 4.0}]})
        self.assertEqual(sl.video_segments[0].file, "a.mp4")
        self.assertAlmostEqual(sl.video_segments[0].src_dur, 3.0)

    def test_keyword_split(self):
        sl = Shotlist.from_dict({"text_segments": [
            {"text": "前半|关键词", "tl_dur": 1}]})
        seg = sl.text_segments[0]
        self.assertEqual(seg.head, "前半")
        self.assertEqual(seg.keyword, "关键词")

    def test_validate_e01x(self):
        sl = Shotlist.from_dict({"video_segments": [
            {"file": "", "src_dur": 0.0}]})
        codes = {i.code for i in validate(sl)}
        self.assertIn("E011", codes)
        self.assertIn("E012", codes)

    def test_validate_style_reference(self):
        sl = _mini_shotlist()
        sl.text_segments[0].style = "不存在的样式"
        issues = [i for i in validate(sl) if i.code == "E031"]
        self.assertEqual(len(issues), 1)

    def test_validate_file_check(self):
        sl = _mini_shotlist()
        with tmpdir("case") as tmp:
            sl.material_dir = tmp
            codes = {i.code for i in validate(sl, check_files=True)}
            self.assertIn("E017", codes)   # 三个素材都不存在

    def test_total_duration_drift_warning(self):
        sl = _mini_shotlist(total_duration=100.0)
        self.assertIn("W020", {i.code for i in validate(sl)})

    def test_image_in_video_segments_needs_still_flag(self):
        """图片没写 still 时后端按视频读，只出 1 帧——必须在 validate 就拦住。"""
        sl = Shotlist.from_dict({"video_segments": [
            {"file": "frame.png", "src_dur": 1.5}]})
        issues = [i for i in validate(sl) if i.code == "E061"]
        self.assertEqual(len(issues), 1)
        self.assertIn("still", issues[0].message)

        sl.video_segments[0].still = True
        self.assertNotIn("E061", {i.code for i in validate(sl)})

    def test_still_flag_on_a_video_is_only_a_warning(self):
        sl = Shotlist.from_dict({"video_segments": [
            {"file": "clip.mp4", "src_dur": 1.5, "still": True}]})
        codes = {i.code for i in validate(sl)}
        self.assertIn("W044", codes)
        self.assertNotIn("E061", codes)

    def test_audio_and_overlay_placed_after_the_end(self):
        """放在片尾之后的音乐/贴纸等于没加：渲得出来、体检也过，必须提醒。"""
        sl = Shotlist.from_dict({
            "video_segments": [{"file": "a.mp4", "src_dur": 3.0}],
            "audio_segments": [{"file": "bgm.mp3", "tl_start": 10.0, "tl_dur": 2.0}],
            "image_overlays": [{"file": "logo.png", "tl_start": 2.5, "tl_dur": 2.0}],
        })
        issues = {i.code: i for i in validate(sl)}
        self.assertIn("W045", issues)          # 音乐永远不会响
        self.assertIn("W048", issues)          # 贴纸超出片尾，会被截断

    def test_zero_length_audio_is_an_error(self):
        sl = Shotlist.from_dict({
            "video_segments": [{"file": "a.mp4", "src_dur": 3.0}],
            "audio_segments": [{"file": "bgm.mp3", "tl_start": 0.0, "tl_dur": 0.0}],
        })
        self.assertIn("E052", {i.code for i in validate(sl)})

    def test_long_text_on_small_canvas_is_an_error(self):
        """小画布 + 大字号 + 长文案：渲染器会把字裁掉，体检必须先说。"""
        long_text = ("郑州奥体中心的水世界今天开园了，早上六点就开始排队，"
                     "航拍看到人潮从东门一直排到停车场，这是今年夏天最热闹的一天")
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": long_text, "tl_start": 0.2, "tl_dur": 1.8,
                            "style": "caption"}],
            styles={"caption": {"font_height_px": 145}},
        )
        issues = [i for i in validate(doc) if i.code == "E062"]
        self.assertEqual(len(issues), 1)
        message = issues[0].message
        self.assertIn("行", message)                 # 说出折成了几行
        self.assertIn("font_height_px", message)     # 给出能改的旋钮
        self.assertIn("max_chars_per_line", message)

    def test_text_that_fits_has_no_overflow_issue(self):
        """字号合适就不该报——不能一有文字就拦。"""
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": "郑州奥体中心今天开园", "tl_start": 0.2,
                            "tl_dur": 1.8, "style": "caption"}],
            styles={"caption": {"font_height_px": 48}},
        )
        codes = {i.code for i in validate(doc)}
        self.assertNotIn("E062", codes)
        self.assertNotIn("W050", codes)

    def test_text_nearly_filling_the_canvas_warns(self):
        """占掉画布 88% 以上就警告：还没被切，但再多几个字就切了。"""
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": "字" * 50, "tl_start": 0.2,
                            "tl_dur": 1.8, "style": "caption"}],
            styles={"caption": {"font_height_px": 80}},
        )
        codes = {i.code for i in validate(doc)}
        self.assertIn("W050", codes)
        self.assertNotIn("E062", codes)

    def test_estimate_matches_the_renderer(self):
        """估算与真渲染必须同一套口径——分叉了体检就会说谎。"""
        from cutwright.schema import Canvas, TextStyle, _chars_per_line, estimate_text_block
        from cutwright.text import _chars_that_fit

        style = TextStyle(font_height_px=100)
        canvas = Canvas(width=540, height=960)
        self.assertEqual(_chars_that_fit(style, canvas.width),
                         _chars_per_line(style, canvas.width))
        lines, block_h = estimate_text_block("字" * 30, style, canvas)
        self.assertEqual(lines, 8)      # 每行 4 个字 → 30 字要 8 行
        self.assertGreater(block_h, 900)

    def test_bottom_margin_that_pushes_text_off_the_top(self):
        """块本身放得下、但贴底边距太大把它顶出画布——切的是字头。"""
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": "字" * 20, "tl_start": 0.2, "tl_dur": 1.8,
                            "style": "caption"}],
            styles={"caption": {"font_height_px": 100, "bottom_margin_px": 520}},
        )
        issues = [i for i in validate(doc) if i.code == "E062"]
        self.assertEqual(len(issues), 1)
        self.assertIn("上边切掉", issues[0].message)

    def test_rotated_text_that_runs_off_the_side_is_an_error(self):
        """花字斜着放：块转过之后变宽，左右两侧会被画布切掉。

        旋转是 ``expand=True`` 的，外接框比正着放时大——只算正着的那块
        （只有上下越界才报）就会漏掉这种「左右被削」。
        """
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": "字" * 30, "tl_start": 0.2, "tl_dur": 1.8,
                            "style": "caption"}],
            styles={"caption": {"font_height_px": 60, "rotation_deg": 30}},
        )
        issues = [i for i in validate(doc) if i.code == "E062"]
        self.assertEqual(len(issues), 1)
        message = issues[0].message
        self.assertIn("右边切掉", message)
        self.assertIn("旋转 30°", message)

    def test_rotated_text_that_fits_is_fine(self):
        """同样的旋转角度、短一点的字，就不该拦。"""
        doc = _mini_shotlist(
            canvas={"width": 540, "height": 960},
            text_segments=[{"text": "开园了", "tl_start": 0.2, "tl_dur": 1.8,
                            "style": "caption"}],
            styles={"caption": {"font_height_px": 60, "rotation_deg": 30}},
        )
        codes = {i.code for i in validate(doc)}
        self.assertNotIn("E062", codes)

    def test_rotated_extent_is_the_bounding_box(self):
        """旋转 45° 的外接框：两条边都变成 (w+h)/√2。"""
        from cutwright.schema import rotated_extent

        width, height = rotated_extent(100.0, 40.0, 45.0)
        expected = (100.0 + 40.0) * (2 ** 0.5) / 2
        self.assertAlmostEqual(width, expected, places=3)
        self.assertAlmostEqual(height, expected, places=3)
        # 不转就一点不变
        self.assertEqual(rotated_extent(100.0, 40.0, 0.0), (100.0, 40.0))


class TestTimeline(unittest.TestCase):
    def test_sequential_tl_start(self):
        """不写 tl_start 时按顺序首尾相接，并且变速要参与计算。"""
        tl = Timeline.from_shotlist(_mini_shotlist())
        self.assertEqual([c.index for c in tl.clips], [0, 1, 2])
        self.assertAlmostEqual(tl.clips[0].tl_start, 0.0)
        self.assertAlmostEqual(tl.clips[1].tl_start, 2.0)
        self.assertAlmostEqual(tl.clips[2].tl_start, 5.0)
        # 第三镜 1.5s 素材 1.5 倍速 → 时间线上只占 1.0s
        self.assertAlmostEqual(tl.clips[2].tl_dur, 1.0)
        self.assertAlmostEqual(tl.duration, 6.0)

    def test_explicit_tl_start_kept(self):
        sl = _mini_shotlist()
        sl.video_segments[1].tl_start = 4.0
        tl = Timeline.from_shotlist(sl, strict=False)
        self.assertAlmostEqual(tl.clips[1].tl_start, 4.0)

    def test_text_and_vo_classified(self):
        tl = Timeline.from_shotlist(_mini_shotlist())
        self.assertEqual(len(tl.texts), 2)
        vis = {t.role: t.visible for t in tl.texts}
        self.assertTrue(vis["text"])
        self.assertFalse(vis["vo"])

    def test_strict_raises_on_error(self):
        sl = _mini_shotlist()
        sl.video_segments[0].src_dur = 0.0
        with self.assertRaises(TimelineError):
            Timeline.from_shotlist(sl)

    def test_summary_shape(self):
        s = Timeline.from_shotlist(_mini_shotlist()).summary()
        for key in ("duration", "shots", "avg_shot", "texts", "vo_segments"):
            self.assertIn(key, s)
        self.assertEqual(s["shots"], 3)
        self.assertEqual(s["vo_segments"], 1)

    def test_frames_roundtrip(self):
        tl = Timeline.from_shotlist(_mini_shotlist())
        self.assertEqual(tl.frames(2.0), 60)
        self.assertAlmostEqual(tl.seconds(60), 2.0)


class TestPlanner(unittest.TestCase):
    def test_default_styles_scale_with_canvas(self):
        """字号随画布等比放大，但落在实测标定的整数像素上，所以按比例断言。"""
        small = planner.default_styles(__import__("cutwright").Canvas(1080, 1920))
        big = planner.default_styles(__import__("cutwright").Canvas(2160, 3840))
        for role, style in small.items():
            self.assertAlmostEqual(big[role].font_height_px,
                                   style.font_height_px * 2,
                                   delta=style.font_height_px * 0.05,
                                   msg=f"{role} 没有按画布等比放大")
        # 1080 画布上字幕必须放得下：72px 字号 × 14 字不进 1080 宽就该被折行逻辑接管
        self.assertLess(small["caption"].font_height_px, 90)

    def test_normalize_fills_gaps(self):
        sl = _mini_shotlist()
        sl.video_segments[1].tl_start = 9.0     # 故意留空档
        out, actions = planner.normalize_shotlist(sl, trust_existing=False)
        self.assertAlmostEqual(out.video_segments[1].tl_start, 2.0)
        self.assertTrue(actions)

    def test_fit_shrinks_to_target(self):
        sl = _mini_shotlist()
        out, rep = planner.fit_duration(sl, 4.0)
        self.assertTrue(rep.ok, rep.messages)
        self.assertAlmostEqual(out.video_duration(), 4.0, delta=0.1)

    def test_fit_respects_min_shot(self):
        """镜头太短就别再缩了，宁可报偏差也不要产出 0.2s 的闪帧。"""
        sl = _mini_shotlist()
        out, rep = planner.fit_duration(sl, 0.5, min_shot=0.8)
        self.assertFalse(rep.ok)
        for seg in out.video_segments:
            self.assertGreaterEqual(seg.src_dur, 0.8 - 1e-6)

    def test_fit_speed_strategy(self):
        sl = _mini_shotlist()
        out, rep = planner.fit_duration(sl, 8.0, strategy="speed")
        self.assertLess(out.video_segments[0].speed, 1.0)   # 拉长 → 减速
        self.assertAlmostEqual(out.video_duration(), 8.0, delta=0.2)


class TestQc(unittest.TestCase):
    def _tl(self):
        return Timeline.from_shotlist(_mini_shotlist())

    def test_gap_detected(self):
        sl = _mini_shotlist()
        sl.video_segments[1].tl_start = 5.0
        tl = Timeline.from_shotlist(sl, strict=False)
        report = qc.check_timeline(tl)
        self.assertFalse(report.ok)
        names = {c.name for c in report.failed}
        self.assertIn("no_gaps", names)

    def test_overlap_detected(self):
        sl = _mini_shotlist()
        sl.video_segments[1].tl_start = 0.5
        tl = Timeline.from_shotlist(sl, strict=False)
        self.assertIn("no_overlaps", {c.name for c in qc.check_timeline(tl).failed})

    def test_visible_vo_is_error(self):
        sl = _mini_shotlist()
        sl.styles["vo_hidden"].invisible = False
        tl = Timeline.from_shotlist(sl, strict=False)
        report = qc.check_timeline(tl)
        self.assertIn("vo_hidden", {c.name for c in report.failed})

    def test_missing_source_detected(self):
        sl = _mini_shotlist()
        sl.material_dir = "C:/nope/definitely/not/here"
        tl = Timeline.from_shotlist(sl, strict=False)
        self.assertIn("sources_exist", {c.name for c in qc.check_timeline(tl).failed})

    def test_clean_timeline_passes(self):
        with tmpdir("case") as tmp:
            sl = _mini_shotlist()
            sl.material_dir = tmp
            for name in ("a.mp4", "b.mp4", "c.mp4"):
                with open(os.path.join(tmp, name), "wb") as fh:
                    fh.write(b"0")
            tl = Timeline.from_shotlist(sl, strict=False)
            report = qc.check_timeline(tl)
            self.assertTrue(report.ok, [c.name for c in report.failed])

    def test_render_missing_file(self):
        report = qc.check_render("C:/nope/x.mp4")
        self.assertFalse(report.ok)
        self.assertEqual(report.failed[0].name, "file_exists")


class TestCli(unittest.TestCase):
    def _run(self, argv):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            code = cli.main(argv)
        return code, buf_out.getvalue(), buf_err.getvalue()

    def test_init_then_validate_and_plan(self):
        with tmpdir("case") as tmp:
            code, out, _ = self._run(["init", tmp, "--name", "t", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertTrue(os.path.exists(payload["shotlist"]))

            code, out, _ = self._run(["validate", payload["shotlist"]])
            self.assertEqual(code, 0, out)

            code, out, _ = self._run(["plan", payload["shotlist"], "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["summary"]["shots"], 3)

    def test_validate_json_on_error(self):
        with tmpdir("case") as tmp:
            path = os.path.join(tmp, "bad.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"video_segments": []}, fh)
            code, out, _ = self._run(["validate", path, "--json"])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

    def test_plan_target_fits(self):
        with tmpdir("case") as tmp:
            code, out, _ = self._run(["init", tmp, "--json"])
            shotlist = json.loads(out)["shotlist"]
            code, out, _ = self._run(["plan", shotlist, "--target", "6", "--json"])
            self.assertEqual(code, 0)
            rep = json.loads(out)["report"]
            self.assertTrue(rep["ok"], rep)

    def test_backends_json(self):
        code, out, _ = self._run(["backends", "--json"])
        self.assertEqual(code, 0)
        names = {b["name"] for b in json.loads(out)}
        self.assertIn("ffmpeg", names)

    def test_unknown_command_exit_2(self):
        code, _, _ = self._run(["nope"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
