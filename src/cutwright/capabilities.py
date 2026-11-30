"""手里的牌：这个 agent 现在能「看」到什么程度。

一句话概括动机：同样的 SKILL.md，配一个看不见画面的模型和一个能看画面的模型，
产出质量差得很远——差的不是提示词，是**它到底有没有看**。所以把「看的能力」
变成一件可探测、可声明、可检查的事：

- ``vision-native``：宿主模型自己收得进图片。允许直接用眼睛判断机位、构图、
  字幕有没有压住人脸。
- ``vision-proxy``：宿主看不见，但用户配了一个多模态模型（``cutwright models``）。
  做任何画面判断前**必须**先 ``cutwright vision describe`` 拿到文字，再按文字决策。
- ``blind``：两者都没有。只许用确定性检查（validate / plan / qc）和用户自己的
  眼睛；不许声称「我看过了」。

档位不是建模出来的，是声明出来的：agent 在会话开始时按宿主给的信息（模型名、
是否支持图片）声明一次，工具把声明和「用户配没配视觉模型」合并成当前档位。
查不到就老实说查不到——猜一个档位比不知道更糟。
"""
import datetime
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import config, models

STATE_ENV = "CUTWRIGHT_AGENT_STATE"

#: 宿主如果能直接报「我是谁、我看不看得见」，就不用写声明文件。装 agent 的脚本、
#: 或 DSH 这类知道模型名的宿主，把这两个环境变量传进来即可。
ENV_MODEL = "CUTWRIGHT_MODEL"
ENV_VISION = "CUTWRIGHT_MODEL_VISION"
_TRUE = ("1", "true", "yes", "on", "native")
_FALSE = ("0", "false", "no", "off", "none")

TIER_NATIVE = "vision-native"
TIER_PROXY = "vision-proxy"
TIER_BLIND = "blind"
TIERS = (TIER_NATIVE, TIER_PROXY, TIER_BLIND)

_TIER_LABEL = {
    TIER_NATIVE: "原生视觉（宿主模型自己看得见画面）",
    TIER_PROXY: "外部视觉（宿主看不见，靠 cutwright vision 转述）",
    TIER_BLIND: "看不见（没有任何视觉能力）",
}


class CapabilityError(ValueError):
    """声明不合法。"""


