"""让 agent「看得见画面」：调用户自己配的多模态模型。

为什么需要这一层：很多用户的语言模型一般（写文案、排结构够用），但手上有个
很强的多模态模型。把两者的分工摆明——语言模型做决策，视觉模型只回答
「这几帧里有什么」，比整体换模型便宜也稳。

这里只依赖标准库：一个 POST 而已，不值得为它拖进 SDK。图片超过 ``max_side``
时用 Pillow 缩一下（装了 ``render`` extra 就有），没装就原样发——所以对超大
截图会有明确的体积报错，而不是悄悄超时。
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

from . import models

#: 一次最多几张图。多了模型也看不过来，还会把请求撑爆。
MAX_IMAGES = 8

#: 单张图的体积上限（base64 之前）。超过就让用户先缩图——错误信息里给命令。
MAX_IMAGE_BYTES = 8 * 1024 * 1024

#: 长边上限。视觉模型对 1024 以上的细节收益很小，token 却很贵。
DEFAULT_MAX_SIDE = 1024

DEFAULT_PROMPT = (
    "用中文描述这些画面：主体是什么、构图与机位、光线与色调、画面里能读到的文字。"
    "不确定的地方直接说不确定，不要猜。"
)

_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


class VisionError(RuntimeError):
    """看不了 / 配错了 / 请求失败。消息要能直接给人看。"""


def _mime_for(path: str) -> str:
    return _MIME.get(os.path.splitext(path)[1].lower(), "image/png")


def _shrink(data: bytes, path: str, max_side: int) -> bytes:
    """超过长边就在内存里缩一下；没装 Pillow 就原样返回。"""
    if max_side <= 0:
        return data
    try:
        from PIL import Image           # 可选依赖：装了 render extra 才有
    except Exception:
        return data
    try:
        import io

        with Image.open(io.BytesIO(data)) as image:
            if max(image.size) <= max_side:
                return data
            image = image.convert("RGB") if image.mode not in ("RGB", "L") else image
            scale = max_side / float(max(image.size))
            size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
            buffer = io.BytesIO()
            image.resize(size).save(buffer, format="PNG")
            return buffer.getvalue()
    except Exception:
        # 图片本身有问题就交给模型去报错，这里不拦。
        return data


def data_url(path: str, max_side: int = DEFAULT_MAX_SIDE) -> str:
    """把一张图读成 ``data:image/...;base64,...``。"""
    if not os.path.isfile(path):
        raise VisionError("图片不存在: %s" % path)
    with open(path, "rb") as handle:
        data = handle.read()
    if not data:
        raise VisionError("图片是空的: %s" % path)
    if len(data) > MAX_IMAGE_BYTES:
        raise VisionError(
            "图片太大（%.1f MB）：%s。先缩一下再发，例如 `ffmpeg -i \"%s\" -vf "
            "scale='min(1024,iw)':-2 -frames:v 1 small.png`，或者装上 Pillow"
            "（`pip install pillow`）让 cutwright 自动缩。"
            % (len(data) / 1048576.0, path, path))
    data = _shrink(data, path, max_side)
    return "data:%s;base64,%s" % (_mime_for(path), base64.b64encode(data).decode("ascii"))


def build_payload(model: str, prompt: str, images: Sequence[str],
                  max_side: int = DEFAULT_MAX_SIDE) -> Dict[str, Any]:
    """OpenAI 兼容的 ``/chat/completions`` 请求体。"""
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for path in images:
        content.append({"type": "image_url",
                        "image_url": {"url": data_url(path, max_side)}})
    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 800,
    }


def _post_json(url: str, payload: Dict[str, Any], key: str,
               timeout: float) -> Dict[str, Any]:
    """一个 POST。单独拆出来是为了让测试能替换掉它。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", "replace")[:600]
        except Exception:
            pass
        raise VisionError(_http_hint(error.code, detail))
    except urllib.error.URLError as error:
        # Windows 的 WinError 文本自带句号（「…无法连接。」），再补一个就成了「。。」。
        reason = str(getattr(error, "reason", error)).strip().rstrip("。.!！;；")
        raise VisionError(
            "连不上 %s：%s——检查 base_url 是否要带 /v1、公司网络是否要代理。"
            % (url, reason))
    except Exception as error:                      # 超时、TLS、被重置
        raise VisionError("请求 %s 失败：%s: %s"
                          % (url, type(error).__name__, error))
    try:
        return json.loads(text)
    except ValueError:
        raise VisionError("对方返回的不是 JSON（前 200 字）：%s" % text[:200])


