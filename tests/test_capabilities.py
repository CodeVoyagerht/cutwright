"""能力档位的用例：三档怎么判、声明怎么存、查不到时说什么。

档位只由两件事决定：宿主声明自己能不能收图（``native_vision``），以及用户有没有
配一个可用的视觉模型。这里把这四种组合都走一遍，包括「都没声明」的那种。
"""
import json
import os
import unittest
from unittest import mock

from . import tmpdir
from cutwright import capabilities, models


def _config_with_vision(tmp, *, key="sk-secret"):
    config = models.ModelsConfig()
    config.add(models.Provider(
        name="main", base_url="https://example.test/v1",
        api_key=key, vision_model="vl-1"), activate=True)
    path = os.path.join(tmp, "models.json")
    models.save(config, path)
    return path


class TierTest(unittest.TestCase):
    def _resolve(self, tmp, *, native, models_path=None):
        return capabilities.resolve(
            model="test-model", native_vision=native,
            models_path=models_path or os.path.join(tmp, "absent.json"),
            state_path_override=os.path.join(tmp, "agent.json"))

    def test_native_vision_wins_over_external_provider(self):
        with tmpdir("cap-native") as tmp:
            config = _config_with_vision(tmp)
            cap = self._resolve(tmp, native=True, models_path=config)
        self.assertEqual(cap.tier, capabilities.TIER_NATIVE)
        self.assertEqual(cap.model, "test-model")

    def test_no_native_but_provider_means_proxy(self):
        with tmpdir("cap-proxy") as tmp:
            config = _config_with_vision(tmp)
            cap = self._resolve(tmp, native=False, models_path=config)
        self.assertEqual(cap.tier, capabilities.TIER_PROXY)
        self.assertEqual(cap.vision_provider, "main")
        self.assertEqual(cap.vision_model, "vl-1")

    def test_no_native_no_provider_means_blind(self):
        with tmpdir("cap-blind") as tmp:
            cap = self._resolve(tmp, native=False)
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)
        self.assertEqual(cap.vision_provider, "")

    def test_undeclared_and_unconfigured_is_blind_with_a_hint(self):
        with tmpdir("cap-undeclared") as tmp:
            cap = self._resolve(tmp, native=None)
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)
        self.assertTrue(any("还没声明" in note for note in cap.notes))

    def test_provider_without_key_is_not_usable(self):
        with tmpdir("cap-nokey") as tmp:
            config = _config_with_vision(tmp, key="")
            cap = self._resolve(tmp, native=False, models_path=config)
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)


class DeclareTest(unittest.TestCase):
    def test_declare_then_load_round_trips(self):
        with tmpdir("cap-declare") as tmp:
            path = os.path.join(tmp, "agent.json")
            capabilities.declare("deepseek-v4", True, note="本机", path=path)
            state = capabilities.load_state(path)
        self.assertEqual(state.model, "deepseek-v4")
        self.assertTrue(state.native_vision)
        self.assertEqual(state.note, "本机")
        self.assertTrue(state.declared_at)

    def test_declared_state_is_used_when_resolve_gets_no_argument(self):
        with tmpdir("cap-state") as tmp:
            path = os.path.join(tmp, "agent.json")
            capabilities.declare("host-model", False, path=path)
            cap = capabilities.resolve(models_path=os.path.join(tmp, "absent.json"),
                                       state_path_override=path)
        self.assertEqual(cap.model, "host-model")
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)

    def test_state_path_can_be_overridden_by_env(self):
        with tmpdir("cap-env") as tmp:
            target = os.path.join(tmp, "x", "agent.json")
            with mock.patch.dict(os.environ, {capabilities.STATE_ENV: target}, clear=False):
                self.assertEqual(capabilities.state_path(), os.path.abspath(target))

    def test_broken_state_file_does_not_crash(self):
        with tmpdir("cap-broken") as tmp:
            path = os.path.join(tmp, "agent.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{ bad json")
            state = capabilities.load_state(path)
        self.assertEqual(state.model, "")
        self.assertIn("读不了", state.note)

    def test_disagreement_between_argument_and_declaration_is_noted(self):
        with tmpdir("cap-mismatch") as tmp:
            path = os.path.join(tmp, "agent.json")
            capabilities.declare("host-model", True, path=path)
            cap = capabilities.resolve(native_vision=False,
                                       models_path=os.path.join(tmp, "absent.json"),
                                       state_path_override=path)
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)
        self.assertTrue(any("不一致" in note for note in cap.notes))


