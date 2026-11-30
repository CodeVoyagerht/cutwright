"""分镜表（shotlist）的权威定义、解析与校验。

一个 shotlist 描述「一条要成片的视频」：画布、帧率、幕结构、视频段、字幕、
旁白、音频、图片叠加、文字样式。它是 cutwright 的唯一输入格式，也是所有
后端（剪映 / 达芬奇 / ffmpeg）共同的中间表示。

三条设计原则：

1. **未知字段一律保留**。用户加自己的 ``note`` / ``tags`` / 自定义键不会被丢弃，
   于是同一个 shotlist 既能喂给 cutwright，也能喂给别的工具。
2. **解析与校验分离**。``load_shotlist()`` 只把 JSON 变成对象，绝不抛业务错误；
   ``validate()`` 只产出结构化 ``Issue`` 列表，不改数据。调用方决定多严。
3. **单位是秒**。帧号、微秒都只是派生的表现层，不进 schema —— 帧号在写剪映
   草稿时才由 ``fps`` 换算，避免同一份数据两套时间基准互相漂移。

字段名与中文影视工业习惯对齐（``src_start`` 是素材内入点，``tl_start`` 是
时间线位置），这样从分镜脚本翻译过来不用二次翻译。
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "Canvas",
    "VideoSegment",
    "TextSegment",
    "VoSegment",
    "AudioSegment",
    "ImageOverlay",
    "Act",
    "TextStyle",
    "Shotlist",
    "Issue",
    "load_shotlist",
    "load_shotlist_str",
    "validate",
    "SCHEMA_VERSION",
]

#: 时间线连续性容差（秒）。手写分镜表与按帧网格算出的秒数都带四舍五入尾巴，
#: 1e-6 的容差等于没有容差——1.867 + 1.633 会被判成空档。
_CHAIN_EPS = 1e-3

SCHEMA_VERSION = "1.0"

# 关键词分隔符：半角与全角都认。中文输入法打出来的是全角「｜」，
# 只认半角就等于让一半人在成片里看到一根竖线。
KEYWORD_SEPARATORS = "|｜"

# 校验等级：error 表示后端一定会产出坏结果，warn 表示可疑但可渲染。
ERROR = "error"
WARN = "warn"

# 图片后缀：放进 video_segments 时必须是静帧（still=True），否则后端按视频读，
# 只解出 1 帧——成片里一闪而过，几乎没人能一眼看出是哪里错了。
IMAGE_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif",
)

# 音频类型。只认这三种：拼错的 kind（"musci"）以前会被当成「非 music」，
# 于是既不循环也不进 ducking，用户听不出哪里不对，只知道「配乐好像怪怪的」。
AUDIO_KINDS = ("music", "sfx", "vo")


def split_keywords(text: str) -> Tuple[str, List[str]]:
    """按分隔符把文案切成「常规段 + 关键词段列表」。

    返回 ``(第一段, [关键词段...])``：``"a|b"`` → ``("a", ["b"])``，
    ``"a|b|c"`` → ``("a", ["b"])``（第三段是常规色，只影响渲染，见 ``text.py``）。
    没有分隔符时返回 ``(原文, [])``。
    """
    parts: List[str] = []
    cur: List[str] = []
    for ch in text or "":
        if ch in KEYWORD_SEPARATORS:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts[0], parts[1::2]


# --------------------------------------------------------------------------- #
# 基础构件
# --------------------------------------------------------------------------- #
@dataclass
class Canvas:
    """画布尺寸。竖屏 1080x1920 是短剧/带货的默认值。"""

    width: int = 1080
    height: int = 1920
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Any) -> "Canvas":
        if not isinstance(raw, dict):
            return cls()
        known = {"width", "height"}
        return cls(
            width=_as_int(raw.get("width"), 1080),
            height=_as_int(raw.get("height"), 1920),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"width": self.width, "height": self.height}
        d.update(self.extra)
        return d

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0


@dataclass
class Act:
    """幕。用于旁白分段和节奏统计，不参与渲染计算。"""

    key: str = ""
    name: str = ""
    start: float = 0.0
    dur: float = 0.0
    vo: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Act":
        known = {"key", "name", "start", "dur", "vo"}
        return cls(
            key=str(raw.get("key", "")),
            name=str(raw.get("name", "")),
            start=_as_float(raw.get("start"), 0.0),
            dur=_as_float(raw.get("dur"), 0.0),
            vo=str(raw.get("vo", "")),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"key": self.key, "name": self.name, "start": self.start,
             "dur": self.dur, "vo": self.vo}
        d.update(self.extra)
        return d


@dataclass
class VideoSegment:
    """一个镜头。素材内的入点/出点 + 时间线上的落点。"""

    file: str = ""
    src_start: float = 0.0
    src_dur: float = 0.0
    tl_start: Optional[float] = None
    speed: float = 1.0
    act: str = ""
    shot: Optional[int] = None
    desc: str = ""
    # 构图/运镜提示，ffmpeg 后端会真的用上，NLE 后端只用来生成备注
    zoom: str = "none"          # none | in | out
    zoom_amount: float = 0.05
    cx: float = 0.5             # 裁切中心（0=左, 1=右）
    # 静帧：file 是一张图片而不是视频。剪映的图文草稿、短剧里的回忆定格都用它。
    # 静帧没有入点概念（src_start 必须是 0），时长由 src_dur 决定。
    still: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "VideoSegment":
        known = {"file", "src", "src_start", "src_dur", "tl_start", "speed", "act",
                 "shot", "desc", "zoom", "zoom_amount", "cx", "tl_dur", "still"}
        # 兼容两种写法：{file: ...} 与 {src: ...}
        f = raw.get("file", raw.get("src", ""))
        seg = cls(
            file=str(f or ""),
            src_start=_as_float(raw.get("src_start", raw.get("in")), 0.0),
            src_dur=_as_float(raw.get("src_dur"), 0.0),
            tl_start=_as_opt_float(raw.get("tl_start")),
            speed=_as_float(raw.get("speed"), 1.0),
            act=str(raw.get("act", "")),
            shot=_as_opt_int(raw.get("shot")),
            desc=str(raw.get("desc", "")),
            zoom=str(raw.get("zoom", "none") or "none"),
            zoom_amount=_as_float(raw.get("zoom_amount"), 0.05),
            cx=_as_float(raw.get("cx"), 0.5),
            still=bool(raw.get("still", False)),
            extra={k: v for k, v in raw.items() if k not in known},
        )
        # 只给了 src_dur 与 src_start/out 之一时补齐
        if seg.src_dur <= 0:
            out = raw.get("src_end", raw.get("out"))
            if out is not None:
                seg.src_dur = max(0.0, _as_float(out, 0.0) - seg.src_start)
        return seg

    @property
    def tl_dur(self) -> float:
        """时间线上占据的时长（变速后）。"""
        sp = self.speed if self.speed and self.speed > 0 else 1.0
        return self.src_dur / sp

    @property
    def src_end(self) -> float:
        return self.src_start + self.src_dur

    def to_dict(self) -> Dict[str, Any]:
        d = {"file": self.file, "src_start": self.src_start, "src_dur": self.src_dur,
             "tl_start": self.tl_start, "speed": self.speed, "act": self.act,
             "shot": self.shot, "desc": self.desc, "zoom": self.zoom,
             "zoom_amount": self.zoom_amount, "cx": self.cx}
        # 只在是静帧时才写 "still": 普通分镜表不该多出一个恒为 false 的字段。
        if self.still:
            d["still"] = True
        d.update(self.extra)
        return d


@dataclass
class TextSegment:
    """字幕 / 花字 / 标题。关键词用分隔符括起来，渲染成高亮色。

    分隔符同时接受半角 ``|`` 和全角 ``｜``——中文输入法打出来的是后者，
    只认一个就等于让一半人在屏幕上看到一根竖线。规则是**交替**的：
    分隔符之外是常规色，第一对分隔符之间是高亮色，第二对之间又回到常规色……
    ``"自动裁剪｜变速｜补增益"`` → 常规「自动裁剪」+ 高亮「变速」+ 常规「补增益」。
    """

    text: str = ""
    tl_start: Optional[float] = None
    tl_dur: float = 0.0
    style: str = "caption"
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TextSegment":
        known = {"text", "tl_start", "tl_dur", "style"}
        return cls(
            text=str(raw.get("text", "")),
            tl_start=_as_opt_float(raw.get("tl_start")),
            tl_dur=_as_float(raw.get("tl_dur"), 0.0),
            style=str(raw.get("style", "caption") or "caption"),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"text": self.text, "tl_start": self.tl_start,
             "tl_dur": self.tl_dur, "style": self.style}
        d.update(self.extra)
        return d

    @property
    def head(self) -> str:
        """第一个分隔符前面（常规色）的部分。"""
        return split_keywords(self.text)[0]

    @property
    def keyword(self) -> str:
        """第一对分隔符之间（关键词色）的部分，没有则为空。"""
        segments = split_keywords(self.text)[1]
        return segments[0] if segments else ""


@dataclass
class VoSegment:
    """旁白。剪映里靠「文本朗读」出配音，所以这层文字必须不可见。"""

    text: str = ""
    tl_start: Optional[float] = None
    tl_dur: float = 0.0
    act: str = ""
    style: str = "vo_hidden"
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "VoSegment":
        known = {"text", "tl_start", "tl_dur", "act", "style"}
        return cls(
            text=str(raw.get("text", "")),
            tl_start=_as_opt_float(raw.get("tl_start")),
            tl_dur=_as_float(raw.get("tl_dur"), 0.0),
            act=str(raw.get("act", "")),
            style=str(raw.get("style", "vo_hidden") or "vo_hidden"),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"text": self.text, "tl_start": self.tl_start, "tl_dur": self.tl_dur,
             "act": self.act, "style": self.style}
        d.update(self.extra)
        return d


@dataclass
class AudioSegment:
    """配乐 / 音效 / 现成配音轨。"""

    file: str = ""
    tl_start: float = 0.0
    tl_dur: Optional[float] = None
    src_start: float = 0.0
    gain_db: float = 0.0
    kind: str = "music"         # music | sfx | vo
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AudioSegment":
        known = {"file", "tl_start", "tl_dur", "src_start", "gain_db", "kind"}
        return cls(
            file=str(raw.get("file", "")),
            tl_start=_as_float(raw.get("tl_start"), 0.0),
            tl_dur=_as_opt_float(raw.get("tl_dur")),
            src_start=_as_float(raw.get("src_start"), 0.0),
            gain_db=_as_float(raw.get("gain_db"), 0.0),
            kind=str(raw.get("kind", "music") or "music").strip().lower(),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"file": self.file, "tl_start": self.tl_start, "tl_dur": self.tl_dur,
             "src_start": self.src_start, "gain_db": self.gain_db, "kind": self.kind}
        d.update(self.extra)
        return d


@dataclass
class ImageOverlay:
    """透明 PNG 叠加层：边框、装饰、贴纸、水印。"""

    file: str = ""
    tl_start: float = 0.0
    tl_dur: Optional[float] = None
    fade: float = 0.18
    fade_out: bool = False
    slide_px: float = 0.0
    slide_dur: float = 0.24
    float_amp: float = 0.0
    float_period: float = 4.0
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ImageOverlay":
        known = {"file", "tl_start", "tl_dur", "fade", "fade_out", "slide_px",
                 "slide_dur", "float_amp", "float_period"}
        return cls(
            file=str(raw.get("file", "")),
            tl_start=_as_float(raw.get("tl_start"), 0.0),
            tl_dur=_as_opt_float(raw.get("tl_dur")),
            fade=_as_float(raw.get("fade"), 0.18),
            fade_out=bool(raw.get("fade_out", False)),
            slide_px=_as_float(raw.get("slide_px"), 0.0),
            slide_dur=_as_float(raw.get("slide_dur"), 0.24),
            float_amp=_as_float(raw.get("float_amp"), 0.0),
            float_period=_as_float(raw.get("float_period"), 4.0),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"file": self.file, "tl_start": self.tl_start, "tl_dur": self.tl_dur,
             "fade": self.fade, "fade_out": self.fade_out, "slide_px": self.slide_px,
             "slide_dur": self.slide_dur, "float_amp": self.float_amp,
             "float_period": self.float_period}
        d.update(self.extra)
        return d


@dataclass
class TextStyle:
    """一种文字外观。像素值以 shotlist 的 canvas 为基准，后端自己换算。"""

    role: str = ""
    font_height_px: float = 100.0
    color: str = "#FFFFFF"
    keyword_color: str = "#FFD54A"
    stroke_color: str = "#000000"
    stroke_width_px: float = 6.0
    align: str = "center"
    bottom_margin_px: Optional[float] = None
    center_ratio_y: Optional[float] = None
    max_chars_per_line: int = 0
    rotation_deg: float = 0.0
    invisible: bool = False
    anim: str = "none"
    font: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TextStyle":
        known = {"role", "font_height_px", "color", "keyword_color", "stroke_color",
                 "stroke_width_px", "align", "bottom_margin_px", "center_ratio_y",
                 "max_chars_per_line", "rotation_deg", "invisible", "anim", "font",
                 "note"}
        return cls(
            role=str(raw.get("role", "")),
            font_height_px=_as_float(raw.get("font_height_px"), 100.0),
            color=str(raw.get("color", "#FFFFFF")),
            keyword_color=str(raw.get("keyword_color", "#FFD54A")),
            stroke_color=str(raw.get("stroke_color", "#000000")),
            stroke_width_px=_as_float(raw.get("stroke_width_px"), 6.0),
            align=str(raw.get("align", "center")),
            bottom_margin_px=_as_opt_float(raw.get("bottom_margin_px")),
            center_ratio_y=_as_opt_float(raw.get("center_ratio_y")),
            max_chars_per_line=_as_int(raw.get("max_chars_per_line"), 0),
            rotation_deg=_as_float(raw.get("rotation_deg"), 0.0),
            invisible=bool(raw.get("invisible", False)),
            anim=str(raw.get("anim", "none") or "none"),
            font=str(raw.get("font", "")),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {"role": self.role, "font_height_px": self.font_height_px,
             "color": self.color, "keyword_color": self.keyword_color,
             "stroke_color": self.stroke_color, "stroke_width_px": self.stroke_width_px,
             "align": self.align, "bottom_margin_px": self.bottom_margin_px,
             "center_ratio_y": self.center_ratio_y,
             "max_chars_per_line": self.max_chars_per_line,
             "rotation_deg": self.rotation_deg, "invisible": self.invisible,
             "anim": self.anim, "font": self.font}
        d.update(self.extra)
        return d


# --------------------------------------------------------------------------- #
# 顶层对象
# --------------------------------------------------------------------------- #
@dataclass
class Shotlist:
    name: str = "untitled"
    material_dir: str = ""
    asset_dir: str = ""
    canvas: Canvas = field(default_factory=Canvas)
    fps: float = 30.0
    total_duration: Optional[float] = None
    acts: List[Act] = field(default_factory=list)
    video_segments: List[VideoSegment] = field(default_factory=list)
    text_segments: List[TextSegment] = field(default_factory=list)
    vo_segments: List[VoSegment] = field(default_factory=list)
    audio_segments: List[AudioSegment] = field(default_factory=list)
    image_overlays: List[ImageOverlay] = field(default_factory=list)
    styles: Dict[str, TextStyle] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION
    extra: Dict[str, Any] = field(default_factory=dict)
    # 分镜表文件所在目录。**不写进 to_dict()**：它只是让「相对路径」有意义，
    # 写出去会把绝对路径泄漏进可提交的文件里。手搓 Shotlist() 时为空 =
    # 相对 cwd 解析（旧行为）。
    base_dir: str = ""

    # -- 解析 ------------------------------------------------------------- #
    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Shotlist":
        known = {"name", "material_dir", "asset_dir", "canvas", "fps",
                 "total_duration", "acts", "video_segments", "text_segments",
                 "vo_segments", "audio_segments", "image_overlays", "styles",
                 "schema_version"}
        styles_raw = raw.get("styles") or {}
        return cls(
            name=str(raw.get("name", "untitled")),
            material_dir=str(raw.get("material_dir", "") or ""),
            asset_dir=str(raw.get("asset_dir", "") or ""),
            canvas=Canvas.from_dict(raw.get("canvas")),
            fps=_as_float(raw.get("fps"), 30.0),
            total_duration=_as_opt_float(raw.get("total_duration")),
            acts=[Act.from_dict(x) for x in (raw.get("acts") or []) if isinstance(x, dict)],
            video_segments=[VideoSegment.from_dict(x) for x in
                            (raw.get("video_segments") or []) if isinstance(x, dict)],
            text_segments=[TextSegment.from_dict(x) for x in
                           (raw.get("text_segments") or []) if isinstance(x, dict)],
            vo_segments=[VoSegment.from_dict(x) for x in
                         (raw.get("vo_segments") or []) if isinstance(x, dict)],
            audio_segments=[AudioSegment.from_dict(x) for x in
                            (raw.get("audio_segments") or []) if isinstance(x, dict)],
            image_overlays=[ImageOverlay.from_dict(x) for x in
                            (raw.get("image_overlays") or []) if isinstance(x, dict)],
            styles={str(k): TextStyle.from_dict(v) for k, v in styles_raw.items()
                    if isinstance(v, dict)},
            schema_version=str(raw.get("schema_version", SCHEMA_VERSION)),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "schema_version": self.schema_version,
            "name": self.name,
            "material_dir": self.material_dir,
            "asset_dir": self.asset_dir,
            "canvas": self.canvas.to_dict(),
            "fps": self.fps,
            "total_duration": self.total_duration,
            "acts": [a.to_dict() for a in self.acts],
            "video_segments": [v.to_dict() for v in self.video_segments],
            "text_segments": [t.to_dict() for t in self.text_segments],
            "vo_segments": [v.to_dict() for v in self.vo_segments],
            "audio_segments": [a.to_dict() for a in self.audio_segments],
            "image_overlays": [i.to_dict() for i in self.image_overlays],
            "styles": {k: v.to_dict() for k, v in self.styles.items()},
        }
        d.update(self.extra)
        return d

    # -- 便捷属性 ---------------------------------------------------------- #
    def video_duration(self) -> float:
        """按时间线顺序累加得到的成片时长。"""
        t = 0.0
        for seg in self.video_segments:
            start = seg.tl_start if seg.tl_start is not None else t
            t = max(t, start + seg.tl_dur)
        return t

    def _resolve(self, directory: str, file: str) -> str:
        """相对路径的解析规则：**先按分镜表所在目录，再按 cwd**。

        为什么是这个顺序：一份分镜表和它的 `materials/` 通常放在一起，
        `examples/demo/shotlist.json` 里写 `"material_dir": "materials"` 就应当
        指向 `examples/demo/materials/`，而不是「你恰好从哪里启动的命令行」。
        找不到时回落到 cwd，兼容老的、按 cwd 写的分镜表。
        """
        if not file:
            return ""
        if os.path.isabs(file):
            return file
        candidates = []
        if self.base_dir:
            candidates.append(os.path.normpath(
                os.path.join(self.base_dir, directory or ".", file)))
        candidates.append(os.path.normpath(os.path.join(directory or ".", file)))
        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate
        return candidates[0]        # 都不存在：给"期望"的路径，报错时更有用

    def resolve_material(self, file: str) -> str:
        """把 ``file`` 解析成路径（相对 ``material_dir``，再相对分镜表目录）。"""
        return self._resolve(self.material_dir, file)

    def resolve_asset(self, file: str) -> str:
        """把素材（PNG 叠加 / 封面）解析成路径（相对 ``asset_dir``）。"""
        return self._resolve(self.asset_dir, file)


@dataclass
class Issue:
    """一条校验结论。``where`` 尽量写成用户可以 grep 的定位串。"""

    level: str
    code: str
    message: str
    where: str = ""

    def __str__(self) -> str:
        loc = f" [{self.where}]" if self.where else ""
        return f"{self.level.upper():5s} {self.code}{loc} {self.message}"

    def to_dict(self) -> Dict[str, Any]:
        return {"level": self.level, "code": self.code,
                "message": self.message, "where": self.where}


def load_shotlist(path: str) -> Shotlist:
    """读取 shotlist JSON。文件不存在 / 非法 JSON 会抛异常，其余问题交给 validate()。

    读取时会记下分镜表自身所在目录（``base_dir``），让表里的相对路径
    （``material_dir: "materials"``）相对**这张表**解析，而不是相对你当时恰好
    站在哪个目录下敲的命令。
    """
    with open(path, "r", encoding="utf-8-sig") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"shotlist must be a JSON object, got {type(raw).__name__}")
    shotlist = Shotlist.from_dict(raw)
    shotlist.base_dir = os.path.dirname(os.path.abspath(path))
    return shotlist


def load_shotlist_str(text: str) -> Shotlist:
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("shotlist must be a JSON object")
    return Shotlist.from_dict(raw)


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
BUILTIN_STYLE_ROLES = ("caption", "title", "huazi", "end", "vo_hidden")
"""内置样式角色。不写进 ``styles`` 也能用——由 :class:`TextStyle` 的默认值兜底。

