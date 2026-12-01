"""锁住 CLI 的对外契约：``--json`` 的字段与退出码。

为什么值得单独一个测试文件：技能里的 ``scripts/verify.py`` 与外面可能有的
CI/自动化都靠这两样东西判成败。字段改名、退出码从 1 变 2，都不会让任何
单元测试变红——但会让调用方静默跑错分支。所以这里逐字段断言。

约定（README 与 SKILL.md 里都写了）：

* 退出码 ``0`` 成功、``1`` 有错误/未通过、``2`` 命令用法错误。
* ``--json`` 一律输出到 stdout，诊断信息走 stderr，stdout 里只有 JSON。
"""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

from . import tmpdir

from cutwright import cli

CLEAN = {
    "name": "contract",
    "canvas": {"width": 1080, "height": 1920},
    "fps": 30,
    "video_segments": [
        {"file": "a.mp4", "src_start": 0.0, "src_dur": 2.0, "tl_start": 0.0},
        {"file": "b.mp4", "src_start": 1.0, "src_dur": 2.5, "tl_start": 2.0},
    ],
    "text_segments": [
        {"text": "第一句", "tl_start": 0.2, "tl_dur": 1.5},
    ],
}

BROKEN = {
    "name": "broken",
    "canvas": {"width": 1080, "height": 1920},
    "fps": 30,
    "video_segments": [
        {"file": "a.mp4", "src_start": 0.0, "src_dur": -1.0, "tl_start": 0.0},
    ],
}