class EnvHintTest(unittest.TestCase):
    """宿主如果能直接报，就别逼用户写声明文件。"""

    def _resolve(self, tmp, env):
        with mock.patch.dict(os.environ, env, clear=False):
            return capabilities.resolve(
                models_path=os.path.join(tmp, "absent.json"),
                state_path_override=os.path.join(tmp, "agent.json"))

    def test_env_model_and_vision_are_enough(self):
        with tmpdir("cap-env-hint") as tmp:
            cap = self._resolve(tmp, {capabilities.ENV_MODEL: "env-model",
                                      capabilities.ENV_VISION: "native"})
        self.assertEqual(cap.tier, capabilities.TIER_NATIVE)
        self.assertEqual(cap.model, "env-model")
        self.assertTrue(any("环境变量" in note for note in cap.notes))

    def test_env_vision_none_is_blind_without_provider(self):
        with tmpdir("cap-env-none") as tmp:
            cap = self._resolve(tmp, {capabilities.ENV_VISION: "none"})
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)

    def test_declared_state_wins_over_env_hint(self):
        with tmpdir("cap-state-wins") as tmp:
            path = os.path.join(tmp, "agent.json")
            capabilities.declare("declared-model", True, path=path)
            with mock.patch.dict(os.environ, {capabilities.ENV_VISION: "none"}, clear=False):
                cap = capabilities.resolve(
                    models_path=os.path.join(tmp, "absent.json"),
                    state_path_override=path)
        self.assertEqual(cap.tier, capabilities.TIER_NATIVE)
        self.assertEqual(cap.model, "declared-model")

    def test_missing_key_names_the_variable(self):
        """配了视觉模型却缺 key 时，要说清缺哪个环境变量。

        实测踩过：只报「外部视觉 没配」，用户得自己去翻文档才想起是哪个变量没设。
        """
        with tmpdir("cap-missing-key") as tmp:
            models_path = os.path.join(tmp, "models.json")
            cfg = models.ModelsConfig()
            cfg.add(models.Provider(name="demo",
                                    base_url="https://api.example.com/v1",
                                    api_key_env="CUTWRIGHT_TEST_MISSING_KEY",
                                    vision_model="demo-vl"), activate=True)
            models.save(cfg, models_path)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CUTWRIGHT_TEST_MISSING_KEY", None)
                cap = capabilities.resolve(
                    models_path=models_path,
                    state_path_override=os.path.join(tmp, "agent.json"))
        self.assertEqual(cap.tier, capabilities.TIER_BLIND)
        joined = " ".join(cap.notes)
        self.assertIn("CUTWRIGHT_TEST_MISSING_KEY", joined)


class LocalToolsTest(unittest.TestCase):
    def test_four_local_capabilities_are_boolean(self):
        with tmpdir("cap-local") as tmp:
            cap = capabilities.resolve(models_path=os.path.join(tmp, "absent.json"),
                                       state_path_override=os.path.join(tmp, "a.json"))
        self.assertEqual(set(cap.local), {"ffmpeg", "ffprobe", "jianying", "resolve"})
        for value in cap.local.values():
            self.assertIsInstance(value, bool)


