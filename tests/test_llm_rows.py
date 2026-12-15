import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from turzx_nvtop.render import DIM, ENGINE_COLORS, llm_rows  # noqa: E402


class FakeView:
    """The few attributes llm_rows reads; no config, images, or daemon needed."""

    def __init__(self, llm, live=True, npu_ok=False):
        self.sample = {"llm": llm}
        self.live = live
        self.npu_ok = npu_ok


def engines_names(rows):
    return [(engine, name) for engine, name, _ in rows]


class LlmRows(unittest.TestCase):
    def test_lemonade_backend_and_gateway_rows_render(self):
        # The lemond gateway card has no model; its backend children carry a
        # backend name (loom, halogen, ...) instead of a model file.
        llm = {
            "llama": [],
            "ollama": [],
            "vllm": [],
            "sglang": [],
            "tgi": [],
            "flm": [],
            "lemonade": [
                {"pid": 10, "name": "lemond"},
                {"pid": 11, "name": "loom-server", "backend": "loom"},
            ],
            "other": [{"pid": 12, "model": "/opt/m/Q4-NVFP4.basalt"}],
            "ollama_models": [],
        }
        names = engines_names(llm_rows(FakeView(llm)))
        self.assertIn(("lemonade", "lemond"), names)
        self.assertIn(("lemonade", "loom"), names)
        # "other" rows are labeled with the model file's basename.
        self.assertIn(("other", "Q4-NVFP4.basalt"), names)

    def test_unknown_engine_key_renders_a_row_instead_of_being_skipped(self):
        llm = {"mystery-engine": [{"pid": 9, "name": "weird"}], "ollama_models": []}
        self.assertEqual(
            engines_names(llm_rows(FakeView(llm))), [("mystery-engine", "weird")]
        )

    def test_other_bucket_sorts_after_named_engines_and_ollama_models(self):
        llm = {
            "other": [{"pid": 1, "model": "a.gguf"}],
            "llama": [{"pid": 2, "alias": "m"}],
            "ollama_models": [{"name": "qwen", "size": 2**30}],
        }
        engines = [e for e, _, _ in llm_rows(FakeView(llm))]
        self.assertEqual(engines, ["llama", "ollama", "other"])

    def test_new_engine_keys_have_card_colors(self):
        self.assertEqual(ENGINE_COLORS["lemonade"], (0xD8, 0xE3, 0x4B))  # #d8e34b
        # "other" (and every unknown key) draws in DIM, the grey fallback.
        self.assertEqual(ENGINE_COLORS["other"], DIM)


if __name__ == "__main__":
    unittest.main()