def state_path() -> str:
    override = os.environ.get(STATE_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "cutwright", "agent.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "cutwright", "agent.json")


@dataclass
class AgentState:
    """agent 对自己的一次声明。只存事实（模型名、能不能看图），不存推断。"""

    model: str = ""
    native_vision: Optional[bool] = None
    declared_at: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AgentState":
        native = raw.get("native_vision")
        return cls(
            model=str(raw.get("model", "") or ""),
            native_vision=None if native is None else bool(native),
            declared_at=str(raw.get("declared_at", "") or ""),
            note=str(raw.get("note", "") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"model": self.model, "native_vision": self.native_vision,
                "declared_at": self.declared_at, "note": self.note}


def load_state(path: Optional[str] = None) -> AgentState:
    target = path or state_path()
    if not os.path.exists(target):
        return AgentState()
    try:
        with open(target, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        # 声明文件坏了不该让整个 doctor 崩——当作「还没声明」。
        return AgentState(note="声明文件读不了，当作没声明")
    return AgentState.from_dict(raw if isinstance(raw, dict) else {})


def declare(model: str, native_vision: bool, *, note: str = "",
            path: Optional[str] = None) -> AgentState:
    """记下「我是什么模型、我看不看得见」。会话开始时调一次。"""
    state = AgentState(
        model=str(model or ""),
        native_vision=bool(native_vision),
        declared_at=datetime.datetime.now().replace(microsecond=0).isoformat(),
        note=note,
    )
    target = path or state_path()
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(state.to_dict(), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return state


@dataclass
class Capability:
    tier: str
    model: str = ""
    native_vision: Optional[bool] = None
    vision_provider: str = ""
    vision_model: str = ""
    declared_at: str = ""
    local: Dict[str, bool] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return _TIER_LABEL.get(self.tier, self.tier)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "label": self.label,
            "model": self.model,
            "native_vision": self.native_vision,
            "declared_at": self.declared_at,
            "vision_provider": self.vision_provider,
            "vision_model": self.vision_model,
            "local": dict(self.local),
            "notes": list(self.notes),
            "advice": self.advice(),
        }

    def advice(self) -> List[str]:
        """按档位给出可执行的做法。agent 读这几条就够了。"""
        if self.tier == TIER_NATIVE:
            return [
                "可以自己抽帧看画面：`ffmpeg -ss 3 -i out.mp4 -frames:v 1 f.png` 然后直接看图。",
                "画面判断（机位、构图、字幕压脸、过曝）以自己看到的为准，不要凭分镜表推断。",
                "创意决策可以更进取：镜头节奏、构图裁切、字幕位置都能按看到的画面调。",
            ]
        if self.tier == TIER_PROXY:
            return [
                "你看不见画面。做任何画面判断前先跑："
                "`cutwright vision f1.png f2.png --prompt '画面里主体在哪、有没有文字、亮不亮'`。",
                "只根据它返回的文字下结论；文字没说到的，就说「看不清」或问用户，不要补想象。",
                "确定性检查（validate / plan / qc）优先——它们不依赖视觉，结论更硬。",
            ]
        return [
            "你看不见画面，也没有可用的视觉模型：不要声称看过画面。",
            "只做确定性的事：validate 结构、plan 排布、qc 体检（含字幕可读性、响度、帧数）。",
            "需要目视的结论（构图、字幕压脸、色调）交给用户：给出要看的帧时间点，请他自己确认。",
            "想让 agent 看见画面：`cutwright models add main --base-url ... --vision-model ...`，"
            "然后重跑 `cutwright capability`。",
        ]


def _local_tools(paths: Optional[config.Paths] = None) -> Dict[str, bool]:
    paths = paths or config.discover()
    local = {
        "ffmpeg": bool(paths.ffmpeg),
        "ffprobe": bool(paths.ffprobe),
        "jianying": bool(paths.jianying_drafts),
        "resolve": bool(paths.resolve_support),
    }
    return local


def _vision_provider(models_path: Optional[str]) -> models.Provider:
    """挑一个「配了视觉模型且有 key」的提供方；没有就返回空 Provider。"""
    try:
        cfg = models.load(models_path)
    except models.ModelsError:
        return models.Provider(name="")
    candidates = [p for p in cfg.providers.values() if p.vision_model and p.key()]
    if not candidates:
        return models.Provider(name="")
    for provider in candidates:
        if provider.name == cfg.active:
            return provider
    return candidates[0]


def _missing_key_hint(models_path: Optional[str]) -> str:
    """配了视觉模型却没有 key 的提供方。

    只说「外部视觉 没配」会让人去翻文档；说清缺哪个环境变量，下一步就一步。
    """
    try:
        cfg = models.load(models_path)
    except models.ModelsError:
        return ""
    missing = []
    for provider in cfg.providers.values():
        if not provider.vision_model or provider.key():
            continue
        where = provider.api_key_env or "api_key"
        missing.append("%s（设 %s）" % (provider.name, where))
    return "、".join(missing)


def resolve(model: str = "", native_vision: Optional[bool] = None, *,
            models_path: Optional[str] = None,
            state_path_override: Optional[str] = None,
            paths: Optional[config.Paths] = None) -> Capability:
    """合并「宿主声明」与「用户配的视觉模型」，得出当前档位。"""
    state = load_state(state_path_override)
    notes: List[str] = []
    if state.note:
        notes.append(state.note)
    actual_model = (model or state.model or os.environ.get(ENV_MODEL, "")).strip()
    if native_vision is None:
        native_vision = state.native_vision
    if native_vision is None:
        hint = (os.environ.get(ENV_VISION) or "").strip().lower()
        if hint in _TRUE:
            native_vision = True
            notes.append("视觉能力来自环境变量 %s=%s" % (ENV_VISION, hint))
        elif hint in _FALSE:
            native_vision = False
            notes.append("视觉能力来自环境变量 %s=%s" % (ENV_VISION, hint))
    elif state.native_vision is not None and bool(native_vision) != state.native_vision:
        notes.append("本次参数与上次声明不一致（上一次 native_vision=%s），按本次的算。"
                     % state.native_vision)
    provider = _vision_provider(models_path)

    if native_vision is True:
        tier = TIER_NATIVE
    elif provider.name:
        tier = TIER_PROXY
    else:
        tier = TIER_BLIND

    if native_vision is None and not provider.name:
        notes.append("还没声明过模型能力（`cutwright capability --vision native|none --save`），"
                     "也没有配视觉模型——按看不见处理。")
        missing = _missing_key_hint(models_path)
        if missing:
            notes.append("已经配了视觉模型，但还没有 key：%s——设好环境变量再跑一次，"
                         "或用 `cutwright models add …` 补上。" % missing)
    if provider.name:
        notes.append("外部视觉: %s / %s" % (provider.name, provider.vision_model))
    return Capability(
        tier=tier, model=actual_model, native_vision=native_vision,
        vision_provider=provider.name, vision_model=provider.vision_model,
        declared_at=state.declared_at, local=_local_tools(paths), notes=notes)
