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

#: 语言/剪辑的档位。视觉能力有硬信号（收不收得进图片），语言能力没有——
#: 只能靠宿主声明，或按模型名粗筛。**认不出就是 standard**：猜强了会让 agent
#: 承诺它做不到的事，猜弱了只是多做几步确定性检查，后者便宜得多。
LEVEL_ENV = "CUTWRIGHT_MODEL_LEVEL"
LEVEL_BASIC = "basic"
LEVEL_STANDARD = "standard"
LEVEL_STRONG = "strong"
LEVELS = (LEVEL_BASIC, LEVEL_STANDARD, LEVEL_STRONG)
_STRONG_HINTS = ("gpt-5", "claude-4", "claude-opus", "deepseek-v4",
                 "gemini-3", "qwen3-max", "o3")
_LEVEL_LABEL = {
    LEVEL_BASIC: "基础（按默认参数把活干完，不自由发挥）",
    LEVEL_STANDARD: "标准（可以按素材调整，改动要说清依据）",
    LEVEL_STRONG: "强（允许自查一轮再改，复杂剧本一次排完）",
}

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
    level: str = ""
    declared_at: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AgentState":
        native = raw.get("native_vision")
        return cls(
            model=str(raw.get("model", "") or ""),
            native_vision=None if native is None else bool(native),
            level=str(raw.get("level", "") or ""),
            declared_at=str(raw.get("declared_at", "") or ""),
            note=str(raw.get("note", "") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"model": self.model, "native_vision": self.native_vision,
                "level": self.level,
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


def _normalize_level(raw: Any) -> str:
    """把档位字符串收敛到三个值之一；认不出返回空串（由调用方决定怎么兜）。"""
    text = str(raw or "").strip().lower()
    return text if text in LEVELS else ""


def _guess_level(model: str) -> str:
    """按模型名粗筛。认不出返回空串——不猜。"""
    name = (model or "").strip().lower()
    if not name:
        return ""
    for hint in _STRONG_HINTS:
        if hint in name:
            return LEVEL_STRONG
    return ""


def declare(model: str, native_vision: bool, *, note: str = "",
            level: str = "", path: Optional[str] = None) -> AgentState:
    """记下「我是什么模型、我看不看得见」。会话开始时调一次。"""
    state = AgentState(
        model=str(model or ""),
        native_vision=bool(native_vision),
        level=_normalize_level(level),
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
    #: 语言理解与剪辑判断的档位（三档同视觉，但含义是「允许做多复杂的事」）。
    language: str = LEVEL_STANDARD
    edit: str = LEVEL_STANDARD
    vision_provider: str = ""
    vision_model: str = ""
    declared_at: str = ""
    local: Dict[str, bool] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return _TIER_LABEL.get(self.tier, self.tier)

    @property
    def level_label(self) -> str:
        return _LEVEL_LABEL.get(self.language, self.language)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "label": self.label,
            "model": self.model,
            "native_vision": self.native_vision,
            "language": self.language,
            "edit": self.edit,
            "level_label": self.level_label,
            "declared_at": self.declared_at,
            "vision_provider": self.vision_provider,
            "vision_model": self.vision_model,
            "local": dict(self.local),
            "notes": list(self.notes),
            "advice": self.advice(),
        }

    def advice(self) -> List[str]:
        """按档位给出可执行的做法。agent 读这几条就够了。"""
        lines = self._vision_advice()
        return lines + self.level_advice()

    def level_advice(self) -> List[str]:
        """语言/剪辑档位能做什么、不能做什么。

        这三条是**行为契约**，不是形容词：basic 不许自由发挥，standard 改什么都要
        说依据，strong 才允许「渲一遍→看出来→改一遍」这种两趟活。
        """
        if self.language == LEVEL_BASIC:
            return [
                "用默认参数把活干完：validate → plan → build → qc，四步都跑通再说话。",
                "不要改分镜表里的剪点、构图、字幕断句；要改先问用户，由他决定。",
                "一次只做一件事，做完报数（时长、镜数、qc 结果），别顺手加戏。",
            ]
        if self.language == LEVEL_STRONG:
            return [
                "允许两趟：先渲一版、抽帧或跑 qc、再改一次重渲——但一次会话最多改一轮。",
                "复杂剧本可以一次排完：分场、拆句、按台词长短分镜，再统一检查节奏。",
                "改动要能说出依据（「第 3 镜 4.2s 太长，观众会等」），不许只说「优化了」。",
            ]
        return [
            "可以按素材调整：剪点、cx 构图、zoom、字幕断句都行，但每处改动要说清依据。",
            "时长对不上就 fit_duration，别靠手改一堆 tl_start。",
            "改完必须 validate + qc，把数字贴出来——「应该没问题」不算结论。",
        ]

    def _vision_advice(self) -> List[str]:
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


def resolve(model: str = "", native_vision: Optional[bool] = None, level: str = "", *,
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

    # 语言/剪辑档位：命令行 > 声明文件 > 环境变量 > 模型名粗筛 > standard。
    # 这一条没有硬信号，所以每一次「不是 standard」都记一条 note，方便事后追问。
    resolved_level = _normalize_level(level)
    if resolved_level:
        notes.append("语言/剪辑档位来自命令行: %s" % resolved_level)
    if not resolved_level:
        resolved_level = _normalize_level(state.level)
        if resolved_level:
            notes.append("语言/剪辑档位来自声明文件: %s" % resolved_level)
    if not resolved_level:
        resolved_level = _normalize_level(os.environ.get(LEVEL_ENV, ""))
        if resolved_level:
            notes.append("语言/剪辑档位来自环境变量 %s=%s" % (LEVEL_ENV, resolved_level))
    if not resolved_level:
        resolved_level = _guess_level(actual_model)
        if resolved_level:
            notes.append("语言/剪辑档位是按模型名粗筛的（%s）——认得出就用，认不出按 "
                         "standard 算；要精确就显式传 --level。" % actual_model)
    if not resolved_level:
        resolved_level = LEVEL_STANDARD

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
        language=resolved_level, edit=resolved_level,
        vision_provider=provider.name, vision_model=provider.vision_model,
        declared_at=state.declared_at, local=_local_tools(paths), notes=notes)
