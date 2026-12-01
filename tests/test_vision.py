"""「借眼睛」的用例：请求体长什么样、失败时说什么人话。

全部用 mock 顶掉 ``vision._post_json``——这里验的是**我们发什么、怎么解释回包**，
不是对方能不能连上。
"""
import base64
import json
import os
import unittest
from unittest import mock

from . import tmpdir
from cutwright import models, vision

# 1×1 的透明 PNG：够小，可以直接当测试素材。
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg==")


def _write_png(path):
    with open(path, "wb") as handle:
        handle.write(_PNG)
    return path


def _write_config(tmp, *, with_key=True, vision_model="vl-1"):
    config = models.ModelsConfig()
    config.add(models.Provider(
        name="main", base_url="https://example.test/v1",
        api_key="sk-secret" if with_key else "",
        vision_model=vision_model), activate=True)
    path = os.path.join(tmp, "models.json")
    models.save(config, path)
    return path


class DataUrlTest(unittest.TestCase):
    def test_png_becomes_a_data_url(self):
        with tmpdir("vision-url") as tmp:
            path = _write_png(os.path.join(tmp, "a.png"))
            url = vision.data_url(path)
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]), _PNG)

    def test_missing_file_says_the_path(self):
        with self.assertRaises(vision.VisionError) as caught:
            vision.data_url("/definitely/not/here.png")
        self.assertIn("图片不存在", str(caught.exception))

    def test_empty_file_is_rejected(self):
        with tmpdir("vision-empty") as tmp:
            path = os.path.join(tmp, "empty.png")
            open(path, "wb").close()
            with self.assertRaises(vision.VisionError) as caught:
                vision.data_url(path)
        self.assertIn("空的", str(caught.exception))

    def test_oversized_file_tells_you_how_to_shrink_it(self):
        with tmpdir("vision-big") as tmp:
            path = _write_png(os.path.join(tmp, "big.png"))
            with mock.patch.object(vision, "MAX_IMAGE_BYTES", 10):
                with self.assertRaises(vision.VisionError) as caught:
                    vision.data_url(path)
        self.assertIn("ffmpeg", str(caught.exception))


