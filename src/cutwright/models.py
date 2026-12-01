"""模型接入配置：把「额外的多模态 / 语言模型」挂到 agent 上。

为什么单独存一份配置，而不是让用户改 DSH 的模型设置：

- 最常见的组合是「语言模型一般、但手上有个很强的多模态模型」。这类用户不该
  为了看一眼画面就把整个 agent 换掉；
- API key 属于用户自己的资产，应该待在他自己的目录里（``%APPDATA%`` /
  ``~/.config``），不进仓库、不进分镜表、不跟着项目一起被提交；
- agent 只认一个入口：``cutwright vision describe a.png``。端点、模型名、key
  怎么配，都是这一层的事。

密钥优先级：``api_key_env`` 指向的环境变量 > 配置文件里的 ``api_key``。
推荐前者——环境变量不会跟着备份、同步、截图一起泄漏。
"""
import base64
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

#: 覆盖配置文件路径。测试与多套配置共用时用得上。
CONFIG_ENV = "CUTWRIGHT_MODELS"

#: 只支持 OpenAI 兼容的 ``/chat/completions``。国内中转、自建网关、vLLM 都走这个。
KIND_OPENAI = "openai"
SUPPORTED_KINDS = (KIND_OPENAI,)


class ModelsError(ValueError):
    """配置读不了 / 提供方不存在 / 缺 key。消息本身就要能直接给人看。"""


def models_path() -> str:
    """配置文件落点。Windows 用 ``%APPDATA%``，其他平台用 XDG。"""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "cutwright", "models.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "cutwright", "models.json")


def _mask(secret: str) -> str:
    """只回后四位。日志、截图、``--json`` 里都不该出现整把 key。"""
    if not secret:
        return ""
    tail = secret[-4:] if len(secret) > 4 else ""
    return "****" + tail


@dataclass
class Provider:
    """一个 OpenAI 兼容端点。"""

    name: str
    kind: str = KIND_OPENAI
    base_url: str = ""
    api_key_env: str = ""
    api_key: str = ""
    vision_model: str = ""
    text_model: str = ""
    note: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Provider":
        known = {"name", "kind", "base_url", "api_key_env", "api_key",
                 "vision_model", "text_model", "note"}
        return cls(
            name=str(raw.get("name", "")),
            kind=str(raw.get("kind", KIND_OPENAI) or KIND_OPENAI),
            base_url=str(raw.get("base_url", "") or ""),
            api_key_env=str(raw.get("api_key_env", "") or ""),
            api_key=str(raw.get("api_key", "") or ""),
            vision_model=str(raw.get("vision_model", "") or ""),
            text_model=str(raw.get("text_model", "") or ""),
            note=str(raw.get("note", "") or ""),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "kind": self.kind,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "vision_model": self.vision_model,
            "text_model": self.text_model,
        }
        # 只在真的写进配置文件时才落盘明文 key；环境变量引用优先。
        if self.api_key:
            d["api_key"] = self.api_key
        if self.note:
            d["note"] = self.note
        d.update(self.extra)
        return d

    def key(self) -> str:
        """当前生效的密钥：环境变量优先，其次配置文件。"""
        if self.api_key_env:
            value = (os.environ.get(self.api_key_env) or "").strip()
            if value:
                return value
        return (self.api_key or "").strip()

    def key_source(self) -> str:
        if self.api_key_env and (os.environ.get(self.api_key_env) or "").strip():
            return "env:" + self.api_key_env
        if self.api_key:
            return "file"
        return ""

    def masked(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "api_key": _mask(self.api_key),
            "key_source": self.key_source(),
            "has_key": bool(self.key()),
            "vision_model": self.vision_model,
            "text_model": self.text_model,
            "note": self.note,
        }


