"""模型接入配置的用例：密钥优先级、提供方选择、落盘不泄漏。

这些用例只走 ``models`` 的纯配置路径：``grep -n 'urllib|_post_json|urlopen|requests'
src/cutwright/models.py`` 命中 0 行，这一层根本没有发请求的代码。真正发请求的是
``vision``，它的用例在 ``tests/test_vision.py`` 里用 mock 顶掉 ``_post_json``。
"""
import json
import os
import unittest
from unittest import mock

from . import tmpdir
from cutwright import models


def _provider(**kwargs):
    base = dict(name="main", base_url="https://example.test/v1",
                vision_model="vl-1")
    base.update(kwargs)
    return models.Provider(**base)


class ProviderKeyTest(unittest.TestCase):
    def test_env_wins_over_file(self):
        provider = _provider(api_key_env="CUTWRIGHT_TEST_KEY", api_key="sk-file")
        with mock.patch.dict(os.environ, {"CUTWRIGHT_TEST_KEY": "sk-env"}, clear=False):
            self.assertEqual(provider.key(), "sk-env")
            self.assertEqual(provider.key_source(), "env:CUTWRIGHT_TEST_KEY")

    def test_file_key_used_when_env_missing(self):
        provider = _provider(api_key_env="CUTWRIGHT_TEST_MISSING", api_key="sk-file")
        env = {k: v for k, v in os.environ.items() if k != "CUTWRIGHT_TEST_MISSING"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(provider.key(), "sk-file")
            self.assertEqual(provider.key_source(), "file")

    def test_no_key_reports_empty_source(self):
        with mock.patch.dict(os.environ, {"CUTWRIGHT_TEST_NONE": ""}, clear=False):
            provider = _provider(api_key_env="CUTWRIGHT_TEST_NONE")
            self.assertEqual(provider.key(), "")
            self.assertEqual(provider.key_source(), "")

    def test_masked_hides_the_key_but_keeps_a_tail(self):
        provider = _provider(api_key="sk-1234567890abcd")
        masked = provider.masked()
        self.assertNotIn("sk-1234567890abcd", json.dumps(masked, ensure_ascii=False))
        self.assertEqual(masked["api_key"], "****abcd")
        self.assertTrue(masked["has_key"])


class ConfigTest(unittest.TestCase):
    def test_get_without_any_provider_says_what_to_run(self):
        with self.assertRaises(models.ModelsError) as caught:
            models.ModelsConfig().get()
        self.assertIn("models add", str(caught.exception))

    def test_get_by_unknown_name_says_what_exists(self):
        config = models.ModelsConfig(providers={"main": _provider()})
        with self.assertRaises(models.ModelsError) as caught:
            config.get("nope")
        self.assertIn("没有叫", str(caught.exception))
        self.assertIn("main", str(caught.exception))

    def test_single_provider_is_implicit_active(self):
        config = models.ModelsConfig(providers={"main": _provider()})
        self.assertEqual(config.get().name, "main")

    def test_multiple_without_active_refuses_to_guess(self):
        config = models.ModelsConfig(providers={
            "a": _provider(name="a"), "b": _provider(name="b")})
        with self.assertRaises(models.ModelsError) as caught:
            config.get()
        self.assertIn("active", str(caught.exception))

    def test_first_add_becomes_active(self):
        config = models.ModelsConfig()
        config.add(_provider(name="first"))
        self.assertEqual(config.active, "first")

    def test_add_requires_name_base_url_and_known_kind(self):
        config = models.ModelsConfig()
        with self.assertRaises(models.ModelsError):
            config.add(models.Provider(name="", base_url="x"))
        with self.assertRaises(models.ModelsError):
            config.add(models.Provider(name="a", base_url=""))
        with self.assertRaises(models.ModelsError) as caught:
            config.add(models.Provider(name="a", base_url="x", kind="anthropic"))
        self.assertIn("kind", str(caught.exception))

    def test_remove_moves_active_to_a_remaining_provider(self):
        config = models.ModelsConfig()
        config.add(_provider(name="a"), activate=True)
        config.add(_provider(name="b"))
        self.assertTrue(config.remove("a"))
        self.assertEqual(config.active, "b")
        self.assertFalse(config.remove("gone"))


class RoundTripTest(unittest.TestCase):
    def test_save_then_load_keeps_fields_and_active(self):
        config = models.ModelsConfig()
        config.add(_provider(api_key_env="K", note="国内中转"), activate=True)
        with tmpdir("models") as tmp:
            path = os.path.join(tmp, "models.json")
            models.save(config, path)
            loaded = models.load(path)
        self.assertEqual(loaded.active, "main")
        provider = loaded.get()
        self.assertEqual(provider.base_url, "https://example.test/v1")
        self.assertEqual(provider.vision_model, "vl-1")
        self.assertEqual(provider.note, "国内中转")

    def test_missing_file_is_an_empty_config_not_an_error(self):
        with tmpdir("models-missing") as tmp:
            config = models.load(os.path.join(tmp, "nope.json"))
        self.assertEqual(config.providers, {})
        self.assertEqual(config.active, "")

    def test_broken_file_says_which_file(self):
        with tmpdir("models-broken") as tmp:
            path = os.path.join(tmp, "models.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{ not json")
            with self.assertRaises(models.ModelsError) as caught:
                models.load(path)
        self.assertIn(path, str(caught.exception))

    def test_env_var_overrides_config_path(self):
        with tmpdir("models-env") as tmp:
            target = os.path.join(tmp, "custom.json")
            with mock.patch.dict(os.environ, {models.CONFIG_ENV: target}, clear=False):
                self.assertEqual(models.models_path(), os.path.abspath(target))

    def test_describe_sources_marks_active_and_key_state(self):
        config = models.ModelsConfig()
        config.add(_provider(api_key="sk-secret"), activate=True)
        lines = models.describe_sources(config)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("*"))
        self.assertIn("已配 key", lines[0])


if __name__ == "__main__":
    unittest.main()


class ConfigShapeTest(unittest.TestCase):
    """手写坏的 models.json 要给人话，不能抛 AttributeError."""

    def test_providers_as_list_is_explained(self):
        from cutwright import models
        with self.assertRaises(models.ModelsError) as caught:
            models.ModelsConfig.from_dict({"providers": [{"name": "a"}]})
        self.assertIn("providers 应该是对象", str(caught.exception))

    def test_top_level_list_is_explained(self):
        from cutwright import models
        with self.assertRaises(models.ModelsError) as caught:
            models.ModelsConfig.from_dict([{"name": "a"}])
        self.assertIn("顶层应该是对象", str(caught.exception))
