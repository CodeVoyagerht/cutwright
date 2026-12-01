"""ffmpeg 直出后端：把 :class:`~cutwright.timeline.Timeline` 渲染成一条 MP4。

为什么是「一串小进程」而不是一条巨型 filter_complex：

1. **失败要能说清是第几个镜头**。一次调用里塞进 40 个镜头时，ffmpeg 只会告诉你
   「某个 filter 报了 Invalid argument」。切片是一镜一调用，出错当场就能把镜头
   序号、源文件、滤镜链一起抛出来。
2. **中间结果可复用**。切片落在 ``_build/`` 里，改字幕或改 BGM 时不必重切画面
   （``skip_segments``），调一次片尾只需要重跑最后一条命令。
3. **变速与 Ken-Burns 只在切片阶段生效**。``setpts`` / ``zoompan`` 放在拼接之后
   会把整条片子的时间轴搅乱。

代价是磁盘上多一轮中间文件（几十秒的片子在几百 MB 量级），所以默认保留
``_build/``：日志和切片都在里面，出问题能直接拿中间产物复现。

管线（每一步都能单独重跑）::

    切片 × N  →  concat  →  base.mp4
    环境声 × N →  concat  →  ambient.wav
    字幕/叠加层 + 配乐 + 收尾滤镜  →  {name}.mp4

质量参数刻意写死成「肉眼无损」档：切片用 ``crf 15``，成片用 ``crf 18 + preset slow``。
两次编码已经掉了足够多的码率，再把切片质量压低会在拼接处露出色块。
"""
from __future__ import annotations

import hashlib
import itertools
import os
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Sequence, Tuple

from .. import media, text
from ..media import FFmpegError
from ..timeline import (Timeline, TimelineAudio, TimelineClip, TimelineOverlay,
                        TimelineText)
from .base import Backend, BuildResult, register

__all__ = ["FFmpegBackend", "SegmentError"]

# HDR → SDR 的 tonemap 链。顺序不能动：先线性化才能 tonemap，最后必须回到
# bt709/yuv420p，否则下游的 scale/crop 拿到的是浮点平面。
HDR_TONEMAP = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)

# 切片质量。15 比成片的 18 高，是为了让「二次编码」几乎不损失细节。
SEGMENT_CRF = 15

# Ken-Burns（推近/拉远）用哪种滤镜实现。
#   "scale"  —— 2 倍画布 + ``scale=…:eval=frame`` 逐帧改缩放，再定尺寸裁剪；
#               ``scale`` 会并行跑，本机 3 秒 1080×1920 的一镜 3 秒渲完。
#   "zoompan" —— 老实现，逐帧在画布上采样；同一镜要 115 秒（单线程，且每帧重算）。
# 两者画面几乎一致（SSIM 0.97），但快 37 倍——差距全在 zoompan 的单线程逐帧处理上。
# 留 zoompan 是因为它在极老的 ffmpeg 上没有兼容风险，可以用 ``--opt zoom_engine=zoompan`` 退回。
ZOOM_ENGINES = ("scale", "zoompan")
DEFAULT_ZOOM_ENGINE = "scale"

# 预览档：只求「能看、能对时间」，几分钟的片子几十秒出。
# crf 28 + veryfast 的观感是「够看清字幕和构图」，不会用于交付。
# 成片目标响度：短视频平台常见 -14 LUFS，峰值 -1 dBTP。
DEFAULT_LOUDNESS = media.DEFAULT_LOUDNESS
# 低于这个积分响度就算「整片几乎无声」：归一化会把底噪抬起来，不如不拉。
QUIET_LUFS = -50.0
PREVIEW_SEGMENT_CRF = 30
PREVIEW_PRESET = "veryfast"

# 环境声的淡入淡出上限：0.03s 只够去掉拼接处的爆音，再长就会吃掉字头。
AMBIENT_FADE = 0.03

# 字幕淡入淡出的时长。剪映默认约 0.2s，这里取 0.15s：更短会显得硬切，
# 更长会让下一句已经出现时上一句还没退干净。
TEXT_FADE = 0.15

# 成片整体淡入/淡出的默认值（秒）。0.12/0.35 是刷短视频时最常见的手感。
DEFAULT_FADE_IN = 0.12
DEFAULT_FADE_OUT = 0.35


class SegmentError(FFmpegError):
    """某个镜头的 ffmpeg 调用失败。

    继承 :class:`~cutwright.media.FFmpegError`，所以既有的 ``except FFmpegError``
    照样能抓住；额外带上镜头序号，:meth:`to_result` 可以转成 ``BuildResult``
    （``data["shot_index"]``），让 CLI 把「第几个镜头坏了」写进 JSON 报告。

    为什么既抛异常又提供 BuildResult：静默跳过是绝对不行的（用户会拿到一条
    少了一段却「成功」的片子），但上层有时更想收集错误继续做别的活儿。
    """

    def __init__(self, cmd: Sequence[str], code: int, stderr: str, *,
                 shot_index: int, shot_name: str, total_shots: int,
                 log_path: str = ""):
        super().__init__(cmd, code, stderr)
        self.shot_index = shot_index
        self.shot_name = shot_name
        self.total_shots = total_shots
        self.log_path = log_path

    def __str__(self) -> str:            # noqa: D105 - 只是加一句人话前缀
        return (f"第 {self.shot_index}/{self.total_shots} 个镜头"
                f"（{self.shot_name}）渲染失败\n{super().__str__()}")

    def to_result(self) -> BuildResult:
        """把这次失败包成 ``ok=False`` 的 :class:`BuildResult`。"""
        return BuildResult(
            backend="ffmpeg", ok=False, error=str(self),
            data={"shot_index": self.shot_index, "shot_name": self.shot_name,
                  "total_shots": self.total_shots, "log_path": self.log_path},
        )


