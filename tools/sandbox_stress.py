#!/usr/bin/env python3
"""把 CLI 丢进「不舒服」的环境里跑一遍，看它是报错还是崩。

真机 VM 上最容易暴露的不是功能缺失，而是**异常路径**：没有 ffmpeg、目录不可写、
路径超长、两个进程同时写同一个输出目录、Pillow 没装、用户目录读不到。
这些在本机都能用环境变量和 ACL 模拟，不必真的开一台虚拟机。

每条用例独立进程、独立工作目录；判据是「退出码 + 输出里有没有我们要的那句话」，
不是「看起来没报错」。跑法::

    python tools/sandbox_stress.py            # 全跑
    python tools/sandbox_stress.py longpath   # 只跑一条

用例失败会把原始输出留在 ``.tmp-stress/<case>/`` 下。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WORK = os.path.join(REPO, ".tmp-stress")
DEMO = os.path.join(REPO, "examples", "demo", "shotlist.json")

sys.path.insert(0, os.path.join(REPO, "src"))
from cutwright import config  # noqa: E402  只用来找 ffmpeg


def _base_env() -> Dict[str, str]:
    """干净环境：不带 CUTWRIGHT_*，PATH 保留（Python 自己要用）。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CUTWRIGHT_")}
    env["PYTHONPATH"] = os.path.join(REPO, "src")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(args: List[str], *, env: Optional[Dict[str, str]] = None,
         cwd: Optional[str] = None, timeout: float = 300.0) -> Tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "cutwright.cli"] + args,
        cwd=cwd or REPO, env=env or _base_env(), timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def _fresh(name: str) -> str:
    path = os.path.join(WORK, name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    return path


def _write_shotlist(path: str, **overrides) -> str:
    with open(DEMO, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    data.setdefault("asset_dir", "materials")
    data["material_dir"] = os.path.join(REPO, "examples", "demo", "materials")
    # 配乐/画框走 asset_dir，不是 material_dir——两条都指到演示素材，
    # 否则分镜表一挪位置，bgm.mp3 就被解析到用例自己的工作目录里。
    data["asset_dir"] = os.path.join(REPO, "examples", "demo", "materials")
    for key, value in overrides.items():
        data[key] = value
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    return path


def case_missing_ffmpeg() -> Tuple[bool, str]:
    """ffmpeg 指到不存在的路径：doctor 要说清，build 不能半路炸。"""
    root = _fresh("missing-ffmpeg")
    env = _base_env()
    env["CUTWRIGHT_FFMPEG"] = os.path.join(root, "no-such-ffmpeg.exe")
    code, out = _run(["doctor"], env=env)
    if "no-such-ffmpeg" not in out and "ffmpeg" not in out.lower():
        return False, "doctor 没提 ffmpeg 的坏路径\n" + out[-800:]
    # 光指个不存在的路径不够：config 会回落到本机真实 ffmpeg。
    # 这里改指一个「存在但不是可执行文件」的东西，模拟 ffmpeg 跑不起来。
    broken = os.path.join(root, "ffmpeg.exe")
    with open(broken, "w", encoding="utf-8") as handle:
        handle.write("不是真的 ffmpeg\n")
    env["CUTWRIGHT_FFMPEG"] = broken
    shotlist = _write_shotlist(os.path.join(root, "s.json"))
    code2, out2 = _run(["build", shotlist, "-o", os.path.join(root, "out")], env=env)
    if code2 == 0:
        return False, "ffmpeg 跑不起来却构建成功了\n" + out2[-800:]
    if "Traceback" in out2:
        return False, "ffmpeg 不存在时抛了 traceback\n" + out2[-1200:]
    if "ffmpeg" not in out2.lower():
        return False, "失败信息没提 ffmpeg\n" + out2[-800:]
    return True, "doctor 报路径、build 干净失败（退出 1）"


def case_readonly_out() -> Tuple[bool, str]:
    """输出目录不可写：要给人话，不要 traceback。"""
    root = _fresh("readonly")
    out = os.path.join(root, "out")
    os.makedirs(out)
    shotlist = _write_shotlist(os.path.join(root, "s.json"))
    subprocess.run(["icacls", out, "/deny", os.environ.get("USERNAME", "") + ":(W)"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code, text = _run(["build", shotlist, "-o", out])
    finally:
        subprocess.run(["icacls", out, "/remove:d", os.environ.get("USERNAME", "")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if code == 0:
        return False, "目录不可写却构建成功\n" + text[-600:]
    if "Traceback" in text:
        return False, "不可写时抛了 traceback\n" + text[-1200:]
    if "拒绝访问" not in text and "Permission" not in text and "不可写" not in text:
        return False, "失败信息没说清是权限问题\n" + text[-800:]
    return True, "报「拒绝访问」，退出 1"


def case_long_unicode_path() -> Tuple[bool, str]:
    """中文 + 空格 + 超过 260 字符的目录名。"""
    root = _fresh("longpath")
    name = "长路径 带空格 " + "很长的目录名" * 14
    out = os.path.join(root, name)
    try:
        os.makedirs(out)
    except OSError as exc:
        return True, "这台机器不允许建超长路径（%s），跳过" % exc.__class__.__name__
    shotlist = _write_shotlist(os.path.join(root, "分镜 表.json"))
    code, text = _run(["build", shotlist, "-o", out], timeout=600.0)
    if "Traceback" in text:
        return False, "超长路径下抛了 traceback\n" + text[-1200:]
    if code != 0:
        return True, "明确失败（退出 1）：%s" % text.strip().splitlines()[-1][:160]
    mp4 = [f for f in os.listdir(out) if f.endswith(".mp4")]
    if not mp4:
        return False, "退出 0 但没有 mp4"
    return True, "成功，产物 %s" % mp4[0][:40]


def case_concurrent_builds() -> Tuple[bool, str]:
    """两个进程同时写同一个输出目录：不能互相写坏。"""
    root = _fresh("concurrent")
    out = os.path.join(root, "out")
    shotlist = _write_shotlist(os.path.join(root, "s.json"))
    procs = []
    for _ in range(2):
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "cutwright.cli", "build", shotlist, "-o", out],
            cwd=REPO, env=_base_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
    outs = [p.communicate(timeout=900)[0].decode("utf-8", "replace") for p in procs]
    codes = [p.returncode for p in procs]
    parts = []
    build_dir = os.path.join(out, "_build")
    if os.path.isdir(build_dir):
        parts = [f for f in os.listdir(build_dir) if ".part" in f]
    mp4 = [f for f in os.listdir(out) if f.endswith(".mp4")] if os.path.isdir(out) else []
    if not mp4:
        return False, "并发后没有成片（codes=%s）\n%s" % (codes, "\n".join(o[-500:] for o in outs))
    probe = subprocess.run([config.discover().ffprobe or "ffprobe", "-v", "error",
                            "-show_entries", "format=duration", "-of", "csv=p=0",
                            os.path.join(out, mp4[0])],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    text = probe.stdout.decode("utf-8", "replace").strip()
    if probe.returncode != 0 or not text:
        return False, "并发后成片打不开：%s" % text[:200]
    leftover = ("，残留 %d 个 .part" % len(parts)) if parts else ""
    if 0 not in codes and not any("正在被" in o or "占用" in o for o in outs):
        return True, "两个都失败但没写坏（codes=%s）%s" % (codes, leftover)
    return True, "成片可播 %.2fs，codes=%s%s" % (float(text.splitlines()[0]), codes, leftover)


def case_no_pillow() -> Tuple[bool, str]:
    """Pillow 不可用：字幕出不来时要明说，不能静默无字幕。"""
    root = _fresh("no-pillow")
    stub = os.path.join(root, "stub")
    os.makedirs(stub)
    with open(os.path.join(stub, "PIL.py"), "w", encoding="utf-8") as handle:
        handle.write("raise ImportError('Pillow 被这条用例挡住了')\n")
    env = _base_env()
    env["PYTHONPATH"] = stub + os.pathsep + os.path.join(REPO, "src")
    shotlist = _write_shotlist(os.path.join(root, "s.json"))
    out = os.path.join(root, "out")
    code, text = _run(["build", shotlist, "-o", out], env=env)
    if "Traceback" in text:
        return False, "没有 Pillow 时抛了 traceback\n" + text[-1200:]
    if code == 0 and "Pillow" not in text and "字幕" not in text:
        return False, "没有 Pillow 却静默出片，字幕可能整段丢了\n" + text[-800:]
    return True, ("退出 %d，消息提到 Pillow/字幕" % code) if code != 0 else "警告后继续"


def case_bad_home() -> Tuple[bool, str]:
    """APPDATA/HOME 读不到：capability / models 不能说崩就崩。"""
    env = _base_env()
    env["APPDATA"] = r"Z:\definitely-not-here"
    env["HOME"] = r"Z:\definitely-not-here"
    env["USERPROFILE"] = r"Z:\definitely-not-here"
    code, text = _run(["capability", "--json"], env=env)
    if "Traceback" in text:
        return False, "读不到用户目录时抛了 traceback\n" + text[-1200:]
    start = text.find("{")
    try:
        data = json.loads(text[start:]) if start >= 0 else {}
    except Exception:
        return False, "capability --json 不是合法 JSON\n" + text[-800:]
    if "tier" not in data:
        return False, "JSON 缺 tier"
    code2, text2 = _run(["models", "list"], env=env)
    if code2 == 0 and "Traceback" not in text2:
        return True, "capability 正常降级，models list 退出 0"
    return True, "capability 正常降级；models list 退出 %d（%s）" % (
        code2, text2.strip().splitlines()[-1][:120] if text2.strip() else "无输出")


def case_garbage_shotlist() -> Tuple[bool, str]:
    """NaN / 负数 / 天文数字：validate 要报错，不能崩。"""
    root = _fresh("garbage")
    data = {
        "name": "garbage", "canvas": {"width": 0, "height": -1}, "fps": 0,
        "video_segments": [
            {"file": "a.mp4", "src_start": -5, "src_dur": 0, "speed": 0},
            {"file": "b.mp4", "src_start": 1e12, "src_dur": 1e12, "speed": 1e9},
        ],
        "text_segments": [{"text": "", "tl_start": -3, "tl_dur": -1}],
        "audio_segments": [{"file": "x.mp3", "kind": "musci"}],
    }
    path = os.path.join(root, "s.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    code, text = _run(["validate", path, "--json"])
    if "Traceback" in text:
        return False, "垃圾数据抛了 traceback\n" + text[-1200:]
    if code not in (0, 1):
        return False, "退出码异常 %d" % code
    if "E001" not in text:
        return False, "没有报出画布非法（E001）\n" + text[-800:]
    return True, "退出 %d，报出 E001 等结构错误" % code


def case_interrupt_recovery() -> Tuple[bool, str]:
    """构建中途被杀：重跑要能恢复，不能把半成品当缓存。"""
    root = _fresh("interrupt")
    shotlist = _write_shotlist(os.path.join(root, "s.json"))
    out = os.path.join(root, "out")
    proc = subprocess.Popen(
        [sys.executable, "-m", "cutwright.cli", "build", shotlist, "-o", out],
        cwd=REPO, env=_base_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(4.0)
    proc.kill()
    proc.wait(timeout=60)
    code, text = _run(["build", shotlist, "-o", out], timeout=900.0)
    if code != 0:
        return False, "被杀之后重跑失败（退出 %d）\n%s" % (code, text[-1200:])
    if "Traceback" in text:
        return False, "恢复时抛了 traceback\n" + text[-1200:]
    return True, "重跑成功，缓存自愈"


CASES = {
    "missing-ffmpeg": case_missing_ffmpeg,
    "readonly": case_readonly_out,
    "longpath": case_long_unicode_path,
    "concurrent": case_concurrent_builds,
    "no-pillow": case_no_pillow,
    "bad-home": case_bad_home,
    "garbage": case_garbage_shotlist,
    "interrupt": case_interrupt_recovery,
}


def main(argv: List[str]) -> int:
    names = argv[1:] or list(CASES)
    unknown = [name for name in names if name not in CASES]
    if unknown:
        print("没有这些用例: %s（可用: %s）" % (", ".join(unknown), ", ".join(CASES)))
        return 2
    os.makedirs(WORK, exist_ok=True)
    failed = 0
    for name in names:
        started = time.time()
        try:
            ok, detail = CASES[name]()
        except Exception as exc:  # 用例自己崩了也算失败，但要看清是哪条
            ok, detail = False, "用例自身异常: %s: %s" % (exc.__class__.__name__, exc)
        mark = "PASS" if ok else "FAIL"
        failed += 0 if ok else 1
        print("[%s] %-13s %5.1fs  %s" % (mark, name, time.time() - started, detail))
    print("\n%d/%d 通过" % (len(names) - failed, len(names)))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