def _http_hint(code: int, detail: str) -> str:
    """把常见的 HTTP 错误翻译成「下一步该做什么」。"""
    if code == 401:
        return ("401 未授权：key 不对或没生效。用 `cutwright models list` 看 "
                "key_source；环境变量要重启终端才生效。返回：%s" % detail)
    if code == 403:
        return "403 拒绝访问：这个 key 没有该模型的权限。返回：%s" % detail
    if code == 404:
        return ("404 找不到：base_url 写错（常见是少了 /v1），或模型名不存在。"
                "返回：%s" % detail)
    if code == 429:
        return "429 限速/欠费：稍后重试或换提供方。返回：%s" % detail
    return "HTTP %d：%s" % (code, detail)


def describe(images: Sequence[str], prompt: str = DEFAULT_PROMPT, *,
             provider: Optional[str] = None, models_path: Optional[str] = None,
             timeout: float = 60.0, max_side: int = DEFAULT_MAX_SIDE) -> str:
    """看图说话。返回模型给的文本。

    调用方（agent）拿到的就是「画面里有什么」，不该再自己想象画面。
    """
    paths = [p for p in images if p]
    if not paths:
        raise VisionError("没有给图片。")
    if len(paths) > MAX_IMAGES:
        raise VisionError("一次最多 %d 张图，现在给了 %d 张。"
                          % (MAX_IMAGES, len(paths)))
    config = models.load(models_path)
    try:
        target = config.get(provider)
    except models.ModelsError as error:
        raise VisionError(str(error))
    if not target.vision_model:
        raise VisionError(
            "提供方 %r 没配 vision_model。补上它：`cutwright models add %s "
            "--vision-model <模型名>`（其余字段会保留）。" % (target.name, target.name))
    key = target.key()
    if not key:
        raise VisionError(
            "提供方 %r 没有可用的 API key。设置环境变量 %s，或者重新 add 时给 "
            "--api-key。" % (target.name, target.api_key_env or "<你的变量名>"))
    url = target.base_url.rstrip("/") + "/chat/completions"
    payload = build_payload(target.vision_model, prompt or DEFAULT_PROMPT, paths, max_side)
    data = _post_json(url, payload, key, timeout)
    return _text_of(data)


def _text_of(data: Dict[str, Any]) -> str:
    """从 OpenAI 兼容响应里取正文。中转偶尔少字段——错误要说清是哪一种。"""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        error = data.get("error")
        if isinstance(error, dict) and error.get("message"):
            raise VisionError("模型返回错误：%s" % error["message"])
        raise VisionError("响应里没有 choices：%s" % json.dumps(data, ensure_ascii=False)[:300])
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):           # 少数实现回数组
        content = "".join(part.get("text", "") for part in content
                          if isinstance(part, dict))
    text = (content or "").strip()
    if not text:
        raise VisionError("模型回了空内容（也许被安全策略拦了）：%s"
                          % json.dumps(choices[0], ensure_ascii=False)[:300])
    return text


_PIXEL_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)


def probe(provider: Optional[str] = None, *, models_path: Optional[str] = None,
          timeout: float = 30.0) -> Dict[str, Any]:
    """连通性自检：发一张 1×1 的图，问它回 OK。不打印、不落盘密钥。"""
    config = models.load(models_path)
    try:
        target = config.get(provider)
    except models.ModelsError as error:
        return {"ok": False, "provider": provider or "", "error": str(error)}
    if not target.vision_model:
        return {"ok": False, "provider": target.name,
                "error": "没配 vision_model"}
    key = target.key()
    if not key:
        return {"ok": False, "provider": target.name,
                "error": "缺 key（环境变量 %s）" % (target.api_key_env or "未设置")}
    url = target.base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": target.vision_model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "只回复 OK"},
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64," + _PIXEL_PNG}},
        ]}],
        "max_tokens": 8,
    }
    started = time.time()
    try:
        data = _post_json(url, payload, key, timeout)
        text = _text_of(data)
    except VisionError as error:
        return {"ok": False, "provider": target.name,
                "model": target.vision_model, "error": str(error),
                "seconds": round(time.time() - started, 2)}
    return {"ok": True, "provider": target.name, "model": target.vision_model,
            "reply": text[:80], "seconds": round(time.time() - started, 2)}
