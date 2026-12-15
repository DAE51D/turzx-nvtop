import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from turzx_nvtop.render import (  # noqa: E402
    DIM,
    hex_to_lcd,
    llm_rows,
    llm_screen_message,
    tasks_of,
)


class FakeView:
    """The few attributes llm_rows reads; no config, images, or daemon needed."""

    def __init__(self, sample, live=True):
        self.sample = sample
        self.live = live


def card(pid, title, category="llm", engine="llama", color="#d8e34b", **over):
    """A schema-2 card; ``over`` replaces/extends the card groups (process, gpu, task...)."""
    task = {
        "category": category,
        "engine": engine,
        "title": title,
        "model": None,
        "backend": None,
        "port": None,
        "alias": None,
        "flags": {},
    }
    task.update(over.pop("task", {}))
    c = {
        "pid": pid,
        "process": {"name": "server", "rss_kb": None, "cpu_pct": None},
        "gpu": None,
        "task": task,
        "style": {"color": color},
    }
    c.update(over)
    return c


def llm_cards(cards, models=None):
    return {"schema": 2, "tasks": cards, "ollama_models": models or []}


class HexToLcd(unittest.TestCase):
    def test_bright_hex_is_left_alone(self):
        # A high-luminance hex has nothing to lift; it maps to itself.
        self.assertEqual(hex_to_lcd("#D8E34B"), (0xD8, 0xE3, 0x4B))

    def test_dark_hex_is_lifted_toward_the_panel_floor(self):
        out = hex_to_lcd("#0a1420")
        self.assertNotEqual(out, (0x0A, 0x14, 0x20))  # actually transformed
        for c in out:
            self.assertGreaterEqual(c, 0x3C)  # >= the 24% floor

    def test_null_and_junk_fall_back_to_dim(self):
        self.assertEqual(hex_to_lcd(None), DIM)
        self.assertEqual(hex_to_lcd(""), DIM)
        self.assertEqual(hex_to_lcd("not-a-color"), DIM)

    def test_short_and_long_forms_parse(self):
        self.assertEqual(hex_to_lcd("#fff"), (255, 255, 255))
        self.assertEqual(hex_to_lcd("ff8c42"), (255, 0x8C, 0x42))


class TasksOf(unittest.TestCase):
    def test_reads_the_top_level_tasks_array(self):
        cards = [card(1, "a"), card(2, "b")]
        self.assertEqual(len(tasks_of({"tasks": cards})), 2)

    def test_missing_tasks_is_empty(self):
        self.assertEqual(tasks_of({}), [])