理由：一张最小的分镜表不该为了出片而把五种样式全抄一遍。这几只是**留白就有
合理默认**的位置，不是自由命名的占位符。写错了名字（``capiton``）仍然报 E031，
所以拼写保护还在。
"""

# 折行估算用的两个常数，必须和 text.py 的排版口径一致：
# ``text._chars_that_fit`` 只用画布宽度的 92%，``text._draw_lines`` 的行距是
# 字高的 1.18 倍。改那边就要改这里，否则体检说「放得下」、渲染却把字切掉。
_TEXT_WIDTH_RATIO = 0.92
_TEXT_LINE_SPACING = 1.18


def _chars_per_line(style: TextStyle, canvas_w: int) -> int:
    """一行大概能放几个字：先看样式上限，再看画布实际宽度，取小的。

    和 :func:`cutwright.text._chars_that_fit` 是同一套算法（那边按像素折行，
    这边只做估算），刻意不 import 它——``schema`` 不该为了校验去拉 Pillow。
    """
    limit = int(style.max_chars_per_line or 0)
    height = float(style.font_height_px or 0.0)
    if height <= 0 or canvas_w <= 0:
        return limit
    by_width = int((canvas_w * _TEXT_WIDTH_RATIO) // height)
    if by_width < 1:
        return 1
    return by_width if limit <= 0 else min(limit, by_width)


def estimate_text_block(text: str, style: TextStyle,
                        canvas: "Canvas") -> tuple[int, float]:
    """估算一段文字折行后的行数与整块高度（像素）。

    不加载字体、不画图：按「每行 N 个字 × 行高」算一个上界。中文等宽，误差
    很小；英文按字宽算是偏保守的（真实会短一些），所以不会漏报。
    """
    body = (text or "").strip()
    if not body or style.invisible:
        return 0, 0.0
    height = float(style.font_height_px or 0.0)
    if height <= 0:
        return 0, 0.0
    per_line = _chars_per_line(style, canvas.width)
    if per_line <= 0:
        return 0, 0.0
    lines = -(-len(body) // per_line)
    line_h = height * _TEXT_LINE_SPACING
    pad = max(0.0, float(style.stroke_width_px or 0.0)) + 4.0
    return lines, lines * line_h + pad * 2


def estimate_text_width(text: str, style: TextStyle, canvas: "Canvas") -> float:
    """估算一段文字折行后整块的宽度（像素），口径同 :func:`estimate_text_block`。

    中文等宽，按「最长一行几个字 × 字高」算；英文会偏保守（真实更窄），
    所以不会漏报。旋转之后这块还会再变大，见 :func:`rotated_extent`。
    """
    body = (text or "").strip()
    if not body or style.invisible:
        return 0.0
    height = float(style.font_height_px or 0.0)
    if height <= 0:
        return 0.0
    per_line = _chars_per_line(style, canvas.width)
    if per_line <= 0:
        return 0.0
    longest = min(len(body), per_line)
    pad = max(0.0, float(style.stroke_width_px or 0.0)) + 4.0
    return longest * height + pad * 2


def rotated_extent(block_w: float, block_h: float,
                   rotation_deg: float) -> Tuple[float, float]:
    """旋转后占的外接矩形。``text._paste_block`` 用的是 ``expand=True``，
    块转过之后确实会变大——45° 时外接框约为原来的 1.41 倍。"""
    angle = math.radians(abs(float(rotation_deg or 0.0)))
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    return (block_w * cos_a + block_h * sin_a,
            block_w * sin_a + block_h * cos_a)


def text_block_overflow(text: str, style: TextStyle,
                        canvas: "Canvas") -> Tuple[int, float, float, float, float, float, float]:
    """一段文字按当前样式贴上去，四边各会被裁掉多少像素。

    返回 ``(行数, 块宽, 块高, 上切, 下切, 左切, 右切)``，全部按**旋转后**的
    外接框算——旋转是 ``expand=True`` 的，不先转再算就会漏掉越界。
    行数为 0 表示这段文字不用检查（空的、不可见的、或字号没给）。
    """
    lines, block_h = estimate_text_block(text, style, canvas)
    if not lines:
        return 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    block_w = estimate_text_width(text, style, canvas)

    # 先按 text._paste_block 的规则定位未旋转的块，再绕块心转到外接框。
    if style.center_ratio_y is not None:
        top = canvas.height * float(style.center_ratio_y) - block_h / 2.0
    elif style.bottom_margin_px is not None:
        top = canvas.height - float(style.bottom_margin_px) - block_h
    else:
        top = (canvas.height - block_h) / 2.0
    align = (style.align or "center").strip().lower()
    if align in ("left", "start"):
        left = 0.0
    elif align in ("right", "end"):
        left = canvas.width - block_w
    else:
        left = (canvas.width - block_w) / 2.0

    center_x = left + block_w / 2.0
    center_y = top + block_h / 2.0
    extent_w, extent_h = rotated_extent(block_w, block_h, style.rotation_deg or 0.0)
    left = center_x - extent_w / 2.0
    top = center_y - extent_h / 2.0

    above = max(0.0, -top)
    below = max(0.0, top + extent_h - canvas.height)
    left_cut = max(0.0, -left)
    right_cut = max(0.0, left + extent_w - canvas.width)
    return lines, extent_w, extent_h, above, below, left_cut, right_cut


def text_vertical_overflow(block_h: float, style: TextStyle,
                           canvas_h: int) -> tuple[float, float]:
    """按 ``text._paste_block`` 的定位规则，算上下各被切掉多少像素。

    只看「块比画布高」是不够的：贴底字幕给了 ``bottom_margin_px`` 时，块本身
    放得下、但整块被顶到画布上方去，切的是字头。返回 ``(上切, 下切)``。
    """
    if block_h <= 0 or canvas_h <= 0:
        return 0.0, 0.0
    if style.center_ratio_y is not None:
        top = canvas_h * float(style.center_ratio_y) - block_h / 2.0
    elif style.bottom_margin_px is not None:
        top = canvas_h - float(style.bottom_margin_px) - block_h
    else:
        top = (canvas_h - block_h) / 2.0
    above = max(0.0, -top)
    below = max(0.0, top + block_h - canvas_h)
    return above, below


def validate(shotlist: Shotlist, check_files: bool = False) -> List[Issue]:
    """对 shotlist 做静态体检，返回问题列表（空列表 = 可以渲染）。

    ``check_files=True`` 时额外检查素材文件是否存在——这一步会碰磁盘，
    批处理很多条 shotlist 时通常关掉。
    """
    out: List[Issue] = []

    def err(code: str, msg: str, where: str = "") -> None:
        out.append(Issue(ERROR, code, msg, where))

    def warn(code: str, msg: str, where: str = "") -> None:
        out.append(Issue(WARN, code, msg, where))

    # --- 画布与帧率 ---
    if shotlist.canvas.width <= 0 or shotlist.canvas.height <= 0:
        err("E001", f"canvas 尺寸非法 {shotlist.canvas.width}x{shotlist.canvas.height}")
    if shotlist.fps <= 0:
        err("E002", f"fps 必须为正数，当前 {shotlist.fps}")

    # --- 视频段 ---
    if not shotlist.video_segments:
        err("E010", "video_segments 为空，没有内容可剪")

    seen_t = 0.0
    for i, seg in enumerate(shotlist.video_segments):
        where = f"video_segments[{i}]"
        if not seg.file:
            err("E011", "缺少 file 字段", where)
        if seg.src_dur <= 0:
            err("E012", f"src_dur 必须为正数，当前 {seg.src_dur}", where)
        if seg.src_start < 0:
            err("E013", f"src_start 不能为负，当前 {seg.src_start}", where)
        if seg.speed <= 0:
            err("E014", f"speed 必须为正数，当前 {seg.speed}", where)
        if seg.zoom not in ("none", "in", "out"):
            warn("W015", f"未知 zoom 值 {seg.zoom!r}，按 none 处理", where)
        suffix = os.path.splitext(seg.file)[1].lower() if seg.file else ""
        if suffix in IMAGE_SUFFIXES and not seg.still:
            err(
                "E061",
                f"这是图片（{suffix}），要当静帧用请写 \"still\": true"
                f"——不然后端按视频读，只出 1 帧（{1.0 / max(shotlist.fps, 1e-6):.3f}s 的一闪）",
                where,
            )
        if seg.still and suffix and suffix not in IMAGE_SUFFIXES:
            warn("W044", f"静帧标记打在 {suffix} 上——会按 -loop 1 把这一帧重复 {seg.src_dur:.2f}s", where)
        if seg.still and seg.src_start > 0:
            warn("W042", f"静帧没有入点，src_start={seg.src_start} 会被忽略", where)
        if seg.still and abs(seg.speed - 1.0) > 1e-6:
            warn("W043", f"静帧不支持变速，speed={seg.speed} 会被当成 1.0", where)
        if not (0.0 <= seg.cx <= 1.0):
            warn("W016", f"cx 应在 0..1，当前 {seg.cx}", where)
        if check_files and seg.file:
            p = shotlist.resolve_material(seg.file)
            if not os.path.exists(p):
                err("E017", f"素材不存在: {p}", where)
        # 时间线连续性：显式给了 tl_start 就必须接得上，没给就自动顺序排
        # 容差 1 ms：手写分镜表与按帧网格算出来的秒数都带四舍五入尾巴，1e-6 等于没有容差，1.867+1.633 都会被判成空档
        if seg.tl_start is not None and seg.tl_start > seen_t + _CHAIN_EPS:
            warn("W018", f"上一镜结束于 {seen_t:.3f}s，本镜从 {seg.tl_start:.3f}s 开始，留了空档", where)
        elif seg.tl_start is not None and seg.tl_start < seen_t - _CHAIN_EPS:
            warn("W019", f"本镜从 {seg.tl_start:.3f}s 开始，与上一镜（结束 {seen_t:.3f}s）重叠", where)
        seen_t = max(seen_t, (seg.tl_start if seg.tl_start is not None else seen_t) + seg.tl_dur)

    # --- 时长一致性 ---
    derived = shotlist.video_duration()
    if shotlist.total_duration is not None and derived > 0:
        drift = abs(shotlist.total_duration - derived)
        if drift > max(0.05, derived * 0.01):
            warn("W020", f"total_duration={shotlist.total_duration:.3f}s 与实际累加 "
                         f"{derived:.3f}s 差 {drift:.3f}s")

    # --- 文字 ---
    for group, items in (("text_segments", shotlist.text_segments),
                         ("vo_segments", shotlist.vo_segments)):
        for i, seg in enumerate(items):
            where = f"{group}[{i}]"
            if not seg.text.strip():
                err("E030", "文字内容为空", where)
            if seg.style not in shotlist.styles and seg.style not in BUILTIN_STYLE_ROLES:
                err("E031", f"引用了未定义的文字样式 {seg.style!r}，"
                            f"已定义: {sorted(shotlist.styles) or '无'}；"
                            f"内置角色: {list(BUILTIN_STYLE_ROLES)}", where)
            if seg.tl_dur <= 0:
                err("E032", f"tl_dur 必须为正数，当前 {seg.tl_dur}", where)
            if seg.tl_start is not None and seg.tl_start < 0:
                err("E033", f"tl_start 不能为负，当前 {seg.tl_start}", where)
            if seg.tl_start is not None and derived > 0 and seg.tl_start >= derived - 1e-6:
                warn("W034", f"起始 {seg.tl_start:.3f}s 已在成片末尾（{derived:.3f}s）之后，永远不会显示", where)

            # 文字放不放得下，是纯算术，不需要先渲一遍。渲染器遇到放不下的块
            # 会直接裁掉越界的边（``text._composite_clipped``），屏幕上看着
            # 像「字被切了」，但日志、体检、退出码全是绿的——所以在这里先算。
            # 注意要按**旋转后**的外接框算：花字斜着放时块会变大，只算正着的
            # 那块就会漏掉左右两侧的切字。
            style = shotlist.styles.get(seg.style) or TextStyle()
            (lines, block_w, block_h,
             above, below, left_cut, right_cut) = text_block_overflow(
                seg.text, style, shotlist.canvas)
            if lines:
                cuts = []
                if above > 1.0:
                    cuts.append(f"上边切掉 {above:.0f}px")
                if below > 1.0:
                    cuts.append(f"下边切掉 {below:.0f}px")
                if left_cut > 1.0:
                    cuts.append(f"左边切掉 {left_cut:.0f}px")
                if right_cut > 1.0:
                    cuts.append(f"右边切掉 {right_cut:.0f}px")
                if cuts:
                    ratio = min(shotlist.canvas.height / block_h,
                                shotlist.canvas.width / block_w)
                    fit_font = max(8, int(float(style.font_height_px) *
                                          min(1.0, ratio) * 0.92))
                    rotation = float(style.rotation_deg or 0.0)
                    rot_note = (f"（旋转 {rotation:g}° 后外接框 "
                                f"{block_w:.0f}×{block_h:.0f}px）"
                                if abs(rotation) > 1e-6 else "")
                    err("E062",
                        f"这段文字折行后约 {lines} 行、{block_w:.0f}×{block_h:.0f}px{rot_note}，"
                        f"按当前的定位会被{'、'.join(cuts)}"
                        f"（画布 {shotlist.canvas.width}×{shotlist.canvas.height}px）。"
                        f"把 font_height_px 调到 {fit_font}px 左右，"
                        f"或者调 bottom_margin_px / center_ratio_y / rotation_deg、"
                        f"设 max_chars_per_line、拆成两条", where)
                elif block_h > shotlist.canvas.height * 0.88:
                    # 只按高度判：横向是折行兜着的——字多了会换行、不会横向溢出。
                    # 横向真的越界只可能来自旋转，那是「已经被切」，归 E062。
                    warn("W050",
                         f"这段文字折行后约 {lines} 行、{block_h:.0f}px 高，"
                         f"占掉画布 {block_h / shotlist.canvas.height * 100:.0f}% 的高度"
                         f"——再多几个字就会被切", where)

    # --- 叠加层 / 音频 ---
    # 这两层都没有"连续性"概念：放哪儿就在哪儿。但「放在片尾之后」等于放了个空气——
    # 成片照样渲完、体检照样过，用户以为加了音乐/贴纸，其实什么都没发生。
    for i, ov in enumerate(shotlist.image_overlays):
        where = f"image_overlays[{i}]"
        if not ov.file:
            err("E040", "缺少 file 字段", where)
        if ov.tl_dur is not None and ov.tl_dur <= 0:
            err("E047", f"tl_dur 必须为正数，当前 {ov.tl_dur}", where)
        if ov.tl_start < 0:
            err("E048", f"tl_start 不能为负，当前 {ov.tl_start}", where)
        if derived > 0 and ov.tl_start >= derived - _CHAIN_EPS:
            warn("W047", f"起点 {ov.tl_start:.3f}s 已在成片末尾（{derived:.3f}s）之后，永远不会出现", where)
        elif derived > 0 and ov.tl_dur is not None and ov.tl_start + ov.tl_dur > derived + 0.01:
            warn("W048", f"到 {ov.tl_start + ov.tl_dur:.3f}s 结束，超出片尾 {derived:.3f}s——会被截断", where)
        if check_files and ov.file:
            p = shotlist.resolve_asset(ov.file)
            if not os.path.exists(p):
                err("E041", f"叠加素材不存在: {p}", where)
    for i, au in enumerate(shotlist.audio_segments):
        where = f"audio_segments[{i}]"
        if not au.file:
            err("E050", "缺少 file 字段", where)
        if au.tl_dur is not None and au.tl_dur <= 0:
            err("E052", f"tl_dur 必须为正数，当前 {au.tl_dur}", where)
        if au.tl_start < 0:
            err("E053", f"tl_start 不能为负，当前 {au.tl_start}", where)
        if au.kind not in AUDIO_KINDS:
            warn("W051", f"未知音频类型 {au.kind!r}——只认 {'/'.join(AUDIO_KINDS)}；"
                         "它会按旁白处理（不循环、不被环境声压下去）", where)
        if derived > 0 and au.tl_start >= derived - _CHAIN_EPS:
            warn("W045", f"起点 {au.tl_start:.3f}s 已在成片末尾（{derived:.3f}s）之后，永远不会响", where)
        elif derived > 0 and au.tl_dur is not None and au.tl_start + au.tl_dur > derived + 0.01:
            warn("W046", f"到 {au.tl_start + au.tl_dur:.3f}s 结束，超出片尾 {derived:.3f}s——会被截断", where)
        if check_files and au.file:
            p = shotlist.resolve_asset(au.file)
            if not os.path.exists(p):
                err("E051", f"音频不存在: {p}", where)

    # --- 样式本身 ---
    for name, st in shotlist.styles.items():
        if st.font_height_px <= 0:
            err("E060", f"字体高度必须为正数，当前 {st.font_height_px}", f"styles.{name}")

    return out


def has_errors(issues: Iterable[Issue]) -> bool:
    return any(i.level == ERROR for i in issues)


# --------------------------------------------------------------------------- #
# 宽松的类型转换：分镜表是手写的，一个字符 "0.5" 不应该炸掉整条流水线
# --------------------------------------------------------------------------- #
def _as_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_opt_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_opt_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