class PayloadTest(unittest.TestCase):
    def test_payload_has_prompt_and_one_image_per_path(self):
        with tmpdir("vision-payload") as tmp:
            first = _write_png(os.path.join(tmp, "a.png"))
            second = _write_png(os.path.join(tmp, "b.png"))
            payload = vision.build_payload("vl-1", "描述一下", [first, second])
        content = payload["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "描述一下"})
        self.assertEqual([item["type"] for item in content[1:]], ["image_url", "image_url"])
        self.assertEqual(payload["model"], "vl-1")
        self.assertLessEqual(payload["temperature"], 1.0)


class DescribeTest(unittest.TestCase):
    def test_sends_to_chat_completions_and_returns_text(self):
        seen = {}

        def fake_post(url, payload, key, timeout):
            seen.update(url=url, payload=payload, key=key, timeout=timeout)
            return {"choices": [{"message": {"content": "  一只猫在窗台上  "}}]}

        with tmpdir("vision-describe") as tmp:
            config = _write_config(tmp)
            image = _write_png(os.path.join(tmp, "a.png"))
            with mock.patch.object(vision, "_post_json", side_effect=fake_post):
                text = vision.describe([image], "画面里有什么", models_path=config)
        self.assertEqual(text, "一只猫在窗台上")
        self.assertEqual(seen["url"], "https://example.test/v1/chat/completions")
        self.assertEqual(seen["key"], "sk-secret")
        self.assertEqual(seen["payload"]["model"], "vl-1")

    def test_too_many_images_is_refused_before_sending(self):
        with mock.patch.object(vision, "_post_json") as post:
            with self.assertRaises(vision.VisionError) as caught:
                vision.describe(["a.png"] * (vision.MAX_IMAGES + 1))
        self.assertIn("最多", str(caught.exception))
        post.assert_not_called()

    def test_provider_without_key_says_which_env_var(self):
        with tmpdir("vision-nokey") as tmp:
            config = _write_config(tmp, with_key=False)
            image = _write_png(os.path.join(tmp, "a.png"))
            with mock.patch.object(vision, "_post_json") as post:
                with self.assertRaises(vision.VisionError) as caught:
                    vision.describe([image], models_path=config)
        self.assertIn("API key", str(caught.exception))
        post.assert_not_called()

    def test_provider_without_vision_model_says_how_to_add_it(self):
        with tmpdir("vision-novl") as tmp:
            config = _write_config(tmp, vision_model="")
            image = _write_png(os.path.join(tmp, "a.png"))
            with mock.patch.object(vision, "_post_json") as post:
                with self.assertRaises(vision.VisionError) as caught:
                    vision.describe([image], models_path=config)
        self.assertIn("vision_model", str(caught.exception))
        post.assert_not_called()


class ReplyParsingTest(unittest.TestCase):
    def test_error_object_becomes_a_message(self):
        with self.assertRaises(vision.VisionError) as caught:
            vision._text_of({"error": {"message": "模型不存在"}})
        self.assertIn("模型不存在", str(caught.exception))

    def test_missing_choices_mentions_the_raw_shape(self):
        with self.assertRaises(vision.VisionError) as caught:
            vision._text_of({"weird": True})
        self.assertIn("choices", str(caught.exception))

    def test_array_content_is_joined(self):
        text = vision._text_of({"choices": [{"message": {"content": [
            {"text": "第一段"}, {"text": "第二段"}]}}]})
        self.assertEqual(text, "第一段第二段")

    def test_empty_content_is_an_error_not_an_empty_string(self):
        with self.assertRaises(vision.VisionError) as caught:
            vision._text_of({"choices": [{"message": {"content": "   "}}]})
        self.assertIn("空内容", str(caught.exception))


class HttpHintTest(unittest.TestCase):
    def test_each_common_status_says_what_to_do_next(self):
        cases = {
            401: "models list",
            403: "权限",
            404: "/v1",
            429: "限速",
        }
        for code, needle in cases.items():
            with self.subTest(code=code):
                self.assertIn(needle, vision._http_hint(code, "detail"))

    def test_unknown_status_keeps_the_code(self):
        self.assertIn("500", vision._http_hint(500, "boom"))


class ProbeTest(unittest.TestCase):
    def test_ok_reply_is_reported(self):
        with tmpdir("vision-probe") as tmp:
            config = _write_config(tmp)
            with mock.patch.object(vision, "_post_json",
                                   return_value={"choices": [{"message": {"content": "OK"}}]}):
                result = vision.probe(models_path=config)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reply"], "OK")
        self.assertEqual(result["model"], "vl-1")
        self.assertGreaterEqual(result["seconds"], 0.0)

    def test_failure_is_returned_not_raised(self):
        with tmpdir("vision-probe-fail") as tmp:
            config = _write_config(tmp)
            with mock.patch.object(vision, "_post_json",
                                   side_effect=vision.VisionError("429 限速")):
                result = vision.probe(models_path=config)
        self.assertFalse(result["ok"])
        self.assertIn("429", result["error"])

    def test_no_provider_is_reported(self):
        with tmpdir("vision-probe-none") as tmp:
            result = vision.probe(models_path=os.path.join(tmp, "absent.json"))
        self.assertFalse(result["ok"])
        self.assertIn("models add", result["error"])


if __name__ == "__main__":
    unittest.main()


class UrlErrorTest(unittest.TestCase):
    """连接失败时的文案：Windows 的 WinError 自带句号，不能拼成「。。」."""

    def test_windows_reason_with_period_does_not_double_up(self):
        import urllib.error
        from unittest import mock as _mock
        from cutwright import vision
        reason = "[WinError 10061] 由于目标计算机积极拒绝，无法连接。"
        with _mock.patch("urllib.request.urlopen",
                         side_effect=urllib.error.URLError(reason)):
            with self.assertRaises(vision.VisionError) as caught:
                vision._post_json("http://127.0.0.1:9/v1", {}, "k", 1.0)
        message = str(caught.exception)
        self.assertNotIn("。。", message)
        self.assertTrue(message.endswith("。"), message)
        self.assertIn("——检查 base_url", message)