class LlmRows(unittest.TestCase):
    def test_rows_come_from_tasks_preserving_daemon_order(self):
        # Daemon already sorted llm-first / vram-desc; the client must not re-sort.
        sample = llm_cards(
            [
                card(1, "llama.cpp [qwen4]"),
                card(2, "Ollama [qwen3]", engine="ollama", color="#e8c33a"),
                card(3, "Lemonade [lemond]", engine="lemonade"),
            ]
        )
        titles = [r[1] for r in llm_rows(FakeView(sample))]
        self.assertEqual(
            titles, ["llama.cpp [qwen4]", "Ollama [qwen3]", "Lemonade [lemond]"]
        )

    def test_gpu_category_cards_are_not_rows(self):
        sample = llm_cards(
            [
                card(1, "llama.cpp [qwen4]"),
                card(2, "comfyui", category="gpu", engine=None, color=None),
            ]
        )
        self.assertEqual(
            [r[1] for r in llm_rows(FakeView(sample))], ["llama.cpp [qwen4]"]
        )

    def test_title_is_verbatim_no_basename(self):
        # The daemon's title is the ENTIRE header; the client renders it
        # verbatim (the drawing code clips it to fit the LCD). No basename.
        title = "Other AI [/opt/models/deep/Q4-NVFP4.basalt]"
        sample = llm_cards([card(1, title)])
        (engine, name, _) = llm_rows(FakeView(sample))[0][:3]
        self.assertEqual(name, title)
        # the engine tag is still carried for the row's corner tag
        self.assertEqual(engine, "llama")

    def test_detail_bits_from_card_fields(self):
        sample = llm_cards(
            [
                card(
                    1,
                    "llama.cpp [qwen4]",
                    task={
                        "category": "llm",
                        "engine": "llama",
                        "title": "llama.cpp [qwen4]",
                        "model": None,
                        "backend": None,
                        "port": "8082",
                        "alias": None,
                        "flags": {"ctx-size": "262144", "parallel": "2"},
                    },
                    process={
                        "name": "llama-server",
                        "rss_kb": 3400000,
                        "cpu_pct": 12.0,
                    },
                )
            ]
        )
        (_, _, detail) = llm_rows(FakeView(sample))[0][:3]
        self.assertIn(":8082", detail)
        self.assertIn("RSS 3.2 GiB", detail)
        self.assertIn("ctx 262144", detail)
        self.assertIn("np 2", detail)
        self.assertIn("cpu 12%", detail)

    def test_npu_card_type_shows_npu_pct(self):
        sample = llm_cards(
            [
                card(
                    1,
                    "FastFlowLM",
                    engine="flm",
                    gpu={"pct": 84.0, "vram_kb": None, "types": ["npu"]},
                )
            ]
        )
        (_, _, detail) = llm_rows(FakeView(sample))[0][:3]
        self.assertIn("npu 84%", detail)

    def test_npu_pct_hidden_without_an_npu_card_type(self):
        sample = llm_cards(
            [
                card(
                    1,
                    "llama.cpp",
                    gpu={"pct": 84.0, "vram_kb": None, "types": ["compute"]},
                )
            ]
        )
        (_, _, detail) = llm_rows(FakeView(sample))[0][:3]
        self.assertNotIn("npu", detail)

    def test_ollama_models_render_from_the_top_level_list(self):
        sample = llm_cards(
            [card(1, "llama.cpp [qwen3]")],
            models=[
                {"name": "qwen3:14b", "size_vram": 2**30},
                {"name": "plain", "size": 2**29},
            ],
        )
        rows = llm_rows(FakeView(sample))
        ollama_rows = [r for r in rows if r[0] == "ollama"]
        self.assertEqual([r[1] for r in ollama_rows], ["qwen3:14b", "plain"])
        self.assertIn("loaded  1.0 GiB", ollama_rows[0][2])
        self.assertEqual(ollama_rows[1][2], "loaded  0.5 GiB")

    def test_empty_sample_renders_nothing(self):
        self.assertEqual(llm_rows(FakeView(llm_cards([]))), [])

    def test_rows_are_limited_to_the_six_lcd_rows(self):
        cards = [card(i, f"m{i}") for i in range(10)]
        self.assertEqual(len(llm_rows(FakeView(llm_cards(cards)))), 6)


class ScreenMessage(unittest.TestCase):
    def test_schema_2_renders_rows(self):
        sample = llm_cards([card(1, "llama.cpp")])
        self.assertIsNone(llm_screen_message(FakeView(sample)))

    def test_wrong_or_missing_schema_shows_upgrade_notice(self):
        for bad in (
            {},
            {"schema": 1, "tasks": [card(1, "x")]},
            {"schema": 3, "tasks": []},
        ):
            msg = llm_screen_message(FakeView(bad))
            self.assertIsNotNone(msg)
            self.assertIn("upgrade", msg.lower())

    def test_no_data_still_says_no_data(self):
        self.assertEqual(llm_screen_message(FakeView({}, live=False)), "no data")

    def test_schema_2_with_no_tasks_says_no_llms(self):
        self.assertEqual(
            llm_screen_message(FakeView(llm_cards([]))), "no LLM engines running"
        )

    def test_schema_2_with_only_gpu_tasks_says_no_llms(self):
        # A live schema-2 sample with only non-LLM tasks (e.g. ComfyUI) has no
        # displayable LLM rows; the notice must reflect the filtered result,
        # not treat the nonempty tasks list as "has data".
        sample = llm_cards(
            [card(2, "comfyui", category="gpu", engine=None, color=None)]
        )
        self.assertEqual(llm_screen_message(FakeView(sample)), "no LLM engines running")


class EngineColorsGone(unittest.TestCase):
    def test_no_engine_color_map_left(self):
        import turzx_nvtop.render as r

        self.assertFalse(hasattr(r, "ENGINE_COLORS"))


if __name__ == "__main__":
    unittest.main()