@register
class FFmpegBackend(Backend):
    """用系统 ffmpeg 把时间线渲成一条 MP4。"""

    name = "ffmpeg"
    description = "ffmpeg 直出：切片 → 拼接 → 环境声 → 字幕/叠加 → 配乐 → 收尾"

    # -- 能力 -------------------------------------------------------------- #
    def available(self) -> bool:
        return bool(self.paths.ffmpeg and self.paths.ffprobe)

    def why_unavailable(self) -> str:
        missing = self.paths.missing_for(self.name)
        if missing:
            return (f"缺少 {', '.join(missing)}。装一个 ffmpeg 并让它在 PATH 里，"
                    f"或用环境变量 CUTWRIGHT_FFMPEG / CUTWRIGHT_FFPROBE 指定路径。")
        return super().why_unavailable()

    # -- 构建 -------------------------------------------------------------- #
    def build(self, timeline: Timeline, out_dir: str) -> BuildResult:
        """渲染整条时间线，返回成片路径与统计。

        ``out_dir`` 会被创建；中间产物在 ``{out_dir}/_build/``，字幕图在
        ``{out_dir}/text/``，成片是 ``{out_dir}/{timeline.name}.mp4``。

        任何一个镜头切片失败都会抛 :class:`SegmentError`（``FFmpegError`` 的子类），
        不会静默跳过。
        """
        # 预演先走：它只算计划、不起 ffmpeg，所以没装 ffmpeg 的机器上也该能看方案
        # （CI 的单元测试机就是这样——以前先判可用性，预演在无 ffmpeg 的机器上直接红）。
        if self.options.get("dry_run"):
            return self._dry_run(timeline, out_dir)

        if not self.available():
            return BuildResult(backend=self.name, ok=False, error=self.why_unavailable())
        if not timeline.clips:
            return BuildResult(backend=self.name, ok=False,
                               error="时间线里没有任何镜头，无法渲染")
        overlaps = _overlap_spans(timeline)
        if overlaps:
            # 重叠不是「要不要坚持渲」的问题：concat 只能首尾相接，压住的画面无法表达。
            # 要渲得先决定谁让谁——这一步机器替不了。
            first = overlaps[0]
            return BuildResult(
                backend=self.name, ok=False,
                error=("时间线上有 %d 处镜头重叠（最早一处：从 %.2fs 起与上一镜重叠 %.2fs）。"
                       "concat 只能首尾相接，重叠的画面无法表达——把它们改成顺序排列，"
                       "或删掉被压住的那一段再渲。" % (len(overlaps), first[0], first[1])))

        started = time.time()
        self.ensure_out_dir(out_dir)
        lock_error = _lock_out_dir(out_dir)
        if lock_error:
            return BuildResult(backend=self.name, ok=False, error=lock_error)
        build_dir = os.path.join(out_dir, "_build")
        text_dir = os.path.join(out_dir, "text")
        os.makedirs(build_dir, exist_ok=True)
        os.makedirs(text_dir, exist_ok=True)

        log_path = os.path.join(build_dir, "render.log")
        self._log_path = log_path
        self._log_handle = open(log_path, "w", encoding="utf-8")
        warnings: List[str] = []

        width = int(timeline.canvas.width)
        height = int(timeline.canvas.height)
        fps = float(timeline.fps or 30.0)
        total = self._total_duration(timeline)

        try:
            self._note(f"渲染 {timeline.name!r}: {len(timeline.clips)} 个镜头, "
                       f"{width}x{height} @ {fps:g}fps, 时长 {total:.3f}s")

            segments = self._render_segments(timeline, build_dir, width, height, fps)
            segments_done = time.time()
            base = self._concat_segments(segments, build_dir)
            ambient = self._build_ambient(timeline, build_dir, warnings)
            texts = self._render_texts(timeline, text_dir, width, height)
            overlays = self._collect_overlays(timeline, warnings)

            film = os.path.abspath(os.path.join(out_dir, f"{timeline.name}.mp4"))
            self._announce("合成成片：整片重编码一次（长片里最慢的一步）")
            compose_started = time.time()
            self._compose(base, film, total, fps, texts, overlays, ambient,
                          timeline, warnings)
            compose_seconds = time.time() - compose_started
            # 收尾日志必须在关掉句柄之前写，否则就是对已关闭文件写入（ValueError）。
            # 放在 try 里而不是 try/finally 之后，是因为计时也要覆盖到收尾这一步。
            elapsed = time.time() - started
            self._announce(
                f"完成: {film} ({elapsed:.1f}s，切片 {segments_done - started:.1f}s"
                f" / 合成 {compose_seconds:.1f}s)"
            )
        finally:
            self._log_handle.close()
            # 锁要在 finally 里放：渲染中途抛错时也要把 .cutwright.lock 收掉，
            # 否则这台机器上的下一次构建会被自己的上一轮挡住。
            _unlock_out_dir(out_dir)

        if not self.options.get("keep_temp", True):
            self._cleanup(build_dir)

        return BuildResult(
            backend=self.name,
            artifacts=[film],
            data={
                "duration": round(total, 3),
                "shots": len(timeline.clips),
                "log_path": log_path,
                "render_seconds": round(elapsed, 2),
                "timings": {
                    "segments": round(segments_done - started, 2),
                    "compose": round(compose_seconds, 2),
                },
                "resolution": [width, height],
                "fps": fps,
                "texts": len(texts),
                "overlays": len(overlays),
                "ambient": bool(ambient),
                "audio": bool(ambient or self._music_items(timeline)
                              or self._voice_items(timeline)),
                "preview": bool(self.options.get("preview", False)),
                "segments_reused": getattr(self, "_segments_reused", 0),
                "segments_stale": getattr(self, "_segments_stale", 0),
                "segments_deduped": getattr(self, "_segments_deduped", 0),
                "segments_leftover": getattr(self, "_segments_leftover", 0),
            },
            warnings=warnings,
        )

    # -- 预演 -------------------------------------------------------------- #
    def _dry_run(self, timeline: Timeline, out_dir: str) -> BuildResult:
        """只算不渲：给出每一段切片的来源/入点/时长，以及成片会落在哪。

        ``--dry-run`` 以前在 ffmpeg 后端上是**空操作**（只有剪映/达芬奇认这个开关），
        于是「先看一眼要渲多少段、会不会很慢」只能靠读源码。这里补上：不建目录、
        不跑 ffmpeg、不写日志，只把计划和切片缓存名算出来。

        切片名用的是同一个内容摘要，所以预演里看到的 ``seg_xxx.mp4`` 就是真渲时
        会复用/生成的那一个——想估缓存命中率也能直接看。
        """
        width = int(timeline.canvas.width)
        height = int(timeline.canvas.height)
        fps = float(timeline.fps or 30.0)
        total = self._total_duration(timeline)
        build_dir = os.path.join(out_dir, "_build")
        shots = []
        cached = 0
        for position, clip in enumerate(timeline.clips, start=1):
            digest = _segment_digest(clip, width, height, fps, self.options)
            segment = os.path.join(build_dir, f"seg_{digest}.mp4")
            hit = os.path.exists(segment)
            cached += 1 if hit else 0
            shots.append({
                "index": position,
                "name": clip.name,
                "source": clip.source,
                "src_in": round(float(clip.src_in), 3),
                "src_dur": round(float(clip.src_dur), 3),
                "tl_start": round(float(clip.tl_start), 3),
                "segment": f"_build/seg_{digest}.mp4",
                "cached": hit,
            })
        return BuildResult(
            backend=self.name,
            ok=True,
            artifacts=[],
            data={
                "dry_run": True,
                "preview": bool(self.options.get("preview")),
                "output": os.path.abspath(os.path.join(out_dir, f"{timeline.name}.mp4")),
                "canvas": f"{width}x{height}",
                "fps": fps,
                "duration": round(total, 3),
                "shots": shots,
                "cached": cached,
                "to_cut": len(shots) - cached,
            },
        )

    # -- 切片 -------------------------------------------------------------- #
    def _render_segments(self, timeline: Timeline, build_dir: str,
                         width: int, height: int, fps: float) -> List[str]:
        """逐镜切片（可并行、可跨次复用），返回片子路径（顺序即时间线顺序）。

        时间线上的**空档**（``tl_start`` 与上一镜不接）会补一段同长黑场：concat
        是把片段首尾相接的，不补就会让后面的镜头整体左移——字幕写着 5s，画面里
        那一镜却已经在 2s 了。宁可黑一会儿，也别错位。

        两个提速开关，默认都开：

        - ``cache``（默认 ``True``）：切片文件名带**内容摘要**，改字幕/改 BGM/调镜头顺序
          都不会让已切好的画面重切。只要源文件与入点不变，摘要就不变。
        - ``jobs``（默认 ``min(4, CPU)``）：ffmpeg 是独立进程，多开几个能吃到多核；
          纯 Python 侧没有 GIL 问题，只有写日志需要加锁。
        """
        total = len(timeline.clips)
        use_cache = bool(self.options.get("cache", True))
        # 上次被 Ctrl+C / 杀进程打断时，``*.part.mp4`` 会留在 _build 里：
        # 它不是缓存（名字不同，永远不会被复用），只会一直占着磁盘。
        # 在本进程开始切之前扫一遍，顺便报个数——静默留垃圾也是种 bug。
        self._segments_leftover = self._sweep_leftovers(build_dir)
        if self._segments_leftover:
            self._note(f"清掉 {self._segments_leftover} 个上次中断留下的临时切片"
                       f"（*.part.mp4）")
        plans: List[Tuple[int, Optional[TimelineClip], float, str]] = _segment_plans(
            timeline, build_dir, width, height, fps, self.options)
        gap_total = sum(item[2] for item in plans if item[1] is None)
        if gap_total > 0:
            count = sum(1 for item in plans if item[1] is None)
            self._note("时间线有 %d 处空档（共 %.2fs），用黑场补齐" % (count, gap_total))

        # 缓存命中与否不能只看「文件非空」：编码被杀掉会留下几 KB 的半截 mp4，
        # 它不是 0 字节，下次却会被当成品直接拼进成片（画面少一截、音轨照旧）。
        # 所以复用前先验时长；对不上就重切。verify_cache=false 可关掉这一步。
        reused: List[Tuple[int, Optional[TimelineClip], float, str]] = []
        stale: List[str] = []
        for plan in plans:
            position, clip, gap_dur, out_path = plan
            expected = gap_dur if clip is None else float(clip.tl_dur)
            ok, why = (False, "不用缓存")
            if use_cache:
                ok, why = self._segment_usable(out_path, expected)
            if ok:
                reused.append(plan)
            elif use_cache and os.path.exists(out_path):
                stale.append(os.path.basename(out_path))
                self._note(f"重切 {os.path.basename(out_path)}：{why}"
                           f"（期望 {expected:.2f}s）")

        # 同一段素材在分镜表里出现两次，摘要相同、路径也相同；两路 ffmpeg 同时
        # 写同一个文件只会互相踩，切一遍就够。
        pending: List[Tuple[int, Optional[TimelineClip], float, str]] = []
        queued = {plan[3] for plan in reused}
        for plan in plans:
            if plan[3] in queued:
                continue
            queued.add(plan[3])
            pending.append(plan)

        for position, clip, _dur, out_path in reused:
            label = clip.name if clip is not None else "空档"
            self._note(f"[{position or '-'}/{total}] 复用 {os.path.basename(out_path)}"
                       f"（{label}）")
            if clip is not None:
                self._progress(position, total, clip.name)
        self._segments_reused = len(reused)
        self._segments_stale = len(stale)
        self._segments_deduped = len(plans) - len(queued)
        if reused:
            self._note(f"复用 {len(reused)} 段，省掉 {len(reused)} 次编码")
        if stale:
            self._note(f"丢弃 {len(stale)} 段坏缓存（时长对不上），已重切")
        if self._segments_deduped:
            self._note(f"{self._segments_deduped} 段与前面重复（同源同入点），只切一次")

        jobs = self._jobs(len(pending))
        if pending and jobs > 1:
            self._note(f"并行切片 {len(pending)} 段（{jobs} 路）")
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                futures = {}
                for position, clip, dur, out_path in pending:
                    if clip is None:
                        futures[pool.submit(self._encode_gap, out_path, width, height,
                                            fps, dur)] = (position, clip)
                    else:
                        futures[pool.submit(self._encode_one, position, clip, out_path,
                                            total, width, height, fps)] = (position, clip)
                for future in as_completed(futures):
                    position, clip = futures[future]
                    future.result()          # 失败在这里抛出，带镜头序号
                    if clip is not None:
                        self._progress(position, total, clip.name)
        else:
            for position, clip, dur, out_path in pending:
                if clip is None:
                    self._note(f"[空档] 补 {dur:.2f}s 黑场")
                    self._encode_gap(out_path, width, height, fps, dur)
                else:
                    self._note(f"[{position}/{total}] 切片 {clip.name}")
                    self._encode_one(position, clip, out_path, total, width, height, fps)
                    self._progress(position, total, clip.name)

        return [item[3] for item in plans]

    def _encode_gap(self, out_path: str, width: int, height: int, fps: float,
                    duration: float) -> None:
        """空档：一段纯黑、无音轨的视频。"""
        tmp_path = _part_path(out_path)
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r={_f(fps)}",
            "-t", _f(max(0.02, duration)), "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-pix_fmt", "yuv420p", "-r", _f(fps),
            "-g", str(max(1, int(round(fps * 2)))), tmp_path,
        ]
        self._run_atomic(cmd, tmp_path, out_path)

    def _encode_one(self, position: int, clip: TimelineClip, out_path: str,
                    total: int, width: int, height: int, fps: float) -> None:
        """切一段，失败时把错误升级成带镜头序号的那个版本。"""
        try:
            self._encode_segment(clip, out_path, position, total, width, height, fps)
        except SegmentError:
            raise
        except FFmpegError as exc:
            raise SegmentError(exc.cmd, exc.code, exc.stderr,
                               shot_index=position, shot_name=clip.name,
                               total_shots=total, log_path=self._log_path) from exc

    @property
    def zoom_engine(self) -> str:
        """Ken-Burns 的实现方式，见 :data:`ZOOM_ENGINES`。

        写错值不报错、退回默认：这是「让片子渲出来」比「参数校验」重要的场合，
        一个错拼的 ``--opt`` 不该把整条渲染拦住。
        """
        raw = str(self.options.get("zoom_engine") or "").strip().lower()
        return raw if raw in ZOOM_ENGINES else DEFAULT_ZOOM_ENGINE

    def _segment_usable(self, path: str, expected: float) -> Tuple[bool, str]:
        """缓存片段还能不能用：非空、读得出、时长与计划一致。

        只比「有没有字节」是不够的——被中断的编码会留下几 KB 的半截 mp4，
        那种文件拼进成片就是一段画面凭空没了，而且成片体积、响度都正常。
        """
        if not _has_bytes(path):
            return False, "空文件"
        if not self._verify_cache():
            return True, ""
        try:
            info = media.probe(path, self.paths, use_cache=False)
        except Exception:  # noqa: BLE001 — 读不出来就是不完整，别拦渲染
            return False, "读不出来（文件头没写完）"
        if not info.has_video:
            return False, "没有视频流"
        if expected > 0:
            tolerance = max(0.15, expected * 0.05)
            if abs(info.duration - expected) > tolerance:
                return False, f"时长 {info.duration:.2f}s 对不上"
        return True, ""

    def _verify_cache(self) -> bool:
        raw = self.options.get("verify_cache")
        if raw is None or raw == "":
            return True
        return str(raw).strip().lower() not in ("0", "false", "no", "off")

    def _sweep_leftovers(self, build_dir: str) -> int:
        """清掉上次中断留下的 ``*.part.*``，返回清掉几个。

        ``_run_atomic`` 会把自己的临时文件收拾干净，但进程被直接杀掉时来不及——
        那些文件名字与缓存不同、永远不会被复用，只会一直占磁盘。只清 30 分钟前的：
        另一个 cutwright 进程可能正在写同目录的临时文件，删掉「刚创建 2 秒」的
        那个会让它的编码失败。
        """
        if not os.path.isdir(build_dir):
            return 0
        cutoff = time.time() - _LEFTOVER_AGE_S
        removed = 0
        try:
            names = os.listdir(build_dir)
        except OSError:
            return 0
        for name in names:
            if ".part." not in name:
                continue
            path = os.path.join(build_dir, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed += 1
            except OSError:
                continue
        return removed

    def _jobs(self, pending: int) -> int:
        """并行路数：选项优先，否则按 CPU 与待切数量取小的那个。"""
        raw = self.options.get("jobs")
        if raw is None or raw == "":
            cpu = os.cpu_count() or 1
            return max(1, min(4, cpu, max(1, pending)))
        try:
            return max(1, min(32, int(raw), max(1, pending)))
        except (TypeError, ValueError):
            return 1

    def _encode_segment(self, clip: TimelineClip, out_path: str, position: int,
                        total: int, width: int, height: int, fps: float) -> None:
        """把一个镜头切成标准化的 h264 片段（固定尺寸/帧率/像素格式）。"""
        info = None if clip.still else media.probe(clip.source, self.paths)
        chain = self._segment_filter(clip, info, width, height, fps)
        preview = bool(self.options.get("preview", False))
        crf = str(PREVIEW_SEGMENT_CRF if preview else SEGMENT_CRF)
        preset = PREVIEW_PRESET if preview else "medium"
        if clip.still:
            # 静帧：一张图铺成 src_dur 长的视频。没有入点，也没法 -ss 到图片里。
            source_args = ["-loop", "1", "-t", _f(clip.src_dur), "-i", clip.source]
        else:
            source_args = ["-ss", _f(clip.src_in), "-t", _f(clip.src_dur),
                           "-i", clip.source]
        tmp_path = _part_path(out_path)
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            *source_args,
            "-filter:v", chain,
            "-an",
            "-c:v", "libx264", "-preset", preset, "-crf", crf,
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-r", _f(fps), "-g", str(max(1, int(round(fps * 2)))),
            tmp_path,
        ]
        try:
            self._run_atomic(cmd, tmp_path, out_path)
        except FFmpegError as exc:
            # 附带镜头序号往上抛：不带序号的话，40 个镜头里坏一个只能靠猜。
            raise SegmentError(exc.cmd, exc.code, exc.stderr,
                               shot_index=position, shot_name=clip.name,
                               total_shots=total, log_path=self._log_path) from exc

    def _segment_filter(self, clip: TimelineClip, info: Optional[media.MediaInfo],
                        width: int, height: int, fps: float) -> str:
        """拼一个镜头的滤镜链。顺序按「色彩 → 时间 → 构图」排，不能随意调。

        Ken-Burns 必须在 2 倍画布上做：在原尺寸上推近会立刻糊掉，因为每帧的
        采样源只有实际像素那么多。
        """
        parts: List[str] = []
        if info is not None and info.is_hdr:
            parts.append(HDR_TONEMAP)
        if info is not None and info.is_full_range:
            # 手机/相机常见的 full range 素材直接进 tv range 会过曝。
            parts.append("scale=in_range=full:out_range=tv")
        if not clip.still and abs(float(clip.speed) - 1.0) > 1e-6:
            parts.append(f"setpts=PTS/{_f(clip.speed)}")

        cx = _f(clip.cx)
        if clip.zoom in ("in", "out"):
            big_w, big_h = width * 2, height * 2
            parts.append(f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase")
            parts.append(f"crop={big_w}:{big_h}:x=(iw-{big_w})*{cx}")
            amt = abs(float(clip.zoom_amount))
            if self.zoom_engine == "zoompan":
                frames = max(1, int(round(clip.tl_dur * fps)))
                if clip.zoom == "in":
                    expr = f"min(1+{_f(amt)}*on/{frames},1+{_f(amt)})"
                else:
                    expr = f"max(1.0,1+{_f(amt)}-{_f(amt)}*on/{frames})"
                parts.append(
                    f"zoompan=z='{expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                    f":d=1:s={width}x{height}:fps={_f(fps)}"
                )
            else:
                # 逐帧改缩放比例再按定尺寸居中裁剪：等效于「窗口越来越小」，
                # 但走的是可并行的 scale，不是 zoompan 的单线程逐帧采样。
                #
                # 缩放目标写成 ``width*factor``（而不是 iw*factor）：画布是 2 倍，
                # factor=1 时正好把它压回 width——那一帧就是「整幅画面」，
                # 与 zoompan 的 z=1 等价。factor 最大 1+amt 时窗口缩到 1/(1+amt)。
                frames = max(1, int(round(clip.tl_dur * fps)))
                if clip.zoom == "in":
                    factor = f"1+{_f(amt)}*n/{frames}"
                else:
                    factor = f"1+{_f(amt)}*(1-n/{frames})"
                parts.append(
                    f"scale=w=trunc({width}*({factor})/2)*2:h=-2:eval=frame"
                )
                parts.append(f"crop={width}:{height}")
        else:
            parts.append(f"scale={width}:{height}:force_original_aspect_ratio=increase")
            parts.append(f"crop={width}:{height}:x=(iw-{width})*{cx}")
        parts.append(f"fps={_f(fps)}")
        parts.append("setsar=1")
        return ",".join(parts)

    def _concat_segments(self, segments: Sequence[str], build_dir: str) -> str:
        """用 concat demuxer 拼片段。``-c copy`` 不重编码，所以很快。"""
        base = os.path.join(build_dir, "base.mp4")
        listing = os.path.join(build_dir, "segments.txt")
        self._write_concat_list(listing, segments)
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", listing,
            "-c", "copy", "-movflags", "+faststart", base,
        ]
        self._run(cmd)
        return base

    # -- 环境声 ------------------------------------------------------------ #
    def _build_ambient(self, timeline: Timeline, build_dir: str,
                       warnings: List[str]) -> Optional[str]:
        """从原素材抽回每个镜头的现场声，拼成一条与画面等长的环境声。

        全部镜头都没有音轨时返回 ``None``（整条片子静音），这是正常情况：
        GIF、屏幕录制、部分 A7S3 视频都可能没有音轨，为此报错没有意义。
        """
        infos: List[Optional[media.MediaInfo]] = []
        for clip in timeline.clips:
            # 静帧没有音轨，也不该去 ffprobe 一张 png 的时长。
            infos.append(None if clip.still else media.probe(clip.source, self.paths))
        if not any(info is not None and info.has_audio for info in infos):
            self._note("所有素材都没有音轨，跳过环境声")
            return None

        chunks: List[str] = []
        cursor = 0.0
        for clip, info in zip(timeline.clips, infos):
            gap = float(clip.tl_start) - cursor
            if gap > 0.001:
                # 画面那边补了黑场，声音这边也得补静音，否则整条音轨左移。
                silent = os.path.join(build_dir, "amb_gap_%03d.wav" % len(chunks))
                self._silence(gap, silent)
                chunks.append(silent)
                cursor += gap
            raw = os.path.join(build_dir, f"amb_{clip.index:03d}.wav")
            if info is not None and info.has_audio:
                self._extract_ambient(clip, raw, warnings)
            else:
                # 没音轨的镜头（含静帧）补等长短静音，否则后面每一段都会右移，
                # 环境声就和画面对不上了。
                self._silence(clip.tl_dur, raw)
            chunks.append(self._level_ambient(raw, clip, build_dir))
            cursor = max(cursor, float(clip.tl_end))

        ambient = os.path.join(build_dir, "ambient.wav")
        self._concat_audio(chunks, ambient)
        return ambient

    def _extract_ambient(self, clip: TimelineClip, out_wav: str,
                         warnings: List[str]) -> None:
        """抽一个镜头的现场声。``highpass=f=50`` 去掉风声/空调声的低频轰鸣。

        变速的镜头必须让声音跟着变：画面用了 ``setpts``，声音若原样抽出来再截到
        ``tl_dur``，听到的是「前 N 秒原声」而不是「同一段被加快」，声音和嘴型
        （或动作声）就对不上了。``atempo`` 保音高不变，正好配 ``setpts``。
        """
        chain = ["highpass=f=50"]
        speed = float(clip.speed)
        if abs(speed - 1.0) > 1e-6:
            chain.append(_atempo_chain(speed))
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", _f(clip.src_in), "-t", _f(clip.src_dur), "-i", clip.source,
            "-vn", "-ac", "2", "-ar", "48000", "-af", ",".join(chain),
            out_wav,
        ]
        try:
            self._run(cmd)
        except FFmpegError as exc:
            # 有音轨但抽不出来（坏数据流 / 编码不支持）不该毁掉整条片子。
            warnings.append(f"镜头 {clip.index} 环境声抽取失败，已用静音代替: {exc.code}")
            self._silence(clip.tl_dur, out_wav)

    def _silence(self, duration: float, out_wav: str) -> None:
        """生成一段等长静音（48kHz 立体声），用来占位。"""
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", _f(max(0.01, duration)), "-c:a", "pcm_s16le", out_wav,
        ]
        self._run(cmd)

    def _level_ambient(self, raw_wav: str, clip: TimelineClip, build_dir: str) -> str:
        """把一段环境声压到统一响度（约 -20 dBFS）并加淡入淡出。

        统一到 -20 而不是 -14：环境声是**底**，不是主体，人声/BGM 才是。
        增益限制在 [-10, +24] dB：再压就听不见了，再抬就把底噪放大成噪音。
        """
        mean = media.mean_volume_db(raw_wav, self.paths)
        if mean is None:
            gain = 0.0
        else:
            gain = max(-10.0, min(24.0, -20.0 - mean))

        duration = max(0.05, float(clip.tl_dur))
        fade = min(AMBIENT_FADE, duration / 4.0)
        chain = (
            f"volume={_f(gain)}dB,"
            f"afade=t=in:st=0:d={_f(fade)},"
            f"afade=t=out:st={_f(duration - fade)}:d={_f(fade)},"
            f"alimiter=limit=0.95"
        )
        out_wav = os.path.join(build_dir, f"amb_g_{clip.index:03d}.wav")
        cmd = [
            self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", raw_wav, "-af", chain, "-t", _f(duration),
            "-ac", "2", "-ar", "48000", out_wav,
        ]
        try:
            self._run(cmd)
        except FFmpegError:
            # 量不出音量时的窄带极端情况：退回原始音频，至少别丢声。
            return raw_wav
        return out_wav

    def _concat_audio(self, chunks: Sequence[str], out_wav: str) -> None:
        """把逐段音频拼成一条。

        用 ``concat`` 滤镜而不是 concat demuxer：wav 的头里有 RIFF 长度字段，
        demuxer + copy 拼出来的时长经常对不上，而这里所有块都是 48k/立体声/s16，
        滤镜拼接没有格式协商问题。
        """
        cmd: List[str] = [self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
        for chunk in chunks:
            cmd.extend(["-i", chunk])
        streams = "".join(f"[{i}:a]" for i in range(len(chunks)))
        graph = f"{streams}concat=n={len(chunks)}:v=0:a=1[out]"
        cmd.extend(["-filter_complex", graph, "-map", "[out]",
                    "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", out_wav])
        self._run(cmd)

    # -- 字幕 / 叠加层 ------------------------------------------------------ #
    def _render_texts(self, timeline: Timeline, text_dir: str,
                      width: int, height: int) -> List[Tuple[TimelineText, str]]:
        """把可见字幕逐条渲成 canvas 同尺寸的透明 PNG。

        文件名带上文案与样式的摘要：只带 index 会让「改了文案但没换 index」的
        重渲复用旧图，那是比多几张 PNG 严重得多的 bug。
        """
        out: List[Tuple[TimelineText, str]] = []
        for item in timeline.texts:
            if not item.visible:
                continue
            digest = _style_digest(item, width, height)
            png = os.path.join(text_dir, f"text_{item.index:03d}_{digest}.png")
            if not (os.path.exists(png) and os.path.getsize(png) > 0):
                text.render_text_png(item.text, item.style, (width, height), png)
                self._note(f"字幕 #{item.index} → {os.path.basename(png)}")
            out.append((item, png))
        return out

    def _collect_overlays(self, timeline: Timeline,
                          warnings: List[str]) -> List[Tuple[TimelineOverlay, str]]:
        """收集叠加层图片。缺文件的记 warning 并跳过——一个 logo 丢了不该毁掉成片。"""
        out: List[Tuple[TimelineOverlay, str]] = []
        for item in timeline.overlays:
            if os.path.isfile(item.image):
                out.append((item, item.image))
            else:
                warnings.append(f"叠加层 #{item.index} 图片不存在，已跳过: {item.image}")
                self._note(f"叠加层 #{item.index} 缺文件，跳过: {item.image}")
        return out

    # -- 合成 -------------------------------------------------------------- #
    def _compose(self, base: str, film: str, total: float, fps: float,
                 texts: Sequence[Tuple[TimelineText, str]],
                 overlays: Sequence[Tuple[TimelineOverlay, str]],
                 ambient: Optional[str], timeline: Timeline,
                 warnings: List[str]) -> None:
        """叠字幕/叠加层、混音、整体淡入淡出，编出成片。

        每个图片输入都用 ``-loop 1 -t {时长}`` 变成一段有时长的视频流，再靠
        ``setpts`` 挪到它在时间线上的位置。这样 ``fade`` 的 ``st`` 可以直接写
        绝对时间，不必给每条字幕单独造一个 shift 变量。
        """
        cmd: List[str] = [self.paths.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                          "-i", base]
        index = 1
        layers: List[str] = []          # 每一层已经算好的 [label]
        graph: List[str] = []

        for item, png in texts:
            start = max(0.0, float(item.tl_start))
            dur = max(0.04, float(item.tl_dur))
            cmd.extend(["-loop", "1", "-framerate", _f(fps), "-t", _f(dur), "-i", png])
            label = f"t{index}"
            graph.append(self._layer_graph(index, label, start, dur, TEXT_FADE, TEXT_FADE))
            layers.append(f"[{label}]")
            index += 1

        for item, png in overlays:
            start = max(0.0, float(item.tl_start))
            dur = max(0.04, float(item.tl_dur))
            fade_in = max(0.0, float(item.fade))
            fade_out = fade_in if item.fade_out else 0.0
            cmd.extend(["-loop", "1", "-framerate", _f(fps), "-t", _f(dur), "-i", png])
            label = f"o{index}"
            graph.append(self._layer_graph(index, label, start, dur, fade_in, fade_out))
            layers.append(f"[{label}]")
            index += 1

        # 视频主链：底片 → 调色 → 逐层叠加 → 整体淡入淡出 → yuv420p
        current = "0:v"
        grade = str(self.options.get("grade") or "").strip()
        if grade:
            graph.append(f"[{current}]{grade}[g0]")
            current = "g0"
        for number, layer in enumerate(layers, start=1):
            out_label = f"v{number}"
            options = self._overlay_options(texts, overlays, number)
            graph.append(f"[{current}]{layer}{options}[{out_label}]")
            current = out_label

        fade_in = float(self.options.get("fade_in", DEFAULT_FADE_IN))
        fade_out = float(self.options.get("fade_out", DEFAULT_FADE_OUT))
        tail: List[str] = []
        if fade_in > 0:
            tail.append(f"fade=t=in:st=0:d={_f(fade_in)}")
        if fade_out > 0:
            start = max(0.0, total - fade_out)
            tail.append(f"fade=t=out:st={_f(start)}:d={_f(fade_out)}")
        tail.append("format=yuv420p")
        graph.append(f"[{current}]{','.join(tail)}[vout]")

        audio_graph: List[str] = []
        music_pads: List[str] = []
        voice_pads: List[str] = []
        ambient_src: Optional[str] = None

        # 环境声是「主音轨」：amix 的 duration=first 以它为总长度，画面有多长
        # 音轨就有多长，不会被某段 BGM 截短。
        if ambient:
            cmd.extend(["-i", ambient])
            ambient_src = f"{index}:a"
            index += 1

        for item in self._music_items(timeline):
            start = max(0.0, float(item.tl_start))
            dur = max(0.04, float(item.tl_dur))
            src_in = max(0.0, float(item.src_in))
            if not os.path.isfile(item.source):
                warnings.append(f"配乐 #{item.index} 文件不存在，已跳过: {item.source}")
                continue
            cmd.extend(["-ss", _f(src_in), "-t", _f(dur), "-i", item.source])
            pad = f"m{index}"
            need_loop = self._music_needs_loop(item, src_in, dur, warnings)
            audio_graph.append(self._music_graph(index, pad, item, start, dur,
                                                 loop=need_loop))
            music_pads.append(f"[{pad}]")
            index += 1

        # 旁白 / 音效：不是配乐，所以不循环，也不进 ducking 的侧链——
        # 被环境声压下去的该是 BGM，不是台词本身。
        for item in self._voice_items(timeline):
            start = max(0.0, float(item.tl_start))
            dur = max(0.04, float(item.tl_dur))
            src_in = max(0.0, float(item.src_in))
            if not os.path.isfile(item.source):
                warnings.append(f"音频 #{item.index} 文件不存在，已跳过: {item.source}")
                continue
            cmd.extend(["-ss", _f(src_in), "-t", _f(dur), "-i", item.source])
            pad = f"v{index}"
            audio_graph.append(self._music_graph(index, pad, item, start, dur,
                                                 loop=False))
            voice_pads.append(f"[{pad}]")
            index += 1

        # 配乐链要先声明：下面的混音图会引用这些 [mN] 标签。
        graph.extend(audio_graph)

        mix_out = "[aout]"
        mixed = bool(ambient_src) or bool(music_pads) or bool(voice_pads)
        if mixed:
            pads: List[str] = []
            if ambient_src and music_pads and self._duck_enabled():
                # 人声盖住配乐：环境声当侧链，BGM 在被压的那几秒自己让路。
                # 固定 0.30 音量做不到这件事——它只能让配乐整体偏小。
                graph.append(f"[{ambient_src}]asplit=2[amb0][amb1]")
                graph.append(self._merge_pads(music_pads, "mus0"))
                graph.append(
                    f"[mus0][amb1]sidechaincompress="
                    f"threshold={_f(self._duck_threshold())}"
                    f":ratio={_f(self._duck_ratio())}"
                    ":attack=20:release=350[mus1]")
                pads.extend(["[amb0]", "[mus1]"])
            else:
                if ambient_src:
                    pads.append(f"[{ambient_src}]")
                if music_pads:
                    graph.append(self._merge_pads(music_pads, "mus0"))
                    pads.append("[mus0]")
            if voice_pads:
                graph.append(self._merge_pads(voice_pads, "oth0"))
                pads.append("[oth0]")
            if len(pads) == 1:
                graph.append(f"{pads[0]}anull[aout]")
            else:
                graph.append("".join(pads)
                             + f"amix=inputs={len(pads)}:duration=first"
                               ":normalize=0[aout]")

        if mixed:
            target = self._loudness_target()
            if target is not None:
                quiet = self._quiet_lufs(ambient, list(music_pads) + list(voice_pads))
                if quiet is not None:
                    # 整片几乎没有声音时 loudnorm 会把底噪一路拉上来（实测 -65 LUFS
                    # 的片子被拉到 -14，等于把电流声放大 50 dB）。宁可保持原样。
                    warnings.append(
                        "整片几乎没有声音（%.0f LUFS），跳过响度归一化"
                        "——拉满只会把底噪抬起来" % quiet)
                    target = None
            if target is not None:
                # 每个镜头只对齐到 -20 dBFS，混完整体还是偏轻；成片这一层必须
                # 有响度归一化，否则手机上听着比参考片小一截。
                graph.append(f"[aout]loudnorm=I={_f(target)}:TP=-1.0:LRA=11[afin]")
                mix_out = "[afin]"

        cmd.extend(["-filter_complex", ";".join(graph), "-map", "[vout]"])
        if mixed:
            cmd.extend(["-map", mix_out, "-c:a", "aac", "-b:a", "192k",
                        "-ar", "48000", "-ac", "2"])
        else:
            cmd.append("-an")

        crf = int(self.options.get("crf", 26 if self.options.get("preview") else 18))
        preset = str(self.options.get("preset")
                     or ("veryfast" if self.options.get("preview") else "slow"))
        cmd.extend([
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-t", _f(total), film,
        ])
        callback = self.options.get("on_compose_progress")
        if callable(callback):
            # -progress 把进度行写到 stdout（默认 stderr 会被 -loglevel error 吞掉）。
            cmd[2:2] = ["-progress", "pipe:1", "-nostats"]
            self._run_with_progress(cmd, total, callback)
        else:
            self._run(cmd)

    def _run_with_progress(self, cmd: Sequence[str], total: float, callback) -> None:
        """跑一条 ffmpeg，边跑边按 ``-progress`` 的 ``out_time_us`` 回报百分比。

        合成是整片重编码，长片要好几分钟；以前这期间终端上一个字都没有。这里读
        ffmpeg 的进度流（stdout），按 ``total`` 折算成百分比。stderr 必须另开线程
        排空，否则管道写满会把 ffmpeg 卡住。
        """
        import subprocess
        import threading

        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        errors: List[bytes] = []

        def drain() -> None:
            if proc.stderr is None:
                return
            for chunk in proc.stderr:
                errors.append(chunk)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()

        last = -10
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith(("out_time_us=", "out_time_ms=")):
                        continue
                    value = line.split("=", 1)[1].strip()
                    if not value.isdigit():
                        continue          # 片头那几行是 N/A
                    done = int(value) / 1_000_000.0
                    pct = 100 if total <= 0 else min(100, int(done / total * 100))
                    if pct >= last + 5:
                        last = pct
                        callback(pct, done, total)
        finally:
            proc.wait()
            reader.join(timeout=2)

        if proc.returncode != 0:
            raise FFmpegError(cmd, proc.returncode,
                              b"".join(errors).decode("utf-8", "replace"))
        if last < 100:
            # ffmpeg 收尾时不一定再吐一行，这里补上 100%，别让终端停在 99%。
            callback(100, total, total)

    def _overlay_options(self, texts: Sequence[Tuple[TimelineText, str]],
                         overlays: Sequence[Tuple[TimelineOverlay, str]],
                         number: int) -> str:
        """算出某层的 overlay 参数（位置、enable 窗口）。

        ``texts``/``overlays`` 与 ``layers`` 顺序一致：前 N 个是字幕，后面是叠加层。
        """
        text_count = len(texts)
        if number <= text_count:
            item = texts[number - 1][0]
            start, end = float(item.tl_start), float(item.tl_start) + float(item.tl_dur)
            return f"overlay=0:0:enable='between(t,{_f(start)},{_f(end)})'"

        item = overlays[number - text_count - 1][0]
        start = float(item.tl_start)
        end = start + float(item.tl_dur)
        x = int(self.options.get("overlay_x", 0) or 0)
        offset = self._offset_expression(item, start)
        if offset:
            return (f"overlay=x={x}:y='{offset}'"
                    f":enable='between(t,{_f(start)},{_f(end)})'")
        return f"overlay=x={x}:y=0:enable='between(t,{_f(start)},{_f(end)})'"

    def _offset_expression(self, item: TimelineOverlay, start: float) -> str:
        """叠加层的 y 偏移表达式：滑动入场 + 正弦浮动，都写成 t 的函数。

        用表达式而不是给每层造一格 ``setpts`` 动画：overlay 的 y 每帧求值，
        一层一个串就够了，滤镜图也短。
        """
        terms: List[str] = []
        slide = float(item.slide_px or 0.0)
        if abs(slide) > 1e-6:
            slide_dur = max(1e-3, float(item.slide_dur or 0.0))
            terms.append(
                f"{_f(slide)}*max(0,1-min(1,max(0,(t-{_f(start)})/{_f(slide_dur)})))"
            )
        amp = float(item.float_amp or 0.0)
        if abs(amp) > 1e-6:
            period = max(1e-3, float(item.float_period or 4.0))
            terms.append(
                f"{_f(amp)}*sin(2*PI*(t-{_f(start)})/{_f(period)})"
            )
        if not terms:
            return ""
        return "+".join(terms) if len(terms) > 1 else terms[0]

    def _layer_graph(self, input_index: int, label: str, start: float, dur: float,
                     fade_in: float, fade_out: float) -> str:
        """把一张静止 PNG 变成本层的一段 rgba 视频流（按时序淡入淡出）。"""
        parts = ["format=rgba", f"setpts=PTS+{_f(start)}/TB"]
        if fade_in > 0:
            parts.append(f"fade=t=in:st={_f(start)}:d={_f(min(fade_in, dur))}:alpha=1")
        if fade_out > 0:
            fade_start = max(0.0, start + dur - min(fade_out, dur))
            parts.append(f"fade=t=out:st={_f(fade_start)}:d={_f(min(fade_out, dur))}:alpha=1")
        return f"[{input_index}:v]{','.join(parts)}[{label}]"

    def _quiet_lufs(self, ambient: Optional[str],
                    music_pads: Sequence[str]) -> Optional[float]:
        """整片是不是「几乎无声」。返回测到的 LUFS，不是就返回 None。

        只看环境声：有配乐就说明片子里本来就有声音，不该跳过归一化。
        """
        if music_pads or not ambient:
            return None
        lufs = media.integrated_loudness(ambient, self.paths)
        if lufs is None or lufs > QUIET_LUFS:
            return None
        return lufs

    def _duck_enabled(self) -> bool:
        """配乐要不要给人声让路。默认开；``--opt duck=false`` 关掉。"""
        return bool(self.options.get("duck", True))

    def _duck_threshold(self) -> float:
        raw = self.options.get("duck_threshold", 0.05)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 0.05
        return value if 0.001 <= value <= 1.0 else 0.05

    def _duck_ratio(self) -> float:
        raw = self.options.get("duck_ratio", 8.0)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 8.0
        return value if 1.0 <= value <= 20.0 else 8.0

    def _loudness_target(self) -> Optional[float]:
        """成片目标响度（LUFS）。``loudness=false`` / ``0`` 关掉这一层。"""
        raw = self.options.get("loudness", DEFAULT_LOUDNESS)
        if raw is None or raw is False or raw == 0:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_LOUDNESS
        return value if -40.0 < value < 0.0 else DEFAULT_LOUDNESS

    def _music_needs_loop(self, item: TimelineAudio, src_in: float, dur: float,
                          warnings: List[str]) -> bool:
        """配乐比该段短的时候要不要循环。

        不循环的后果不是「音乐短一点」，而是**后半段彻底静音**——`amix` 以环境声
        长度为准，配乐早没了就是没了，用户听起来像忘了配音。默认循环；
        ``music_loop=false`` 时只警告不循环，留给知道自己在干什么的人。
        """
        if not bool(self.options.get("music_loop", True)):
            return False
        try:
            available = float(media.probe(item.source, self.paths).duration) - src_in
        except Exception:            # 探不出来就别自作主张，按原样铺
            return False
        if available <= 0 or available >= dur - 0.05:
            return False
        warnings.append(
            "配乐只有 %.1fs，要铺 %.1fs：已循环播放（接缝处可能有跳音），"
            "换更长的曲子更稳妥" % (max(0.0, available), dur))
        return True

    def _music_graph(self, input_index: int, pad: str, item: TimelineAudio,
                     start: float, dur: float, *, loop: bool = False) -> str:
        """配乐：按 gain_db 调音量、裁到该段时间、延迟到 tl_start、末尾淡出。"""
        fade = min(1.0, dur / 3.0)
        delay_ms = max(0, int(round(start * 1000)))
        chain: List[str] = []
        if loop:
            # aloop 的 size 是样本数，给个足够大的值等于「无限循环」；
            # 真正的长度由后面的 atrim 决定。
            chain.append("aloop=loop=-1:size=2147483647")
        chain += [
            f"volume={_f(float(item.gain_db))}dB",
            f"atrim=0:{_f(dur)}",
            "asetpts=PTS-STARTPTS",
        ]
        # afade 必须排在 adelay **之前**：afade 的 st 是相对流自身时间轴的，
        # 而 adelay 会把整条流右移 tl_start。反过来写的话，延迟 1s 的配乐
        # 会被在 0.67–1.0s 淡出成 0，之后一个音都不剩（实测整条音轨 -91 dB）。
        if fade > 0:
            chain.append(f"afade=t=out:st={_f(max(0.0, dur - fade))}:d={_f(fade)}")
        chain.append(f"adelay={delay_ms}|{delay_ms}")
        # sidechaincompress 要求主路与侧链采样率/声道一致，这里统一成成片规格。
        chain.append("aresample=48000")
        chain.append("aformat=sample_fmts=fltp:channel_layouts=stereo")
        return f"[{input_index}:a]{','.join(chain)}[{pad}]"

    # -- 小工具 ------------------------------------------------------------ #
    def _music_items(self, timeline: Timeline) -> List[TimelineAudio]:
        return [item for item in timeline.audios if item.kind == "music"]

    def _voice_items(self, timeline: Timeline) -> List[TimelineAudio]:
        """旁白与音效（``kind`` 不是 ``music`` 的音频段）。

        schema 允许 ``music`` / ``sfx`` / ``vo`` 三种，混音却只认 ``music`` 的话，
        剩下两种会被**静默丢弃**：成片没有音轨，而 ``qc`` 的 ``audio_exists``
        只检查文件在不在盘上，照样报「音频都在」。所以这里一并收进来。
        """
        return [item for item in timeline.audios if item.kind != "music"]

    def _merge_pads(self, pads: Sequence[str], label: str) -> str:
        """把若干条音轨并成一条。单条时不能走 ``amix``（``inputs=1`` 会报错）。"""
        if len(pads) == 1:
            return f"{pads[0]}anull[{label}]"
        return "".join(pads) + (
            f"amix=inputs={len(pads)}:duration=first:normalize=0[{label}]")

    def _total_duration(self, timeline: Timeline) -> float:
        if timeline.duration and timeline.duration > 0:
            return float(timeline.duration)
        return sum(float(clip.tl_dur) for clip in timeline.clips)

    def _progress(self, index: int, total: int, name: str) -> None:
        """调用 options 里的 ``on_progress(idx, total, name)``。

        回调炸了不能影响渲染：进度条是给人看的，不是渲染的一部分。
        """
        callback = self.options.get("on_progress")
        if callable(callback):
            try:
                callback(index, total, name)
            except Exception as exc:      # noqa: BLE001 - 故意吞掉
                self._note(f"on_progress 回调异常（已忽略）: {type(exc).__name__}: {exc}")

    def _write_concat_list(self, listing: str, media_paths: Sequence[str]) -> None:
        """写 concat demuxer 的清单文件。

        路径里的单引号要按 ffmpeg 的规则写成 ``'\\''``；反斜杠统一换成正斜杠，
        免得 Windows 路径里的 ``\\`` 被当成转义。
        """
        with open(listing, "w", encoding="utf-8") as handle:
            handle.write("ffconcat version 1.0\n")
            for path in media_paths:
                clean = os.path.abspath(path).replace("\\", "/").replace("'", r"'\''")
                handle.write(f"file '{clean}'\n")

    def _run(self, cmd: Sequence[str]) -> str:
        """执行一条 ffmpeg 命令，成功返回 stdout，失败由 :func:`media.run` 抛错。

        每条命令都写进 render.log：出问题时用户把日志一贴，就能看出是哪一步、
        哪条滤镜链坏了。
        """
        self._note("$ " + _join_cmd(cmd))
        return media.run(list(cmd))

    def _run_atomic(self, cmd: Sequence[str], tmp_path: str, final_path: str) -> str:
        """先写 ``.part``，成功了再改名——缓存目录里不该出现写了一半的成品。

        中断时留下的是 ``*.part``：它不叫 ``seg_<摘要>.mp4``，所以永远不会被
        当成缓存命中，也就不会把半截画面拼进成片。
        """
        try:
            out = self._run(cmd)
        except BaseException:
            _discard(tmp_path)
            raise
        try:
            os.replace(tmp_path, final_path)
        except OSError as exc:
            _discard(tmp_path)
            raise FFmpegError(
                cmd, 1,
                "写缓存切片失败（%s）：%s 可能正被别的进程占用。"
                "等另一个构建结束，或换一个 -o 目录。"
                % (exc.__class__.__name__, final_path)) from exc
        return out

    def _note(self, message: str) -> None:
        handle = getattr(self, "_log_handle", None)
        if handle is not None:
            # 切片是并行的，日志句柄必须串行写：两个线程同时 write+flush
            # 会把行交错成半句，出问题时的日志就成了新的问题。
            lock = getattr(self, "_log_lock", None)
            if lock is None:
                lock = self._log_lock = threading.Lock()
            with lock:
                handle.write(message + "\n")
                handle.flush()

    def _announce(self, message: str) -> None:
        """写日志，同时（若挂了 ``on_note``）让 CLI 把它打到终端。

        有些话不只是给日志看的：比如「开始合成成片」——这一步要整片重编码，
        长片要等好几分钟，之前这段时间终端上一点动静都没有。
        """
        self._note(message)
        callback = self.options.get("on_note")
        if callable(callback):
            try:
                callback(message)
            except Exception as exc:      # noqa: BLE001 - 打日志失败不该影响渲染
                self._note(f"on_note 回调异常（已忽略）: {type(exc).__name__}: {exc}")

    def _cleanup(self, build_dir: str) -> None:
        import shutil

        shutil.rmtree(build_dir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 格式化小工具
# --------------------------------------------------------------------------- #
def _f(value: float, digits: int = 4) -> str:
    """把数字写成 ffmpeg 喜欢的短形式：``0.5`` 而不是 ``0.500000``。

    定点数越短，日志越好读；顺便避免浮点尾巴（``1.20000000001``）被当成不同
    的时间点。整数会退化成 ``1``，ffmpeg 接受。
    """
    text_value = f"{float(value):.{digits}f}"
    if "." in text_value:
        text_value = text_value.rstrip("0").rstrip(".")
    return text_value or "0"


def _atempo_chain(speed: float) -> str:
    """把任意变速比拆成 ffmpeg ``atempo`` 能接受的一串（单级只吃 0.5–2.0）。

    2.0 以上的倍速（或 0.25 的长慢镜）单级 ``atempo`` 会直接报错，
    所以按 2 / 0.5 逐级拆开再串起来。``planner`` 把 speed 限在 0.25–4.0，
    但手写分镜表可以写任意值，这里不假设输入合法。
    """
    ratio = float(speed)
    if ratio <= 0:
        return "atempo=1.0"
    parts: List[str] = []
    while ratio > 2.0:
        parts.append(f"atempo={_f(2.0)}")
        ratio /= 2.0
    while ratio < 0.5:
        parts.append(f"atempo={_f(0.5)}")
        ratio /= 0.5
    parts.append(f"atempo={_f(ratio)}")
    return ",".join(parts)


def _has_bytes(path: str) -> bool:
    """文件存在且非空——编码到一半被杀掉会留下 0 字节的片子，别信它。"""
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _discard(path: str) -> None:
    """删掉中间产物；删不掉也不该盖掉真正的错误。"""
    try:
        os.remove(path)
    except OSError:
        pass


# 同一次构建里切片是并行的，计数器保证临时文件名互不相同。
_PART_COUNTER = itertools.count(1)


# 同一条片子的两个构建进程写同一个输出目录时，切片缓存是安全的（临时文件名带 pid 与
# 序号、改名是原子的），但最后的 compose 落在同一个 ``<name>.mp4`` 上——两个 ffmpeg
# 同时写一个文件，成品会变成「Invalid NAL unit size」。这里给输出目录加一把软锁：
# 拿不到就明确拒绝，别让用户事后才发现片子是坏的。
_OUT_LOCKS = {}


def _unlock_out_dir(out_dir: str) -> None:
    """释放输出目录的锁并删掉锁文件。重复调用安全（atexit 也会调一次）。"""
    handle = _OUT_LOCKS.pop(out_dir, None)
    if handle is None:
        return
    path = os.path.join(out_dir, ".cutwright.lock")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass
    try:
        os.remove(path)
    except OSError:
        pass


def _lock_out_dir(out_dir: str) -> str:
    """给输出目录加锁，返回空串表示拿到；否则返回给人看的拒绝理由。

    用操作系统的文件锁，不靠 pid 判断：进程被 kill 时锁由内核释放，下一次构建
    自然能拿到；而「先写 pid、再检查 pid 还活着」在 pid 复用或僵尸进程上会误判。
    """
    import atexit

    if out_dir in _OUT_LOCKS:
        return ""
    path = os.path.join(out_dir, ".cutwright.lock")
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError as exc:
        return "输出目录不可写：%s" % exc
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("cutwright\n")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return ("输出目录正被另一个构建使用。等它结束，或换一个 -o 目录——"
                "两个进程同时往一个成片文件里写，出来的是坏文件。")
    _OUT_LOCKS[out_dir] = handle
    atexit.register(_unlock_out_dir, out_dir)
    return ""


def _part_path(path: str) -> str:
    """临时文件名。保留 ``.mp4`` 后缀——ffmpeg 靠后缀选封装器。

    文件名里带 pid 与序号：两个 cutwright 进程同时渲同一份分镜表时，目标路径
    与切片摘要都一样，若临时文件名也相同，先完成的那个把文件改走之后，另一个
    会在 ``os.replace`` 上撞 ``FileNotFoundError``（实测两个进程双双退出 1）。
    """
    base, ext = os.path.splitext(path)
    return f"{base}.part.{os.getpid()}.{next(_PART_COUNTER)}{ext or '.mp4'}"


# 残留临时文件多久算「上一次留下的」：同一条片子被并行跑两次时，另一个进程
# 可能正在写同目录的 .part 文件，太短会把人家正在写的删掉。
_LEFTOVER_AGE_S = 1800


def _segment_plans(timeline: Timeline, build_dir: str, width: int, height: int,
                   fps: float, options: dict) -> List[Tuple[int, Optional[TimelineClip],
                                                            float, str]]:
    """把时间线拆成「镜头 + 空档」的执行清单（已按时间线顺序排好）。

    空档条目形如 ``(0, None, 空档秒数, 路径)``，由 :meth:`FFmpegBackend._encode_gap`
    渲成黑场；镜头条目是 ``(镜号, clip, 0.0, 路径)``。
    """
    plans: List[Tuple[int, Optional[TimelineClip], float, str]] = []
    cursor = 0.0
    for position, clip in enumerate(timeline.clips, start=1):
        gap = float(clip.tl_start) - cursor
        if gap > 0.001:
            digest = hashlib.sha1(("gap|%d|%d|%s|%.3f"
                                   % (width, height, _f(fps), gap)).encode("utf-8")).hexdigest()[:10]
            plans.append((0, None, round(gap, 6),
                          os.path.join(build_dir, f"gap_{digest}.mp4")))
        digest = _segment_digest(clip, width, height, fps, options)
        plans.append((position, clip, 0.0, os.path.join(build_dir, f"seg_{digest}.mp4")))
        cursor = max(cursor, float(clip.tl_end))
    return plans


def _segment_digest(clip: TimelineClip, width: int, height: int, fps: float,
                    options: dict) -> str:
    """切片的内容摘要，用来做跨次复用的文件名。

    参与摘要的一切都必须**影响像素或时长**：源文件（含 mtime/size，同名换了内容
    也要重切）、入点、时长、变速、构图、画布、帧率、预览档。字幕、BGM、镜头的
    先后顺序**不进摘要**——它们不改画面，改了也不该让 40 个镜头重切。
    """
    stat_key = ""
    try:
        st = os.stat(clip.source)
        stat_key = f"{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        stat_key = "missing"
    # 推近用哪种滤镜也在摘要里：两种实现画面上有细微差别，混用缓存会得到
    # 「同一份分镜表、两次渲出来不一样」的结果。只有带推近的镜头才吃这一项，
    # 其余镜头的摘要不受影响（切缓存不用全废）。
    zoom = str(getattr(clip, "zoom", "none"))
    raw_engine = str(options.get("zoom_engine") or "").strip().lower()
    engine = raw_engine if raw_engine in ZOOM_ENGINES else DEFAULT_ZOOM_ENGINE
    payload = "\n".join([
        f"v2", os.path.abspath(clip.source), stat_key,
        "still" if getattr(clip, "still", False) else "motion",
        _f(clip.src_in), _f(clip.src_dur), _f(getattr(clip, "speed", 1.0)),
        zoom,
        engine if zoom in ("in", "out") else "-",
        _f(float(getattr(clip, "zoom_amount", 0.0))),
        _f(float(getattr(clip, "cx", 0.5))),
        str(width), str(height), _f(fps),
        "1" if bool(options.get("preview", False)) else "0",
    ])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:10]


def _join_cmd(cmd: Sequence[str]) -> str:
    """命令行的可读形式（仅用于日志，不用于执行）。"""
    try:
        return shlex.join([str(part) for part in cmd])
    except (TypeError, ValueError):       # 非字符串的怪参数
        return " ".join(str(part) for part in cmd)


def _style_digest(item: TimelineText, width: int, height: int) -> str:
    """字幕内容的短摘要，用来给缓存文件名去重。

    只取影响像素的几个字段（文案、字号、颜色、版式、**画布尺寸**），这样
    「时间改了但画面没变」的字幕还能命中缓存。

    画布尺寸必须进摘要：字幕 PNG 是渲染成 canvas 同尺寸的，只按文案记名字的话，
    先渲 540×960 再改 1080×1920，第二遍会直接把小图铺上去——字变小、位置偏。
    """
    style = item.style
    payload = "|".join([
        # 排版版本号必须进摘要：只摘要「文案 + 样式」的话，升级渲染器之后
        # 同样的文件名会命中旧 PNG，成片看起来「代码改了却没变化」。
        f"v{text.RENDER_VERSION}",
        f"{int(width)}x{int(height)}",
        item.text or "",
        _f(float(getattr(style, "font_height_px", 0.0)), 2),
        str(getattr(style, "color", "")),
        str(getattr(style, "keyword_color", "")),
        str(getattr(style, "stroke_color", "")),
        _f(float(getattr(style, "stroke_width_px", 0.0)), 2),
        str(getattr(style, "align", "")),
        str(getattr(style, "max_chars_per_line", "")),
        _f(float(getattr(style, "rotation_deg", 0.0)), 2),
        str(getattr(style, "bottom_margin_px", "")),
        str(getattr(style, "center_ratio_y", "")),
        str(getattr(style, "font", "")),
        "1" if getattr(style, "invisible", False) else "0",
    ])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]


def _overlap_spans(timeline: Timeline) -> List[Tuple[float, float]]:
    """找出时间线上被后一镜压住的区间：``[(起点, 重叠时长), ...]``。

    只用于拦错，不用于「修正」——重叠的哪一种让法（截断前镜还是后移后镜）
    都会改变导演的意图，机器不该自己选。
    """
    spans: List[Tuple[float, float]] = []
    cursor = 0.0
    for clip in sorted(timeline.clips, key=lambda c: (float(c.tl_start), int(c.index))):
        start = float(clip.tl_start)
        if start < cursor - 0.001:
            spans.append((start, round(cursor - start, 3)))
        cursor = max(cursor, float(clip.tl_end))
    return spans