def _run(argv):
    """跑一次 CLI，返回 (退出码, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _json_stdout(argv):
    code, out, _ = _run(argv)
    try:
        return code, json.loads(out)
    except json.JSONDecodeError as exc:      # 契约破坏：stdout 混进了别的东西
        raise AssertionError(f"stdout 不是纯 JSON（{exc}）：{out!r}")


class TestShotlistWriting(unittest.TestCase):
    def setUp(self):
        self._tmp = tmpdir("cli-contract")
        self.dir = self._tmp.__enter__()

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def _write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        return path

    # -- validate ----------------------------------------------------------- #
    def test_validate_clean_is_zero(self):
        path = self._write("ok.json", CLEAN)
        code, data = _json_stdout(["validate", path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(set(data), {"ok", "errors", "warnings", "issues", "summary"})
        self.assertTrue(data["ok"])
        self.assertEqual(data["errors"], 0)
        self.assertEqual(data["summary"]["shots"], 2)
        self.assertAlmostEqual(data["summary"]["duration"], 4.5, places=3)

    def test_validate_broken_is_one(self):
        path = self._write("bad.json", BROKEN)
        code, data = _json_stdout(["validate", path, "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertGreaterEqual(data["errors"], 1)
        codes = {i["code"] for i in data["issues"]}
        self.assertIn("E012", codes)          # src_dur <= 0
        for key in ("level", "code", "message", "where"):
            self.assertIn(key, data["issues"][0])

    # -- plan --------------------------------------------------------------- #
    def test_plan_reports_summary(self):
        path = self._write("ok.json", CLEAN)
        code, data = _json_stdout(["plan", path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(set(data), {"report", "summary", "out"})
        summary = data["summary"]
        for key in ("shots", "duration", "duration_hms", "canvas", "fps",
                    "avg_shot", "min_shot", "max_shot", "texts",
                    "vo_segments", "overlays", "per_act"):
            self.assertIn(key, summary)
        self.assertEqual(summary["shots"], 2)

    def test_plan_target_writes_shotlist(self):
        path = self._write("ok.json", CLEAN)
        out = os.path.join(self.dir, "fitted.json")
        code, data = _json_stdout(["plan", path, "--target", "3.6",
                                   "--strategy", "trim", "--out", out, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(data["out"], out)
        self.assertTrue(os.path.exists(out))
        with open(out, encoding="utf-8") as fh:
            fitted = json.load(fh)
        total = sum(s["src_dur"] / float(s.get("speed", 1.0))
                    for s in fitted["video_segments"])
        self.assertAlmostEqual(total, 3.6, places=2)

    # -- qc ----------------------------------------------------------------- #
    def test_qc_shape(self):
        path = self._write("ok.json", CLEAN)
        code, data = _json_stdout(["qc", path, "--json"])
        self.assertIn("ok", data)
        self.assertIn("checks", data)
        self.assertTrue(data["checks"])
        for check in data["checks"]:
            for key in ("name", "ok", "detail", "severity"):
                self.assertIn(key, check)
        self.assertEqual(code, 0 if data["ok"] else 1)

    # -- doctor / backends -------------------------------------------------- #
    def test_doctor_shape(self):
        code, data = _json_stdout(["doctor", "--json"])
        self.assertEqual(code, 0)
        self.assertIsInstance(data, dict)
        for key in ("version", "python", "platform", "paths", "backends"):
            self.assertIn(key, data)
        self.assertIsInstance(data["backends"], list)

    def test_backends_is_a_list(self):
        code, data = _json_stdout(["backends", "--json"])
        self.assertEqual(code, 0)
        self.assertIsInstance(data, list)

    def test_backends_entries_have_contract_fields(self):
        _, data = _json_stdout(["backends", "--json"])
        by_name = {item["name"]: item for item in data}
        self.assertIn("ffmpeg", by_name)      # 至少 ffmpeg 后端要能登记上
        for item in data:
            for key in ("name", "available", "reason"):
                self.assertIn(key, item)
            self.assertIsInstance(item["available"], bool)

    # -- 退出码 ------------------------------------------------------------- #
    def test_unknown_command_exits_two(self):
        code, _, err = _run(["nosuchcmd"])
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())

    def test_help_exits_zero(self):
        code, out, _ = _run(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("cutwright", out)

    def test_missing_shotlist_arg_exits_two(self):
        code, _, _ = _run(["validate"])
        self.assertEqual(code, 2)

    def test_missing_file_is_reported_not_traced(self):
        code, _, err = _run(["validate", os.path.join(self.dir, "nope.json")])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)


class TestFastSwitch(unittest.TestCase):
    """``--fast`` 的契约：它是预览档的快捷方式，并且必须**说清楚**。

    这条开关的意义是「先看一眼」，所以两件事都不能变：JSON 里 ``preview`` 要说真话，
    人读的输出里要有「别拿去交付」的提醒。少了提醒，早晚有人把预览片交出去。
    """

    def setUp(self):
        self._tmp = tmpdir("cli-fast")
        self.dir = self._tmp.__enter__()

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def _write(self, name, payload):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def test_fast_sets_preview_in_json(self):
        path = self._write("ok.json", CLEAN)
        code, data = _json_stdout(["build", path, "-o", self.dir, "--dry-run",
                                   "--json", "--fast", "--force"])
        self.assertEqual(code, 0)
        self.assertTrue(data["preview"])

    def test_without_fast_preview_is_false(self):
        path = self._write("ok.json", CLEAN)
        _, data = _json_stdout(["build", path, "-o", self.dir, "--dry-run", "--json", "--force"])
        self.assertFalse(data["preview"])

    def test_fast_warns_before_delivering(self):
        path = self._write("ok.json", CLEAN)
        _, _, err = _run(["build", path, "-o", self.dir, "--dry-run", "--fast", "--force"])
        self.assertIn("--fast", err)
        self.assertIn("交付", err)

    def test_opt_preview_still_works(self):
        """老写法 ``--opt preview=true`` 不能被 --fast 挤掉。"""
        path = self._write("ok.json", CLEAN)
        _, data = _json_stdout(["build", path, "-o", self.dir, "--dry-run",
                                "--json", "--opt", "preview=true", "--force"])
        self.assertTrue(data["preview"])


class TestShippedExamples(unittest.TestCase):
    """随包发出的分镜表要一直是合法的——CI 的冒烟直接渲它们。"""

    def test_ci_shotlist_validates(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "examples", "demo", "shotlist-ci.json")
        self.assertTrue(os.path.exists(path), f"缺少 {path}")
        code, _, err = _run(["validate", path])
        self.assertEqual(code, 0, err)

    def test_ci_shotlist_is_small(self):
        """这份小样的存在意义就是「几秒钟能渲完」，别让它长回 1080p 长片。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "examples", "demo", "shotlist-ci.json"),
                  encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertLessEqual(data["canvas"]["width"], 720)
        self.assertLessEqual(data["total_duration"], 8.0)
        self.assertLessEqual(len(data["video_segments"]), 4)


