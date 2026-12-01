"""读剪映草稿：草稿目录 → :class:`~cutwright.schema.Shotlist`。

写草稿（``draft.py``）之后再补读，是为了让流程闭环：别人用剪映手剪的一段，
也能拿回来变成数据、重新排一遍、或者换个后端出片。

三件必须处理的事实：

1. **11.x 的 ``draft_content.json`` 是 base64 密文**，需要本机 ``videoeditor.dll``
   才能解。没装剪映/装的是自检不通过的版本时，只能读明文草稿并给出原因。
2. **素材路径是绝对路径**，剪映写在 ``materials.videos[i].path``。换了机器这些
   路径就是错的，所以读出来要能告诉调用方「哪些素材已经不在了」，而不是悄悄
   生成一份到处是 E017 的分镜表。
3. **剪映的微秒**：``source_timerange`` / ``target_timerange`` 都是
   ``{start, duration}``，单位微秒。分镜表用秒，这里统一除法一次。

读不出来的东西不编造：字幕样式、转场、关键帧、特效都不还原，只在 ``warnings``
里说清楚丢了什么——猜错的样式比没有样式更糟。
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ... import planner
from ...schema import (AudioSegment, Canvas, ImageOverlay, Shotlist, TextSegment,
                       TextStyle, VideoSegment)
from . import crypto as jycrypto

__all__ = ["DraftError", "DraftRead", "read_draft", "read_content"]

# 剪映草稿里可能的正文字段名（不同小版本不一样，按优先级试）。
CONTENT_FILES: Tuple[str, ...] = ("draft_content.json", "draft_info.json")
# 11.6 起草稿可以有多条时间线，正文各在 Timelines/<uuid>/ 下；
# timeline_layout.json 记着哪条是当前打开的、以及它们的名字。
TIMELINE_SUBDIR = "Timelines"
TIMELINE_LAYOUT = "timeline_layout.json"
MICROS = 1_000_000.0
# 朗读/字幕生成的音频存在草稿目录里，草稿用这种前缀表示「相对草稿目录」。
_PLACEHOLDER = re.compile(r"^##_draftpath_placeholder_[^#]*##[\\/]?")


class DraftError(ValueError):
    """草稿目录不是一份能读的剪映草稿。"""


@dataclass
class DraftRead:
    """一份草稿读出来的东西，还没决定要变成什么。"""

    name: str
    path: str
    canvas: Canvas
    fps: float
    videos: List[Dict[str, Any]] = field(default_factory=list)
    texts: List[Dict[str, Any]] = field(default_factory=list)
    audios: List[Dict[str, Any]] = field(default_factory=list)
    # 副视频轨上的图片段：分镜表里正好有个 image_overlays 装得下，别当成「画中画」丢掉。
    overlays: List[Dict[str, Any]] = field(default_factory=list)
    encrypted: bool = False
    warnings: List[str] = field(default_factory=list)
    # 读的是哪条时间线：根级那份记「根级」，多时间线时记它的名字（时间线 2 之类）。
    timeline: str = ""
    # 「读得懂但不还原」的东西各有多少：转场 / 特效 / 关键帧 …
    # 只说「不还原」用户不知道损失多大，给出数字才知道要不要回剪映看一眼。
    lost: Dict[str, int] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        end = 0.0
        for item in self.videos + self.texts + self.audios + self.overlays:
            end = max(end, item["tl_start"] + item["tl_dur"])
        return round(end, 3)

    def summary(self) -> str:
        return ("%s：%d 镜 / %d 条字幕 / %d 条音频 / %s / %.2fs%s"
                % (self.name, len(self.videos), len(self.texts), len(self.audios),
                   "%dx%d" % (self.canvas.width, self.canvas.height),
                   self.duration, "（加密草稿）" if self.encrypted else ""))

    def missing_files(self) -> List[str]:
        """素材还在不在。换了机器之后这份清单通常不是空的。"""
        return [item["file"] for item in self.videos + self.audios + self.overlays
                if not os.path.exists(item["file"])]

    def to_shotlist(self, *, name: Optional[str] = None) -> Shotlist:
        """变成分镜表。颜色/位置/描边按草稿还原，字号用画布默认。"""
        videos = [VideoSegment(file=item["file"], src_start=item["src_start"],
                               src_dur=item["src_dur"], tl_start=item["tl_start"],
                               speed=item["speed"], act=item.get("act", ""),
                               shot=index + 1, desc=item.get("desc", ""),
                               still=bool(item.get("still", False)))
                  for index, item in enumerate(self.videos)]
        canvas = Canvas(self.canvas.width, self.canvas.height)
        styles, texts = _build_texts(self.texts, canvas)
        audios = [AudioSegment(file=item["file"], tl_start=item["tl_start"],
                               tl_dur=item["tl_dur"], src_start=item["src_start"],
                               kind=item.get("kind", "music"))
                  for item in self.audios]
        overlays = [ImageOverlay(file=item["file"], tl_start=item["tl_start"],
                                 tl_dur=item["tl_dur"])
                    for item in self.overlays]
        shotlist = Shotlist(name=name or self.name, material_dir="",
                            asset_dir="", canvas=canvas,
                            fps=self.fps, video_segments=videos,
                            text_segments=texts, audio_segments=audios,
                            image_overlays=overlays,
                            styles=styles, base_dir=self.path)
        return shotlist


# --------------------------------------------------------------------------- #
# 读
# --------------------------------------------------------------------------- #
def _content_in(directory: str) -> str:
    """这个目录里有没有草稿正文；有就返回路径，没有返回空串。"""
    for candidate in CONTENT_FILES:
        full = os.path.join(directory, candidate)
        if os.path.exists(full):
            return full
    return ""


def _timeline_layout(draft_dir: str) -> Tuple[str, Dict[str, str]]:
    """读 ``timeline_layout.json``：返回 (当前时间线 uuid, {uuid: 名字})。

    剪映有时把名字写成 ``时间线 1`` 这种，也有写成 ``TimeLine1`` 的；
    读不出来就退回空表，不影响主流程。
    """
    path = os.path.join(draft_dir, TIMELINE_LAYOUT)
    if not os.path.exists(path):
        return "", {}
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            layout = json.load(handle)
    except (OSError, ValueError):
        return "", {}
    if not isinstance(layout, dict):
        return "", {}
    active = str(layout.get("activeTimeline") or "")
    names: Dict[str, str] = {}
    for dock in layout.get("dockItems") or []:
        if not isinstance(dock, dict):
            continue
        ids = dock.get("timelineIds") or []
        labels = dock.get("timelineNames") or []
        for index, uid in enumerate(ids):
            if not isinstance(uid, str):
                continue
            label = labels[index] if index < len(labels) else ""
            names[uid] = str(label or "")
    return active, names


def _timelines(draft_dir: str) -> List[Tuple[str, str, str]]:
    """列出草稿里的时间线：``[(uuid, 名字, 正文路径)]``。

    只在 ``Timelines/<uuid>/`` 里找到正文才算一条——空目录是剪映留下的壳。
    """
    root = os.path.join(draft_dir, TIMELINE_SUBDIR)
    if not os.path.isdir(root):
        return []
    active, names = _timeline_layout(draft_dir)
    found: List[Tuple[str, str, str]] = []
    for entry in sorted(os.listdir(root)):
        content = _content_in(os.path.join(root, entry))
        if not content:
            continue
        label = names.get(entry, "")
        if not label:
            label = "时间线 %d" % (len(found) + 1)
        if entry == active:
            label += "（当前）"
        found.append((entry, label, content))
    return found


def _pick_timeline(entries: List[Tuple[str, str, str]],
                   wanted: str) -> Tuple[str, str]:
    """按 uuid / uuid 前缀 / 名字 / 序号挑一条时间线；返回 ``(正文路径, 名字)``。"""
    key = wanted.strip()
    lowered = key.lower()
    for uid, label, content in entries:
        if uid == key or uid.lower().startswith(lowered):
            return content, label
    for uid, label, content in entries:
        if label == key or label.replace("（当前）", "") == key:
            return content, label
    if key.isdigit():
        index = int(key) - 1
        if 0 <= index < len(entries):
            return entries[index][2], entries[index][1]
    options = "、".join("%s=%s" % (label, uid[:8]) for uid, label, _ in entries)
    raise DraftError("这份草稿里没有叫 %r 的时间线%s——可选：%s"
                     % (wanted, "" if entries else "（它只有一条根级正文）", options))


def _resolve_content(draft_dir: str,
                     timeline: Optional[str] = None) -> Tuple[str, str, List[str]]:
    """算出该读哪份正文：返回 ``(正文路径, 读的是哪条, 警告)``。"""
    warnings: List[str] = []
    entries = _timelines(draft_dir)
    if timeline:
        content, label = _pick_timeline(entries, timeline)
        return content, label, warnings

    root_content = _content_in(draft_dir)

    if root_content:
        if len(entries) > 1:
            names = "、".join(label for _uid, label, _path in entries)
            warnings.append(
                "草稿里有 %d 条时间线（%s）。读的是根级那份（= 剪映上次保存的那条）；"
                "要读别的：加 --timeline <名字或序号>，可用 --timeline %s"
                % (len(entries), names, entries[0][0][:8]))
        return root_content, "根级", warnings

    if not entries:
        searched = "、".join(CONTENT_FILES)
        raise DraftError(
            "这个目录里没找到 %s（根级和 %s/<uuid>/ 下都没有），不像剪映草稿：%s"
            % (searched, TIMELINE_SUBDIR, draft_dir))
    if len(entries) == 1:
        uid, label, content = entries[0]
        warnings.append("正文只在 %s/%s/ 下，没有根级那份——按这唯一的一条读。"
                        % (TIMELINE_SUBDIR, uid[:8]))
        return content, label, warnings

    active, _names = _timeline_layout(draft_dir)
    for uid, label, content in entries:
        if uid == active:
            warnings.append(
                "草稿里有 %d 条时间线，没有根级正文；按 timeline_layout.json 的 "
                "activeTimeline 读了 %s。要读别的：--timeline <名字或序号>"
                % (len(entries), label))
            return content, label, warnings
    options = "、".join("%s=%s" % (label, uid[:8]) for uid, label, _ in entries)
    raise DraftError(
        "草稿里有 %d 条时间线，没有根级正文，也没有标明当前是哪条。"
        "用 --timeline 指定一条：%s" % (len(entries), options))


def read_draft(draft_dir: str, *, crypto: Any = None,
               allow_encrypted: bool = True,
               timeline: Optional[str] = None) -> DraftRead:
    """读一个草稿目录。``crypto`` 传 False 表示「只读明文，别加载 dll」。

    ``timeline`` 用于多时间线草稿：可以给 uuid、uuid 前缀、名字或序号（从 1 起）。
    """
    path = os.path.abspath(draft_dir)
    if not os.path.isdir(path):
        raise DraftError("不是目录：%s" % path)

    content_path, timeline_label, warnings = _resolve_content(path, timeline)

    data = _read_bytes(content_path)
    # 先看形状再下结论：以 `{` 开头的就是明文（哪怕它写坏了），
    # 否则会把「少了一个括号」误报成「解不开密文」，让人去查 dll。
    encrypted = not _looks_like_json(data) and not jycrypto.is_plain_json(data)
    if encrypted:
        if crypto is False or not allow_encrypted:
            raise DraftError(
                "草稿是加密的（%s），但这次明确不要加载 videoeditor.dll。\n"
                "剪映草稿加密的说明见 skills/cutwright/references/backends.md"
                % os.path.basename(content_path))
        try:
            data = _decrypt(data, crypto)
        except Exception as error:  # noqa: BLE001 - 错误原因要原样交给用户
            raise DraftError(
                "解不开草稿（%s）。\n"
                "先用 `cutwright doctor` 看剪映的加密 dll 是否可用：%s"
                % (os.path.basename(content_path), error)) from error

    try:
        content = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DraftError("草稿内容不是合法 JSON：%s" % error) from error
    if not isinstance(content, dict):
        raise DraftError("草稿内容顶层不是对象，读不懂")

    draft = read_content(content, path=path)
    draft.encrypted = encrypted
    draft.timeline = timeline_label
    draft.warnings[0:0] = warnings
    if encrypted and jycrypto.probe_note():
        draft.warnings.append(jycrypto.probe_note())
    return draft


def read_content(content: Dict[str, Any], *, path: str = "") -> DraftRead:
    """从已经解开的 ``draft_content`` dict 读。测试与二次解析都走这里。"""
    tracks = content.get("tracks")
    if not isinstance(tracks, list):
        raise DraftError("草稿里没有 tracks 数组，读不懂")

    materials = content.get("materials") or {}
    videos_by_id = _by_id(materials.get("videos"))
    audios_by_id = _by_id(materials.get("audios"))
    texts_by_id = _by_id(materials.get("texts"))
    roots = {"videos": videos_by_id, "audios": audios_by_id, "texts": texts_by_id}

    canvas_raw = content.get("canvas_config") or {}
    canvas = Canvas(width=int(canvas_raw.get("width") or 1080),
                    height=int(canvas_raw.get("height") or 1920))
    fps = _read_fps(content)

    draft = DraftRead(name=os.path.basename(path.rstrip("\\/")) or "draft",
                      path=path, canvas=canvas, fps=fps)

    main_track = _main_video_track(tracks)
    image_count = 0
    pip_count = 0
    for track in tracks:
        if not isinstance(track, dict):
            continue
        kind = track.get("type")
        for segment in track.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            material = _lookup(segment, roots)
            if (kind == "video" and material is not None
                    and not _is_main_track(track, main_track)):
                # 副视频轨：分镜表一条主轨表达不了「同时出现的两个画面」，
                # 但图片段装得进 image_overlays ——我们自己的叠加层就是这么写的，
                # 不认它等于自己的产物自己读不回来。
                item = _video_item(segment, material)
                if item.get("photo"):
                    draft.overlays.append({
                        "file": item["file"],
                        "tl_start": item["tl_start"],
                        "tl_dur": item["tl_dur"],
                    })
                else:
                    pip_count += 1
                continue
            if kind == "video" and material is not None:
                item = _video_item(segment, material)
                if item.get("photo"):
                    # 图片段是静帧，不是「没有画面」：保留下来，重建时按 still 处理，
                    # 否则图文草稿读回来会凭空少掉几秒。
                    image_count += 1
                    item["still"] = True
                    item["src_start"] = 0.0
                    item["speed"] = 1.0
                draft.videos.append(item)
            elif kind == "text" and material is not None:
                draft.texts.append(_text_item(segment, material))
            elif kind == "audio" and material is not None:
                draft.audios.append(_audio_item(segment, material))

    for group in (draft.videos, draft.texts, draft.audios, draft.overlays):
        for item in group:
            if item.get("file"):
                item["file"] = _resolve_media(item["file"], path)

    draft.videos.sort(key=lambda item: (item["tl_start"], item["file"]))
    draft.texts.sort(key=lambda item: item["tl_start"])
    draft.audios.sort(key=lambda item: item["tl_start"])
    draft.overlays.sort(key=lambda item: item["tl_start"])

    if draft.overlays:
        draft.warnings.append("草稿里有 %d 个图片叠加层（副视频轨），已读成 image_overlays"
                              "——重建时按静态图片铺在同样的时间段" % len(draft.overlays))
    if pip_count:
        draft.warnings.append("草稿里有 %d 段画中画/副视频轨（视频素材），分镜表只表达主视频轨"
                              "——这些画面不会读回来（要保留就导出成片再剪）" % pip_count)
        draft.lost["画中画段"] = pip_count
    if image_count:
        draft.warnings.append("草稿里有 %d 张图片/照片段，已按静帧（still）读进来"
                              "——重建时会铺成同样时长的画面" % image_count)
    missing_ids = sorted(_dangling_ids(tracks, roots))
    if missing_ids:
        draft.warnings.append("有 %d 个片段引用了 materials 里不存在的素材（id: %s）"
                              % (len(missing_ids), ", ".join(missing_ids[:4])))
    if not draft.videos:
        draft.warnings.append("这份草稿没有视频段——分镜表会是空的")
    lost = _lost_features(content, tracks, materials)
    # 画中画段是在读视频轨时数出来的，别被这里的重算覆盖掉。
    if draft.lost.get("画中画段"):
        lost["画中画段"] = draft.lost["画中画段"]
    draft.lost = lost
    # 「画中画段」是整段没读进来，跟「读进来了但不还原」不是一回事，
    # 它自己那条警告已经说清楚了，这里不再重复。
    detail = "、".join("%s %d 个" % (name, count)
                      for name, count in draft.lost.items()
                      if name != "画中画段")
    if detail:
        draft.warnings.append(
            "这些读进来了但不还原：%s——重建后一律变成硬切/静态。" % detail)
    else:
        draft.warnings.append("这份草稿没有转场、特效或关键帧，读回来就是纯排布。")
    draft.warnings.append("字幕只看颜色/描边/位置/关键词，字号与描边粗细用画布默认"
                          "——剪映的 font_size 没有公开单位，换算成 px 只能靠试，"
                          "猜错比不猜更糟。")
    if draft.texts:
        draft.warnings.append("旁白/画外音在草稿里也是文字轨，和字幕分不开——读回来一律"
                              "按字幕处理，重建前自己确认哪些不该出字。")
    return draft


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #
def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _looks_like_json(data: bytes) -> bool:
    """明文草稿以 ``{`` 开头（可能带 UTF-8 BOM）。密文是 base64，不会这样。"""
    head = data[:8].lstrip(b"\xef\xbb\xbf").lstrip()
    return head.startswith(b"{")


def _decrypt(data: bytes, crypto: Any) -> bytes:
    """按 ``crypto`` 的形态选调用方式：None 走全局，对象走它自己。"""
    if crypto is None:
        return jycrypto.decrypt_bytes(data)
    if hasattr(crypto, "decrypt_bytes"):
        return crypto.decrypt_bytes(data)
    if hasattr(crypto, "decrypt"):
        return crypto.decrypt(data)
    raise DraftError("传进来的 crypto 对象既没有 decrypt_bytes 也没有 decrypt")


def _by_id(items: Any) -> Dict[str, Dict[str, Any]]:
    table: Dict[str, Dict[str, Any]] = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("id"):
            table[str(item["id"])] = item
    return table


def _lookup(segment: Dict[str, Any],
            roots: Dict[str, Dict[str, Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """剪映的引用有两种写法：``material_id`` 与 ``extra_material_refs``。

    字幕的样式常常只在 ``extra_material_refs`` 里（``texts`` 那份是文案本体）。
    这里先按 ``material_id`` 找，找不到再顺着 ``extra_material_refs`` 一个个试。
    """
    mid = segment.get("material_id")
    if mid:
        for table in roots.values():
            if str(mid) in table:
                return table[str(mid)]
    for ref in segment.get("extra_material_refs") or []:
        for table in roots.values():
            if str(ref) in table:
                return table[str(ref)]
    return None


def _dangling_ids(tracks: Sequence[Dict[str, Any]],
                  roots: Dict[str, Dict[str, Dict[str, Any]]]) -> List[str]:
    known = set()
    for table in roots.values():
        known.update(table.keys())
    out: List[str] = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        for segment in track.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            mid = segment.get("material_id")
            if mid and str(mid) not in known:
                out.append(str(mid))
    return out


def _range(segment: Dict[str, Any], key: str) -> Tuple[float, float]:
    raw = segment.get(key) or {}
    try:
        start = float(raw.get("start") or 0.0) / MICROS
        duration = float(raw.get("duration") or 0.0) / MICROS
    except (TypeError, ValueError):
        return 0.0, 0.0
    return round(max(0.0, start), 4), round(max(0.0, duration), 4)


def _speed(segment: Dict[str, Any]) -> float:
    raw = segment.get("speed")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def _material_path(material: Dict[str, Any]) -> str:
    for key in ("path", "local_material_path", "file_path"):
        value = material.get(key)
        if isinstance(value, str) and value:
            return os.path.normpath(value.replace("/", os.sep))
    return ""


def _resolve_media(path: str, draft_dir: str) -> str:
    """把草稿里的素材路径变成能直接打开的本机路径。

    剪映把朗读/字幕音频存在**草稿目录**下，草稿里写成
    ``##_draftpath_placeholder_<uuid>_##/textReading/xxx.wav``。当成绝对路径去
    open 必然失败，报出来的还是跟用户无关的怪路径；这里把占位前缀换回草稿目录。
    """
    if not path:
        return path
    text = str(path).replace("\\", "/")
    match = _PLACEHOLDER.match(text)
    if match:
        text = text[match.end():]
    absolute = os.path.isabs(text) or (len(text) > 1 and text[1] == ":")
    if absolute:
        return os.path.normpath(text)
    if draft_dir:
        return os.path.normpath(os.path.join(draft_dir, text))
    return os.path.normpath(text)


def _video_item(segment: Dict[str, Any], material: Dict[str, Any]) -> Dict[str, Any]:
    src_start, src_dur = _range(segment, "source_timerange")
    tl_start, tl_dur = _range(segment, "target_timerange")
    speed = _speed(segment)
    photo = str(material.get("type") or "").lower() in ("photo", "image")
    if src_dur <= 0.0:
        # 没写 source_timerange 时优先用**片段在时间线上的长度**：素材有多长不代表
        # 这一段用了多长（实测踩过：2 秒的片段被按 4 秒素材全长算，成片凭空多 2 秒）。
        if tl_dur > 0:
            src_dur = tl_dur
        elif material.get("duration"):
            try:
                src_dur = round(float(material["duration"]) / MICROS, 4)
            except (TypeError, ValueError):
                src_dur = tl_dur
    return {"file": _material_path(material), "src_start": src_start,
            "src_dur": src_dur if src_dur > 0 else tl_dur,
            "tl_start": tl_start, "tl_dur": tl_dur if tl_dur > 0 else src_dur,
            "speed": speed, "photo": photo,
            "desc": str((material.get("material_name") or ""))}


def _text_item(segment: Dict[str, Any], material: Dict[str, Any]) -> Dict[str, Any]:
    tl_start, tl_dur = _range(segment, "target_timerange")
    return {"text": _text_content(material), "tl_start": tl_start,
            "tl_dur": tl_dur, "style": "caption",
            "stylehint": _style_hint(segment, material)}


def _style_hint(segment: Dict[str, Any], material: Dict[str, Any]) -> Dict[str, Any]:
    """从草稿里能可靠拿到的那点样式信息：颜色、位置、描边、关键词。

    字号**不猜**：剪映的 ``font_size``（实测 5.0 在 1280×720 上）没有公开单位，
    照它换算到我们的 px 只能靠试；猜错比不猜更糟，所以字号一律留默认，
    由调用方在报告里说明。
    """
    hint: Dict[str, Any] = {}
    color = _hex_color(material.get("text_color")) or _content_color(material)
    if color:
        hint["color"] = color
    keywords = material.get("subtitle_keywords")
    if isinstance(keywords, list):
        words = [str(w).strip() for w in keywords if str(w).strip()]
        if words:
            hint["keywords"] = words
    border = _as_num(material.get("border_width"))
    if border and border > 0:
        # 只记「有没有描边」：剪映的 border_width 实测是 0.08 这种归一化值，
        # 换算成 px 要先知道字号，而字号我们没有标定过——猜一个数字不如用默认描边。
        hint["stroke"] = True
    clip = segment.get("clip") or {}
    transform = clip.get("transform") if isinstance(clip, dict) else None
    if isinstance(transform, dict):
        y = _as_num(transform.get("y"))
        if y is not None:
            # 剪映的 y 以画面中心为 0、向下为正；字幕通常在 +0.3 附近。
            hint["y"] = round(y, 3)
            hint["zone"] = "bottom" if y > 0.15 else ("top" if y < -0.15 else "middle")
    return hint


def _hex_color(raw: Any) -> str:
    """``#ffde00`` / ``[1.0, 0.87, 0.0]`` → ``#FFDE00``。"""
    if isinstance(raw, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", raw.strip()):
        return raw.strip().upper()
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        try:
            parts = [max(0, min(255, int(round(float(v) * 255)))) for v in raw[:3]]
        except (TypeError, ValueError):
            return ""
        return "#%02X%02X%02X" % tuple(parts)
    return ""


def _content_color(material: Dict[str, Any]) -> str:
    """颜色也可能藏在 ``content`` 的 ``styles[0].fill`` 里。"""
    raw = material.get("content")
    if not isinstance(raw, str):
        return ""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    styles = parsed.get("styles") if isinstance(parsed, dict) else None
    if not isinstance(styles, list) or not styles:
        return ""
    fill = (styles[0] or {}).get("fill") or {}
    solid = ((fill.get("content") or {}).get("solid") or {})
    return _hex_color(solid.get("color"))


def _as_num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None



def _audio_item(segment: Dict[str, Any], material: Dict[str, Any]) -> Dict[str, Any]:
    src_start, _ = _range(segment, "source_timerange")
    tl_start, tl_dur = _range(segment, "target_timerange")
    kind = "music" if str(material.get("type") or "").lower() != "extract" else "vo"
    return {"file": _material_path(material), "src_start": src_start,
            "tl_start": tl_start, "tl_dur": tl_dur, "kind": kind}


def _text_content(material: Dict[str, Any]) -> str:
    """文案本体藏在 ``content`` 这个 JSON 字符串里（``{"text": "..."}``）。"""
    raw = material.get("content")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(parsed, dict):
            text = parsed.get("text")
            if isinstance(text, str):
                return text
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("text"), str):
        return raw["text"]
    return str(material.get("text") or "")


def _read_fps(content: Dict[str, Any]) -> float:
    """fps 在剪映里位置不固定，按已知几处挨个找，都没有就 30。"""
    assistant = content.get("function_assistant_info") or {}
    candidates = [
        (assistant.get("fps") or {}).get("value") if isinstance(assistant, dict) else None,
        (content.get("canvas_config") or {}).get("fps"),
        (content.get("config") or {}).get("fps"),
    ]
    for value in candidates:
        try:
            fps = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if 1.0 <= fps <= 240.0:
            return round(fps, 3)
    return 30.0


def _build_texts(items: Sequence[Dict[str, Any]],
                 canvas: Canvas) -> Tuple[Dict[str, TextStyle], List[TextSegment]]:
    """按草稿里读到的颜色/位置/描边分组，造出对应的样式名。

    剪映允许每条字幕各调各的，我们只能一组一个样式；所以按
    ``(zone, color, 有无描边)`` 归并——同组共用一条样式，不同组各自命名。
    字号不还原（见 ``_style_hint`` 的说明），用画布默认值。
    """
    base = planner.default_styles(canvas)["caption"]
    groups: Dict[Tuple[str, str, bool], str] = {}
    styles: Dict[str, TextStyle] = {}
    out: List[TextSegment] = []
    for item in items:
        hint = item.get("stylehint") or {}
        zone = str(hint.get("zone") or "bottom")
        color = str(hint.get("color") or base.color)
        stroke = bool(hint.get("stroke"))
        key = (zone, color, stroke)
        name = groups.get(key)
        if name is None:
            plain = (key == ("bottom", base.color, False))
            name = "caption" if (plain and not groups) else "import_%d" % (len(groups) + 1)
            groups[key] = name
            styles[name] = _style_from_hint(base, hint, zone, color, canvas)
        out.append(TextSegment(text=_wrap_keywords(item["text"], hint.get("keywords")),
                               tl_start=item["tl_start"], tl_dur=item["tl_dur"],
                               style=name))
    return styles, out


def _style_from_hint(base: TextStyle, hint: Dict[str, Any], zone: str,
                     color: str, canvas: Canvas) -> TextStyle:
    style = replace(base, color=color)
    if not hint.get("stroke"):
        style.stroke_width_px = 0.0
    y = hint.get("y")
    if isinstance(y, (int, float)):
        if zone == "bottom":
            style.bottom_margin_px = float(max(40, int(canvas.height * (0.5 - float(y)))))
            style.center_ratio_y = None
        else:
            # 留 10% 安全边：贴边写的字幕在竖屏上会被裁掉半个字。
            style.center_ratio_y = float(min(0.90, max(0.10, 0.5 + float(y))))
            style.bottom_margin_px = None
    return style


def _wrap_keywords(text: str, keywords: Optional[Sequence[str]]) -> str:
    """把关键词包进我们的换色标记：``他说手环在箱子里`` → ``他说｜手环｜在箱子里``。

    分隔符成对出现才生效（白/黄交替），所以每个关键词前后各插一个。
    """
    if not keywords:
        return text
    spans: List[Tuple[int, int]] = []
    for word in keywords:
        if not word:
            continue
        start = text.find(word)
        if start < 0:
            continue
        end = start + len(word)
        if any(start < e and s < end for s, e in spans):   # 重叠就只留第一个
            continue
        spans.append((start, end))
    if not spans:
        return text
    pieces: List[str] = []
    cursor = 0
    for start, end in sorted(spans):
        pieces.append(text[cursor:start])
        pieces.append("\uff5c" + text[start:end] + "\uff5c")
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


# 「读得懂但不还原」的四类东西，各自在 materials / 段落里叫什么。
_EFFECT_KEYS = ("video_effects", "effects", "filters", "audio_effects", "masks")


def _lost_features(content: Dict[str, Any], tracks: List[Any],
                   materials: Dict[str, Any]) -> Dict[str, int]:
    """数一数草稿里有多少转场、特效、关键帧——它们能读出来但不重建。"""
    counts: Dict[str, int] = {}

    transitions = _by_id(materials.get("transitions"))
    used_transition = 0
    effect_ids = set()
    for key in _EFFECT_KEYS:
        effect_ids |= set(_by_id(materials.get(key)))
    used_effects = 0
    keyframes = 0
    for track in tracks:
        if not isinstance(track, dict):
            continue
        for segment in track.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            for ref in segment.get("extra_material_refs") or []:
                if ref in transitions:
                    used_transition += 1
                if ref in effect_ids:
                    used_effects += 1
            for item in segment.get("common_keyframes") or []:
                if isinstance(item, dict) and (item.get("keyframe_list")
                                               or item.get("keyframe_list_2")):
                    keyframes += 1
            if isinstance(segment.get("keyframes"), dict) and segment["keyframes"]:
                keyframes += 1

    root_keyframes = content.get("keyframes")
    if isinstance(root_keyframes, dict):
        for _name, items in root_keyframes.items():
            if isinstance(items, list):
                keyframes += len([item for item in items if item])

    if used_transition:
        counts["转场"] = used_transition
    if used_effects:
        counts["特效/滤镜"] = used_effects
    if keyframes:
        counts["关键帧"] = keyframes
    return counts


def _is_main_track(track: Dict[str, Any], main: Optional[Dict[str, Any]]) -> bool:
    """这条视频轨是不是主轨。没有主轨信息时一律当中轨（保守）。"""
    return main is None or track is main


def _main_video_track(tracks: List[Any]) -> Optional[Dict[str, Any]]:
    """挑主视频轨：跳过 ``flag == 2``（剪映用它标画中画），其余取总时长最长的。"""
    candidates: List[Tuple[float, Dict[str, Any]]] = []
    for track in tracks:
        if not isinstance(track, dict) or track.get("type") != "video":
            continue
        if int(track.get("flag") or 0) == 2:
            continue
        total = 0.0
        for segment in track.get("segments") or []:
            if isinstance(segment, dict):
                total += _range(segment, "target_timerange")[1]
        if total > 0:
            candidates.append((total, track))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]