@dataclass
class ModelsConfig:
    providers: Dict[str, Provider] = field(default_factory=dict)
    active: str = ""

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ModelsConfig":
        if not isinstance(raw, dict):
            raise ModelsError("models.json 顶层应该是对象，现在是 %s。"
                              "用 `cutwright models add ...` 重写一份。"
                              % type(raw).__name__)
        raw_providers = raw.get("providers") or {}
        if not isinstance(raw_providers, dict):
            # 手写配置最容易写成数组；这里必须说清楚，否则会抛裸 AttributeError。
            raise ModelsError(
                "models.json 里的 providers 应该是对象（名字 → 配置），现在是 %s。"
                "用 `cutwright models add ...` 写，或照文档改成对象。"
                % type(raw_providers).__name__)
        providers: Dict[str, Provider] = {}
        for name, item in raw_providers.items():
            if not isinstance(item, dict):
                continue
            provider = Provider.from_dict(dict(item, name=name))
            if provider.name:
                providers[provider.name] = provider
        return cls(providers=providers, active=str(raw.get("active", "") or ""))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "active": self.active,
            "providers": {name: p.to_dict() for name, p in self.providers.items()},
        }

    def masked(self) -> Dict[str, Any]:
        return {
            "path": models_path(),
            "active": self.active,
            "providers": [p.masked() for p in self.providers.values()],
        }

    def get(self, name: Optional[str] = None) -> Provider:
        """取某个提供方；不给名字就用 ``active``，没设就取唯一那个。"""
        if name:
            provider = self.providers.get(name)
            if provider is None:
                known = "、".join(sorted(self.providers)) or "（还没配过任何提供方）"
                raise ModelsError(
                    "没有叫 %r 的模型提供方。现有: %s。"
                    "先跑 `cutwright models add %s --base-url ... --vision-model ...`。"
                    % (name, known, name))
            return provider
        if self.active:
            return self.get(self.active)
        if len(self.providers) == 1:
            return next(iter(self.providers.values()))
        if not self.providers:
            raise ModelsError(
                "还没有配过任何模型提供方。跑 `cutwright models add main "
                "--base-url https://api.openai.com/v1 --api-key-env OPENAI_API_KEY "
                "--vision-model gpt-4o-mini` 建一个。")
        raise ModelsError(
            "有多个提供方但没设 active：用 `cutwright models use <名字>` 选一个，"
            "或者调用时加 --provider。")

    def add(self, provider: Provider, activate: bool = False) -> None:
        if not provider.name:
            raise ModelsError("提供方必须有名字。")
        if provider.kind not in SUPPORTED_KINDS:
            raise ModelsError("暂不支持的 kind %r，只认 %s"
                              % (provider.kind, "/".join(SUPPORTED_KINDS)))
        if not provider.base_url:
            raise ModelsError("必须有 base_url，例如 https://api.openai.com/v1")
        self.providers[provider.name] = provider
        if activate or not self.active:
            self.active = provider.name

    def remove(self, name: str) -> bool:
        if name not in self.providers:
            return False
        del self.providers[name]
        if self.active == name:
            self.active = next(iter(self.providers), "")
        return True


def load(path: Optional[str] = None) -> ModelsConfig:
    """读配置。文件不存在时返回空配置（这不是错误——大多数人一开始就是空的）。"""
    target = path or models_path()
    if not os.path.exists(target):
        return ModelsConfig()
    try:
        with open(target, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as error:
        raise ModelsError("读不了模型配置 %s：%s" % (target, error))
    if not isinstance(raw, dict):
        raise ModelsError("模型配置 %s 应该是一个 JSON 对象。" % target)
    return ModelsConfig.from_dict(raw)


def save(cfg: ModelsConfig, path: Optional[str] = None) -> str:
    """写配置。文件权限尽量收紧到 600（Windows 上是否生效取决于文件系统）。"""
    target = path or models_path()
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(cfg.to_dict(), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def describe_sources(cfg: ModelsConfig) -> List[str]:
    """给 doctor / capability 用：一句话说明每个提供方是否可用。"""
    lines: List[str] = []
    for provider in cfg.providers.values():
        state = "已配 key（%s）" % provider.key_source() if provider.key() else "缺 key"
        vision = provider.vision_model or "没配视觉模型"
        star = "*" if provider.name == cfg.active else " "
        lines.append("%s %s: %s / %s / %s"
                     % (star, provider.name, provider.base_url or "(无 base_url)",
                        vision, state))
    return lines


def encode_file(path: str) -> str:
    """给测试与小文件用：读成 base64。真正的图片编码在 ``vision`` 里。"""
    with open(path, "rb") as handle:
        return base64.b64encode(handle.read()).decode("ascii")