class TestDryRunPlan(unittest.TestCase):
    """``--dry-run`` 一定要给出一张「第几段、用哪一秒、缓存名是什么」的表。

    以前 ffmpeg 后端不认这个开关（只有剪映/达芬奇认），于是它既不出表也不出片，
    用户以为「预演成功了」——其实是照渲不误。现在它必须：不建目录、不调 ffmpeg，
    并且把计划打成人能读的样子。
    """

    def setUp(self):
        self._tmp = tmpdir("cli-dryrun")
        self.dir = self._tmp.__enter__()

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def _write(self, name, payload):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def test_plan_lists_every_shot(self):
        path = self._write("ok.json", CLEAN)
        code, out, _ = _run(["build", path, "-o", self.dir, "--dry-run", "--force"])
        self.assertEqual(code, 0)
        self.assertIn("计划:", out)
        self.assertIn("2 段切片", out)
        for name in ("a.mp4", "b.mp4"):
            self.assertIn(name, out)
        self.assertIn("_build/seg_", out)

    def test_dry_run_writes_nothing(self):
        path = self._write("ok.json", CLEAN)
        out_dir = os.path.join(self.dir, "out")
        code, _, _ = _run(["build", path, "-o", out_dir, "--dry-run", "--force"])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(out_dir), "预演不该创建输出目录")

    def test_plan_says_preview_when_fast(self):
        path = self._write("ok.json", CLEAN)
        _, out, _ = _run(["build", path, "-o", self.dir, "--dry-run",
                          "--fast", "--force"])
        self.assertIn("预览档", out)

    def test_plan_counts_cache_hits(self):
        """计划里要写清「命中几段缓存、还要新切几段」——这决定了要等多久。"""
        path = self._write("ok.json", CLEAN)
        _, out, _ = _run(["build", path, "-o", self.dir, "--dry-run", "--force"])
        self.assertIn("缓存: 命中 0 段", out)
        self.assertIn("要新切 2 段", out)

    def test_json_reports_cached_and_to_cut(self):
        """同样的两个数也要能程序化读到（JSON 里）。"""
        path = self._write("ok.json", CLEAN)
        code, out, _ = _run(["build", path, "-o", self.dir,
                             "--dry-run", "--force", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.assertEqual(payload["result"]["data"]["cached"], 0)
        self.assertEqual(payload["result"]["data"]["to_cut"], 2)


class TestDryRunWithoutTools(unittest.TestCase):
    """没装 ffmpeg 的机器上，预演也得能看方案。

    CI 的单元测试机就是不装 ffmpeg 的：``build`` 以前先判后端可用性、后看
    ``dry_run``，于是 ``build --dry-run`` 在那种机器上直接返回 1（真实踩过，
    四个 job 一起红）。预演只算计划、不起 ffmpeg，所以它不该被可用性挡住。
    """

    def setUp(self):
        self._tmp = tmpdir("cli-notools")
        self.dir = self._tmp.__enter__()

    def tearDown(self):
        self._tmp.__exit__(None, None, None)

    def test_dry_run_needs_no_ffmpeg(self):
        from cutwright import config

        fake = config.Paths(ffmpeg=None, ffprobe=None)
        path = os.path.join(self.dir, "ok.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(CLEAN, fh, ensure_ascii=False)
        with mock.patch.object(config, "discover", return_value=fake):
            code, data = _json_stdout(["build", path, "-o", self.dir,
                                       "--dry-run", "--json", "--force"])
        self.assertEqual(code, 0)
        self.assertTrue(data["result"]["data"]["dry_run"])
        self.assertEqual(len(data["result"]["data"]["shots"]), 2)

    def test_real_build_still_refuses(self):
        """反过来说：真要渲染时，缺 ffmpeg 必须明确拒绝，不能假装成功。"""
        from cutwright import config

        fake = config.Paths(ffmpeg=None, ffprobe=None)
        path = os.path.join(self.dir, "ok.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(CLEAN, fh, ensure_ascii=False)
        with mock.patch.object(config, "discover", return_value=fake):
            code, _, err = _run(["build", path, "-o", self.dir, "--force"])
        self.assertEqual(code, 1)
        self.assertIn("ffmpeg", err)


if __name__ == "__main__":
    unittest.main()


class InitNameTest(unittest.TestCase):
    """init 生成的分镜表名要跟目录走。

    实测踩过：``init film2`` 生成 ``name="demo"``，成片落 ``out\\demo.mp4``；
    用户按 ``film2\\out\\film2.mp4`` 去找，qc 只会说「成片不存在」。
    """

    def test_name_defaults_to_directory(self):
        with tmpdir("init-name") as tmp:
            target = os.path.join(tmp, "film2")
            with redirect_stdout(io.StringIO()):
                code = cli.main(["init", target])
            self.assertEqual(code, 0)
            with open(os.path.join(target, "shotlist.json"), encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(data["name"], "film2")


class ComposeProgressTest(unittest.TestCase):
    """合成阶段的百分比：长片要好几分钟，得让人看见在走。"""

    def _run(self, total: float) -> str:
        import io
        from contextlib import redirect_stderr

        buf = io.StringIO()
        watcher = cli._watch_compose(total)
        with redirect_stderr(buf):
            for pct in (0, 5, 12, 50, 99, 100):
                watcher(pct, total * pct / 100.0, total)
        return buf.getvalue()

    def test_percents_are_printed_with_elapsed_and_total(self):
        out = self._run(120.0)
        self.assertIn("合成", out)
        self.assertIn("%", out)
        self.assertIn("/2:00.00", out)      # 总时长
        self.assertIn("100%", out)

    def test_zero_percent_is_silent(self):
        """片头那几行 out_time 是 0，打出来只是噪音。"""
        out = self._run(60.0)
        self.assertNotIn("合成   0%", out)

    def test_eta_appears_midway_but_not_at_the_end(self):
        out = self._run(100.0)
        lines = [line for line in out.splitlines() if "50%" in line]
        self.assertTrue(lines and "剩约" in lines[0], out)
        last = [line for line in out.splitlines() if "100%" in line]
        self.assertTrue(last and "剩约" not in last[0], out)


class ProgressLineTest(unittest.TestCase):
    """渲染进度那一行：切 40 个镜头要好几分钟，得让人知道在跑、还剩多久。"""

    def test_first_shot_has_no_eta(self):
        line = cli._progress_line(1, 7, "clip01.mp4", 3.0)
        self.assertIn("[1/7]", line)
        self.assertIn("已用 0:03.00", line)
        self.assertNotIn("剩约", line, "第一镜的速度没有参考价值")

    def test_eta_appears_from_the_second_shot(self):
        line = cli._progress_line(2, 8, "clip02.mp4", 6.0)
        self.assertIn("剩约", line)
        self.assertIn("0:18.00", line)          # 6s / 2 镜 × 还剩 6 镜

    def test_last_shot_has_no_eta(self):
        self.assertNotIn("剩约", cli._progress_line(7, 7, "clip07.mp4", 12.0))


ROTATED_OVERFLOW = {
    "name": "rotated-overflow",
    "canvas": {"width": 540, "height": 960},
    "fps": 30,
    "total_duration": 2.0,
    "styles": {"斜花字": {"font_height_px": 60, "rotation_deg": 30}},
    "video_segments": [
        {"file": "a.mp4", "src_start": 0.0, "src_dur": 2.0, "tl_start": 0.0},
    ],
    "text_segments": [
        {"text": "斜着放的花字一定要够长才能看出越界这件事真的会被切掉",
         "tl_start": 0.2, "tl_dur": 1.6, "style": "斜花字"},
    ],
}


class BuildAbortMessageTest(unittest.TestCase):
    """``build`` 半路停下时，要说清楚「改哪个数字」。

    校验报告里已经给了建议字号，但 ``build`` 是大家真正会敲的那条命令——
    如果它只说「有 1 个错误」，用户还得再跑一次 ``validate`` 才知道怎么改。
    """

    def test_e062_abort_prints_the_suggested_size(self):
        with tmpdir("build-abort") as tmp:
            path = os.path.join(tmp, "rot.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(ROTATED_OVERFLOW, fh, ensure_ascii=False)
            out_dir = os.path.join(tmp, "out")
            code, _, err = _run(["build", path, "-o", out_dir])

            self.assertEqual(code, 1)
            self.assertIn("E062", err)
            self.assertIn("font_height_px 调到", err)   # 建议字号必须出现在这里
            self.assertIn("旋转 30°", err)
            self.assertIn("右边切掉", err)
            self.assertIn("已中止", err)

    def test_abort_happens_before_any_output_directory(self):
        with tmpdir("build-abort-dir") as tmp:
            path = os.path.join(tmp, "rot.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(ROTATED_OVERFLOW, fh, ensure_ascii=False)
            out_dir = os.path.join(tmp, "out")
            _run(["build", path, "-o", out_dir])
            self.assertFalse(os.path.exists(out_dir), "校验没过就不该先建输出目录")


class DoctorNoteTest(unittest.TestCase):
    """可用但只能做一半的后端，doctor 要把那半句说出来。"""

    def test_note_is_printed_next_to_ok(self):
        item = {"name": "jianying", "description": "剪映草稿", "available": True,
                "reason": "", "note": "只能写明文草稿（测试用）"}
        with mock.patch.object(cli, "available_backends", return_value=[item]):
            code, out, _ = _run(["doctor"])
        self.assertEqual(code, 0)
        self.assertIn("[OK  ] jianying", out)
        self.assertIn("只能写明文草稿（测试用）", out)

    def test_note_is_in_json(self):
        item = {"name": "jianying", "description": "剪映草稿", "available": True,
                "reason": "", "note": "只能写明文草稿（测试用）"}
        with mock.patch.object(cli, "available_backends", return_value=[item]):
            code, out, _ = _run(["doctor", "--json"])
        self.assertEqual(code, 0)
        import json as _json
        self.assertEqual(_json.loads(out)["backends"][0]["note"], "只能写明文草稿（测试用）")


class StoryIndexMissingTest(unittest.TestCase):
    """--index 指错文件时说人话，不吐 FileNotFoundError 回溯。"""

    def test_missing_index_says_which_command_to_run(self):
        with tmpdir("cli-index-missing") as tmp:
            screenplay = os.path.join(tmp, "screenplay.json")
            with open(screenplay, "w", encoding="utf-8") as handle:
                _json_dump = __import__("json").dump
                _json_dump({"name": "t", "canvas": {"width": 320, "height": 180},
                            "scenes": [{"id": "S1", "lines": [{"text": "一句话"}]}]},
                           handle)
            code, _, err = _run(["story", screenplay, "--index",
                                 os.path.join(tmp, "none.json"),
                                 "-o", os.path.join(tmp, "out.json")])
        self.assertEqual(code, 1)
        self.assertIn("素材索引不存在", err)
        self.assertNotIn("Traceback", err)


class InitOverwriteTest(unittest.TestCase):
    """init 不许静默盖掉一份手写的分镜表——那是数据丢失。"""

    def test_existing_shotlist_is_not_overwritten(self):
        with tmpdir("cli-init-keep") as tmp:
            target = os.path.join(tmp, "work")
            os.makedirs(target)
            path = os.path.join(target, "shotlist.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"name": "我的真实分镜表"}')
            code, _, err = _run(["init", target])
            with open(path, encoding="utf-8") as handle:
                kept = handle.read()
        self.assertEqual(code, 1)
        self.assertIn("已经存在", err)
        self.assertIn("--force", err)
        self.assertIn("我的真实分镜表", kept)

    def test_force_overwrites(self):
        with tmpdir("cli-init-force") as tmp:
            target = os.path.join(tmp, "work")
            os.makedirs(target)
            path = os.path.join(target, "shotlist.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"name": "旧的"}')
            code, _, _ = _run(["init", target, "--force"])
            with open(path, encoding="utf-8") as handle:
                fresh = handle.read()
        self.assertEqual(code, 0)
        self.assertNotIn("旧的", fresh)


class OutIsFileTest(unittest.TestCase):
    """-o 指到一个文件上时要在建目录之前说清楚，而不是预演照常通过。"""

    def test_out_pointing_at_a_file_is_refused(self):
        with tmpdir("cli-out-file") as tmp:
            shotlist = os.path.join(tmp, "shotlist.json")
            with open(shotlist, "w", encoding="utf-8") as handle:
                json.dump(CLEAN, handle)
            out = os.path.join(tmp, "not-a-dir")
            with open(out, "w", encoding="utf-8") as handle:
                handle.write("x")
            # --force 跳过「素材不存在」那层，才能测到输出目录这一层。
            code, _, err = _run(["build", shotlist, "-o", out, "--dry-run", "--force"])
        self.assertEqual(code, 1)
        self.assertIn("输出目录是一个文件", err)
        self.assertIn("换个 -o", err)