class AdviceTest(unittest.TestCase):
    def _cap(self, tmp, native):
        return capabilities.resolve(
            native_vision=native,
            models_path=(os.path.join(tmp, "models.json") if native is False
                         else os.path.join(tmp, "absent.json")),
            state_path_override=os.path.join(tmp, "agent.json"))

    def test_native_advice_tells_it_to_look_at_frames(self):
        with tmpdir("cap-adv-native") as tmp:
            advice = self._cap(tmp, True).advice()
        self.assertTrue(any("抽帧" in line for line in advice))

    def test_proxy_advice_points_at_the_vision_command(self):
        with tmpdir("cap-adv-proxy") as tmp:
            config = _config_with_vision(tmp)
            cap = capabilities.resolve(native_vision=False, models_path=config,
                                       state_path_override=os.path.join(tmp, "agent.json"))
        self.assertEqual(cap.tier, capabilities.TIER_PROXY)
        self.assertTrue(any("cutwright vision" in line for line in cap.advice()))

    def test_blind_advice_forbids_claiming_it_saw_anything(self):
        with tmpdir("cap-adv-blind") as tmp:
            advice = self._cap(tmp, False).advice()
        self.assertTrue(any("不要声称" in line for line in advice))

    def test_to_dict_carries_tier_label_and_advice(self):
        with tmpdir("cap-dict") as tmp:
            data = self._cap(tmp, True).to_dict()
        self.assertEqual(data["tier"], capabilities.TIER_NATIVE)
        self.assertTrue(data["label"])
        self.assertTrue(data["advice"])
        json.dumps(data, ensure_ascii=False)      # 必须可序列化


if __name__ == "__main__":
    unittest.main()


class LevelTest(unittest.TestCase):
    """语言/剪辑档位：没有硬信号，所以每条「不是 standard」都要留痕。"""

    def _resolve(self, tmp, **kwargs):
        return capabilities.resolve(
            models_path=os.path.join(tmp, "absent.json"),
            state_path_override=os.path.join(tmp, "agent.json"), **kwargs)

    def test_defaults_to_standard(self):
        with tmpdir("cap-level-default") as tmp:
            cap = self._resolve(tmp)
        self.assertEqual(cap.language, capabilities.LEVEL_STANDARD)
        self.assertEqual(cap.edit, capabilities.LEVEL_STANDARD)
        self.assertIn("language", cap.to_dict())

    def test_explicit_level_wins_and_is_noted(self):
        with tmpdir("cap-level-arg") as tmp:
            cap = self._resolve(tmp, level="strong")
        self.assertEqual(cap.edit, capabilities.LEVEL_STRONG)
        self.assertTrue(any("命令行" in note for note in cap.notes))

    def test_env_level_is_used_when_nothing_else(self):
        with tmpdir("cap-level-env") as tmp:
            with mock.patch.dict(os.environ, {capabilities.LEVEL_ENV: "basic"}, clear=False):
                cap = self._resolve(tmp)
        self.assertEqual(cap.language, capabilities.LEVEL_BASIC)
        self.assertTrue(any("环境变量" in note for note in cap.notes))

    def test_strong_model_name_is_guessed_but_said_out_loud(self):
        with tmpdir("cap-level-guess") as tmp:
            cap = self._resolve(tmp, model="gpt-5-mini")
        self.assertEqual(cap.language, capabilities.LEVEL_STRONG)
        self.assertTrue(any("粗筛" in note for note in cap.notes),
                        "猜出来的档位必须说明是猜的")

    def test_unknown_level_falls_back_to_standard(self):
        with tmpdir("cap-level-bogus") as tmp:
            cap = self._resolve(tmp, level="turbo")
        self.assertEqual(cap.language, capabilities.LEVEL_STANDARD)

    def test_declared_level_survives_round_trip(self):
        with tmpdir("cap-level-save") as tmp:
            path = os.path.join(tmp, "agent.json")
            capabilities.declare("m", True, level="basic", path=path)
            state = capabilities.load_state(path)
        self.assertEqual(state.level, capabilities.LEVEL_BASIC)
        self.assertEqual(state.to_dict()["level"], capabilities.LEVEL_BASIC)

    def test_level_advice_differs_by_tier(self):
        basic = capabilities.Capability(tier=capabilities.TIER_BLIND,
                                        language=capabilities.LEVEL_BASIC)
        strong = capabilities.Capability(tier=capabilities.TIER_BLIND,
                                         language=capabilities.LEVEL_STRONG)
        self.assertNotEqual(basic.level_advice(), strong.level_advice())
        self.assertTrue(any("默认参数" in line for line in basic.level_advice()))
        self.assertTrue(any("两趟" in line for line in strong.level_advice()))
