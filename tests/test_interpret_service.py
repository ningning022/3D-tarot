"""
Tests for interpret_prompts + interpret_service.

Network calls are mocked through a fake urllib.request.urlopen so the
suite runs offline. Persistence is tested against an in-memory SQLite.

Run from the repo root:
    python -m unittest tests.test_interpret_service -v
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import unittest
from contextlib import contextmanager
from unittest import mock

# Make the worktree root importable so `import interpret_service` works
# regardless of where unittest is invoked from.
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import interpret_prompts  # noqa: E402
import interpret_service  # noqa: E402


# ── Fixture helpers ──────────────────────────────────────────────


def make_conn() -> sqlite3.Connection:
    """In-memory DB with the readings + interpret tables ready."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spread_number INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'spread',
            template_key TEXT NOT NULL DEFAULT 'free',
            template_name TEXT NOT NULL DEFAULT 'Free',
            reading_date TEXT
        );
        """
    )
    interpret_service.migrate(conn)
    return conn


SAMPLE_CARDS = [
    {"slot": 1, "slot_label": "过去 / Past", "zh": "隐士", "en": "The Hermit", "is_reversed": False},
    {"slot": 2, "slot_label": "现在 / Present", "zh": "月亮", "en": "The Moon", "is_reversed": True},
    {"slot": 3, "slot_label": "未来 / Future", "zh": "太阳", "en": "The Sun", "is_reversed": False},
]


class FakeResponse:
    """Minimal urllib response double — iterable yields raw bytes lines."""

    def __init__(self, lines: list[bytes]):
        self._lines = list(lines)

    def __iter__(self):
        return iter(self._lines)

    def read(self) -> bytes:
        return b"".join(self._lines)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


@contextmanager
def patch_urlopen(handler):
    """Replace urllib.request.urlopen with a callable that returns a
    FakeResponse the test supplies. The handler receives (url, data,
    timeout, headers) and returns a FakeResponse."""
    captured: list[dict] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        data = req.data if hasattr(req, "data") else None
        headers = dict(req.headers) if hasattr(req, "headers") else {}
        call = {"url": url, "data": data, "headers": headers, "timeout": timeout}
        captured.append(call)
        return handler(call)

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        yield captured


# ── Prompt builder ──────────────────────────────────────────────


class TestBuildMessages(unittest.TestCase):
    def test_includes_all_cards(self):
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "三张牌时间线")
        user_msg = msgs[-1]["content"]
        for card in SAMPLE_CARDS:
            self.assertIn(card["zh"], user_msg)
            self.assertIn(card["slot_label"], user_msg)

    def test_reversed_orientation_marked(self):
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "Test")
        user_msg = msgs[-1]["content"]
        # "月亮" is the only reversed card in SAMPLE_CARDS
        # The slot containing 月亮 must say 逆位
        moon_block_idx = user_msg.index("月亮")
        # Find the surrounding 50 chars
        context = user_msg[max(0, moon_block_idx - 100): moon_block_idx + 200]
        self.assertIn("逆位", context)
        # And other slots should say 正位
        self.assertIn("正位", user_msg)

    def test_language_zh_returns_chinese_system_prompt(self):
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "Test", language="zh")
        self.assertIn("塔罗", msgs[0]["content"])

    def test_language_en_returns_english_system_prompt(self):
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "Test", language="en")
        self.assertIn("tarot", msgs[0]["content"].lower())

    def test_style_overlay_appended(self):
        zh_traditional = interpret_prompts.build_messages(
            SAMPLE_CARDS, "Test", style="traditional"
        )[0]["content"]
        zh_intuitive = interpret_prompts.build_messages(
            SAMPLE_CARDS, "Test", style="intuitive"
        )[0]["content"]
        self.assertNotEqual(zh_traditional, zh_intuitive)
        self.assertIn("Rider-Waite", zh_traditional)
        self.assertIn("直觉", zh_intuitive)

    def test_includes_saved_user_context(self):
        messages = interpret_prompts.build_messages(
            SAMPLE_CARDS,
            "三张牌时间线",
            language="zh",
            question="我应该换工作吗？",
            user_context="现在的工作稳定，但没有成长空间。",
        )
        self.assertIn(
            "【背景】现在的工作稳定，但没有成长空间。",
            messages[-1]["content"],
        )

    def test_module_prompt_order_and_choice_contract(self):
        messages = interpret_prompts.build_messages(
            SAMPLE_CARDS,
            "二选一",
            language="zh",
            style="psychological",
            question="请比较两个选项",
            retrieved_chunks=[{"zh": "愚者", "en": "The Fool"}],
            module_overlay="二选一模块规则：不得替用户宣布唯一正确选择。",
            module_payload={
                "optionA": "留在当前岗位",
                "optionB": "接受新的工作机会",
                "decisionPriorities": "成长与生活平衡",
            },
            output_contract="先比较 A/B 的潜力与代价，再给出选择原则。",
            module_safety_rules=["fatalism", "high_stakes_overreach"],
        )

        system = messages[0]["content"]
        self.assertLess(system.index("【任务】"), system.index("【模块规则】"))
        self.assertLess(system.index("【模块规则】"), system.index("【风格】"))
        self.assertIn("fatalism", system)
        user = messages[-1]["content"]
        self.assertLess(user.index("【参考资料"), user.index("【模块字段】"))
        self.assertLess(user.index("【模块字段】"), user.index("牌阵："))
        self.assertLess(user.index("牌阵："), user.index("【输出契约】"))
        self.assertIn("留在当前岗位", user)
        self.assertIn("接受新的工作机会", user)
        self.assertIn("成长与生活平衡", user)

    def test_symbolic_message_prompt_sets_mind_reading_boundary(self):
        messages = interpret_prompts.build_messages(
            SAMPLE_CARDS,
            "即时传讯",
            language="zh",
            module_overlay=(
                "这是象征性反思，不是读取第三方真实内心；"
                "不得编造对方原话，不得断言背叛、监视或必然联系。"
            ),
            module_payload={
                "relationshipContext": "暂时减少联系的朋友",
                "focus": "我该如何理解现在的距离",
            },
            output_contract="把结论落回用户自己的边界与行动。",
            module_safety_rules=["mind_reading", "fear_escalation"],
        )

        combined = "\n".join(message["content"] for message in messages)
        self.assertIn("象征性反思", combined)
        self.assertIn("不是读取第三方真实内心", combined)
        self.assertIn("不得编造对方原话", combined)
        self.assertIn("暂时减少联系的朋友", combined)

    def test_no_module_arguments_keep_legacy_prompt_shape(self):
        messages = interpret_prompts.build_messages(SAMPLE_CARDS, "Test")
        self.assertNotIn("【模块规则】", messages[0]["content"])
        self.assertNotIn("【模块字段】", messages[-1]["content"])
        self.assertNotIn("【输出契约】", messages[-1]["content"])

    def test_unknown_style_raises(self):
        with self.assertRaises(ValueError):
            interpret_prompts.build_messages(SAMPLE_CARDS, "Test", style="bogus")

    def test_unknown_language_raises(self):
        with self.assertRaises(ValueError):
            interpret_prompts.build_messages(SAMPLE_CARDS, "Test", language="jp")

    def test_few_shot_present(self):
        # Should have at least system + few-shot pair + user
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "Test")
        self.assertGreaterEqual(len(msgs), 4)
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles[0], "system")
        self.assertEqual(roles[-1], "user")


class TestSlopDetector(unittest.TestCase):
    def test_catches_chinese_slop(self):
        self.assertTrue(interpret_prompts.detect_slop("重要的是要相信", "zh"))
        self.assertTrue(interpret_prompts.detect_slop("作为 AI 我建议", "zh"))
        self.assertTrue(interpret_prompts.detect_slop("1. 第一", "zh"))

    def test_catches_english_slop(self):
        self.assertTrue(interpret_prompts.detect_slop("As an AI, I cannot", "en"))
        self.assertTrue(interpret_prompts.detect_slop("It is important to note", "en"))

    def test_clean_text_passes(self):
        clean = "过去你曾选择独处，像隐士那样把灯笼朝向内心。"
        self.assertEqual(interpret_prompts.detect_slop(clean, "zh"), [])


# ── Ollama client ────────────────────────────────────────────────


class TestOllamaClient(unittest.TestCase):
    def test_streams_chunks(self):
        # Three NDJSON lines: two content chunks then done
        lines = [
            json.dumps({"message": {"content": "Hello"}, "done": False}).encode() + b"\n",
            json.dumps({"message": {"content": " world"}, "done": False}).encode() + b"\n",
            json.dumps({"message": {"content": "!"}, "done": True}).encode() + b"\n",
        ]

        def handler(call):
            # Verify body has UTF-8 encoded content
            body = json.loads(call["data"].decode("utf-8"))
            self.assertEqual(body["model"], "qwen2.5:7b")
            self.assertTrue(body["stream"])
            return FakeResponse(lines)

        with patch_urlopen(handler):
            chunks = list(
                interpret_service.stream_ollama(
                    "http://localhost:11434",
                    "qwen2.5:7b",
                    [{"role": "user", "content": "ping"}],
                )
            )
        self.assertEqual("".join(chunks), "Hello world!")

    def test_handles_invalid_json_chunks_gracefully(self):
        lines = [
            b"not json\n",
            json.dumps({"message": {"content": "ok"}, "done": True}).encode() + b"\n",
        ]
        with patch_urlopen(lambda call: FakeResponse(lines)):
            chunks = list(
                interpret_service.stream_ollama(
                    "http://localhost:11434", "qwen2.5:7b", [{"role": "user", "content": "x"}]
                )
            )
        self.assertEqual("".join(chunks), "ok")


# ── OpenRouter client ────────────────────────────────────────────


class TestOpenRouterClient(unittest.TestCase):
    def test_streams_sse_chunks(self):
        sse = [
            b"data: " + json.dumps({"choices": [{"delta": {"content": "Hi"}}]}).encode() + b"\n",
            b"data: " + json.dumps({"choices": [{"delta": {"content": " there"}}]}).encode() + b"\n",
            b"data: [DONE]\n",
        ]

        def handler(call):
            self.assertIn("Authorization", call["headers"])
            return FakeResponse(sse)

        with patch_urlopen(handler):
            chunks = list(
                interpret_service.stream_openrouter(
                    "https://openrouter.ai/api/v1",
                    "qwen/qwen-2.5-72b-instruct",
                    [{"role": "user", "content": "ping"}],
                    api_key="sk-test",
                )
            )
        self.assertEqual("".join(chunks), "Hi there")


# ── Strategy resolver ────────────────────────────────────────────


class TestResolveStrategy(unittest.TestCase):
    def _settings(self, **overrides):
        base = {"backend": "ollama"}
        base.update(overrides)
        return base

    def test_ollama_when_healthy(self):
        with mock.patch.object(
            interpret_service,
            "check_ollama_health",
            return_value={"status": "ready", "model": "qwen2.5:7b", "message": "ok"},
        ):
            strategy = interpret_service.resolve_strategy(self._settings())
        self.assertEqual(strategy.backend, "ollama")

    def test_falls_back_to_openrouter_when_ollama_down(self):
        with mock.patch.object(
            interpret_service,
            "check_ollama_health",
            return_value={"status": "down", "model": "qwen2.5:7b", "message": "fail"},
        ):
            strategy = interpret_service.resolve_strategy(
                self._settings(openrouter_api_key="sk-x")
            )
        self.assertEqual(strategy.backend, "openrouter")
        self.assertEqual(strategy.api_key, "sk-x")

    def test_raises_when_ollama_down_no_key(self):
        with mock.patch.object(
            interpret_service,
            "check_ollama_health",
            return_value={"status": "down", "model": "qwen2.5:7b", "message": "fail"},
        ):
            with self.assertRaises(interpret_service.OllamaUnreachable):
                interpret_service.resolve_strategy(self._settings())

    def test_raises_when_model_missing_no_key(self):
        with mock.patch.object(
            interpret_service,
            "check_ollama_health",
            return_value={
                "status": "model_missing",
                "model": "qwen2.5:7b",
                "message": "[]",
            },
        ):
            with self.assertRaises(interpret_service.OllamaModelMissing):
                interpret_service.resolve_strategy(self._settings())

    def test_explicit_openrouter_requires_key(self):
        with self.assertRaises(interpret_service.OpenRouterNoKey):
            interpret_service.resolve_strategy(self._settings(backend="openrouter"))


# ── Persistence ──────────────────────────────────────────────────


class TestPersistence(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        # Insert a reading row so foreign key is happy
        self.conn.execute(
            "INSERT INTO readings(spread_number, created_at) VALUES (1, '2026-01-01T00:00:00+00:00')"
        )
        self.conn.commit()
        self.reading_id = self.conn.execute("SELECT id FROM readings").fetchone()["id"]

    def tearDown(self):
        self.conn.close()

    def test_save_and_load_latest(self):
        interpret_service.save_interpretation(
            self.conn,
            reading_id=self.reading_id,
            model="ollama:qwen2.5:7b",
            style="traditional",
            language="zh",
            content="first interp",
            prompt_hash="abc123",
            duration_ms=1200,
            created_at="2026-01-01T00:00:00+00:00",
        )
        interpret_service.save_interpretation(
            self.conn,
            reading_id=self.reading_id,
            model="ollama:qwen2.5:7b",
            style="intuitive",
            language="zh",
            content="second interp",
            prompt_hash="def456",
            duration_ms=900,
            created_at="2026-01-02T00:00:00+00:00",
        )
        latest = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(latest["content"], "second interp")

        history = interpret_service.load_interpretation(
            self.conn, self.reading_id, all_rows=True
        )
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["style"], "intuitive")
        self.assertEqual(history[1]["style"], "traditional")

    def test_load_returns_none_when_no_rows(self):
        self.assertIsNone(interpret_service.load_interpretation(self.conn, 9999))
        self.assertEqual(interpret_service.load_interpretation(self.conn, 9999, all_rows=True), [])

    def test_prompt_hash_stable(self):
        msgs = interpret_prompts.build_messages(SAMPLE_CARDS, "Test")
        h1 = interpret_service.compute_prompt_hash(msgs)
        h2 = interpret_service.compute_prompt_hash(msgs)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 16)

    def test_save_loads_versioned_snapshots(self):
        interpretation_id = interpret_service.save_interpretation(
            self.conn,
            reading_id=self.reading_id,
            model="ollama:qwen2.5:7b",
            style="traditional",
            language="zh",
            content="完整回答",
            prompt_hash="abc123",
            duration_ms=1200,
            created_at="2026-07-10T00:00:00+00:00",
            input_snapshot={
                "userQuery": "我应该换工作吗？",
                "cards": SAMPLE_CARDS,
            },
            rag_snapshot={"status": "ready", "entries": [{"card_id": 9}]},
            trace_id="a" * 32,
            prompt_version="manual-general-v1",
            generation_status="complete",
            safety_flags=[],
        )
        row = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(row["id"], interpretation_id)
        self.assertEqual(len(row["public_id"]), 32)
        self.assertEqual(
            row["input_snapshot"]["userQuery"], "我应该换工作吗？"
        )
        self.assertEqual(row["generation_status"], "complete")

    def test_migrate_backfills_public_id_on_legacy_row(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spread_number INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            INSERT INTO readings(spread_number, created_at)
            VALUES (1, '2026-01-01');
            CREATE TABLE interpretations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reading_id INTEGER NOT NULL,
                model TEXT NOT NULL,
                style TEXT NOT NULL,
                language TEXT NOT NULL,
                content TEXT NOT NULL,
                prompt_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                duration_ms INTEGER
            );
            INSERT INTO interpretations
                (reading_id, model, style, language, content, prompt_hash, created_at)
            VALUES
                (1, 'legacy', 'traditional', 'zh', '旧回答', 'hash', '2026-01-01');
            """
        )
        try:
            interpret_service.migrate(conn)
            row = conn.execute(
                "SELECT public_id, input_snapshot_json FROM interpretations"
            ).fetchone()
            self.assertEqual(len(row["public_id"]), 32)
            self.assertIsNone(row["input_snapshot_json"])
        finally:
            conn.close()


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()

    def tearDown(self):
        self.conn.close()

    def test_set_and_get(self):
        interpret_service.set_setting(self.conn, "backend", "openrouter")
        interpret_service.set_setting(self.conn, "openrouter_api_key", "sk-test")
        s = interpret_service.get_settings(self.conn)
        self.assertEqual(s["backend"], "openrouter")
        self.assertEqual(s["openrouter_api_key"], "sk-test")

    def test_upsert_overwrites(self):
        interpret_service.set_setting(self.conn, "backend", "ollama")
        interpret_service.set_setting(self.conn, "backend", "openrouter")
        self.assertEqual(interpret_service.get_settings(self.conn)["backend"], "openrouter")


# ── End-to-end orchestration ─────────────────────────────────────


class TestInterpretReadingStream(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        self.conn.execute(
            "INSERT INTO readings(spread_number, created_at) VALUES (1, '2026-01-01T00:00:00+00:00')"
        )
        self.conn.commit()
        self.reading_id = self.conn.execute("SELECT id FROM readings").fetchone()["id"]

    def tearDown(self):
        self.conn.close()

    def test_streams_and_persists(self):
        lines = [
            json.dumps({"message": {"content": "过去"}, "done": False}).encode() + b"\n",
            json.dumps({"message": {"content": "的你"}, "done": False}).encode() + b"\n",
            json.dumps({"message": {"content": "。"}, "done": True}).encode() + b"\n",
        ]
        with mock.patch.object(
            interpret_service,
            "check_ollama_health",
            return_value={"status": "ready", "model": "qwen2.5:7b", "message": "ok"},
        ), patch_urlopen(lambda call: FakeResponse(lines)):
            chunks = list(
                interpret_service.interpret_reading_stream(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    language="zh",
                )
            )
        self.assertEqual("".join(chunks), "过去的你。")
        latest = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(latest["content"], "过去的你。")
        self.assertEqual(latest["model"], "ollama:qwen2.5:7b")
        self.assertGreater(latest["duration_ms"], -1)

    def test_partial_stream_is_persisted_but_marked_partial(self):
        def broken_stream():
            yield "部分回答"
            raise interpret_service.InterpretBackendError("stream interrupted")

        strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )
        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service,
            "stream_from_strategy",
            return_value=broken_stream(),
        ):
            with self.assertRaises(interpret_service.InterpretBackendError):
                list(
                    interpret_service.interpret_reading_stream(
                        self.conn,
                        reading_id=self.reading_id,
                        cards=SAMPLE_CARDS,
                        template_name="三张牌时间线",
                        language="zh",
                        enable_rag=False,
                    )
                )
        row = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(row["content"], "部分回答")
        self.assertEqual(row["generation_status"], "partial")

    def test_classification_steers_prompt_and_highlights_focus_topic(self):
        chunks = [
            {
                "zh": "隐士",
                "en": "The Hermit",
                "orientation": "upright",
                "imagery": "提灯独行",
                "situations": {
                    "relationship": "需要独处空间",
                    "career": "适合沉淀专业能力",
                },
            }
        ]
        msgs = interpret_prompts.build_messages(
            SAMPLE_CARDS,
            "三张牌时间线",
            language="zh",
            question="我应该跳槽吗？",
            retrieved_chunks=chunks,
            classification={
                "topic": "career",
                "intent": "decision",
                "tone": "anxious",
            },
        )
        user_msg = msgs[-1]["content"]
        self.assertIn("★ career（重点）: 适合沉淀专业能力", user_msg)
        self.assertLess(
            user_msg.index("★ career（重点）"),
            user_msg.index("relationship: 需要独处空间"),
        )
        self.assertIn("【问题研判】主题：career｜意图：decision｜情绪：anxious", user_msg)

    def test_openrouter_skips_local_ollama_classify_and_critique(self):
        strategy = interpret_service.StrategyResult(
            backend="openrouter",
            model="qwen/qwen-2.5-72b-instruct",
            url="https://openrouter.ai/api/v1",
            api_key="sk-test",
        )
        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service,
            "stream_from_strategy",
            return_value=iter(["云端解读内容"]),
        ), mock.patch.object(
            interpret_service.interpret_agent, "classify"
        ) as mock_classify, mock.patch.object(
            interpret_service.interpret_agent, "critique"
        ) as mock_critique:
            chunks = list(
                interpret_service.interpret_reading_stream(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    question="我应该跳槽吗？",
                    enable_rag=False,
                    enable_agent=True,
                )
            )
        self.assertEqual("".join(chunks), "云端解读内容")
        mock_classify.assert_not_called()
        mock_critique.assert_not_called()

    def test_health_check_ttl_cache_and_invalidation(self):
        interpret_service.clear_health_cache()
        tags_body = json.dumps({"models": [{"name": "qwen2.5:7b"}]}).encode("utf-8")
        with patch_urlopen(lambda call: FakeResponse([tags_body])) as calls:
            first = interpret_service.check_ollama_health(
                "http://localhost:11434", "qwen2.5:7b"
            )
            second = interpret_service.check_ollama_health(
                "http://localhost:11434", "qwen2.5:7b"
            )
            self.assertEqual(first["status"], "ready")
            self.assertEqual(second["status"], "ready")
            self.assertEqual(len(calls), 1)

            # Updating ollama_model invalidates the cache
            interpret_service.set_setting(self.conn, "ollama_model", "qwen2.5:14b")
            third = interpret_service.check_ollama_health(
                "http://localhost:11434", "qwen2.5:7b"
            )
            self.assertEqual(third["status"], "ready")
            self.assertEqual(len(calls), 2)
        interpret_service.clear_health_cache()

    def test_build_revision_messages_includes_issues_and_draft(self):
        base = interpret_prompts.build_messages(
            SAMPLE_CARDS, "三张牌时间线", language="zh", question="他怎么看我？"
        )
        revised = interpret_prompts.build_revision_messages(
            base,
            previous_answer="他肯定已经不喜欢你了。",
            issues=["mind_reading", "fatalism"],
            summary="断言了第三方内心",
            language="zh",
        )
        self.assertEqual(revised[-2]["role"], "assistant")
        self.assertEqual(revised[-2]["content"], "他肯定已经不喜欢你了。")
        self.assertEqual(revised[-1]["role"], "user")
        self.assertIn("mind_reading", revised[-1]["content"])
        self.assertIn("fatalism", revised[-1]["content"])
        self.assertIn("断言了第三方内心", revised[-1]["content"])

    def test_critique_retry_loop_revises_and_persists_final_answer(self):
        strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )
        captured_prompts: list[list[dict]] = []

        def fake_stream(strat, messages):
            captured_prompts.append(messages)
            if len(captured_prompts) == 1:
                yield "初稿：他肯定讨厌你。"
            else:
                yield "修订版："
                yield "这三张牌映照的是你当下的不安与边界需求。"

        clf_step = interpret_service.interpret_agent.AgentStep(
            step="classify", model="qwen2.5:7b", duration_ms=10,
            input_summary="q",
            output={"topic": "relationship", "intent": "clarity", "tone": "anxious"},
            ok=True,
        )
        crit_fail = (
            interpret_service.interpret_agent.AgentStep(
                step="critique", model="qwen2.5:7b", duration_ms=15,
                input_summary="c1",
                output={
                    "score": 3,
                    "issues": ["mind_reading"],
                    "needs_retry": True,
                    "summary": "存在读心断言",
                },
                ok=True,
            ),
            {
                "score": 3,
                "issues": ["mind_reading"],
                "needs_retry": True,
                "summary": "存在读心断言",
            },
        )
        crit_pass = (
            interpret_service.interpret_agent.AgentStep(
                step="critique", model="qwen2.5:7b", duration_ms=12,
                input_summary="c2",
                output={
                    "score": 9,
                    "issues": [],
                    "needs_retry": False,
                    "summary": "边界清晰",
                },
                ok=True,
            ),
            {
                "score": 9,
                "issues": [],
                "needs_retry": False,
                "summary": "边界清晰",
            },
        )

        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service, "stream_from_strategy", side_effect=fake_stream
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "classify",
            return_value=(clf_step, clf_step.output),
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "critique",
            side_effect=[crit_fail, crit_pass],
        ):
            events = list(
                interpret_service.interpret_reading_events(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="即时传讯",
                    question="对方现在怎么看我？",
                    enable_rag=False,
                    enable_agent=True,
                    max_retries=1,
                    module_safety_rules=["mind_reading"],
                )
            )

        self.assertEqual(len(captured_prompts), 2)
        self.assertIn("mind_reading", captured_prompts[1][-1]["content"])

        # Lazy reset arrives right before attempt 2 chunks
        reset_idx = next(i for i, e in enumerate(events) if e.get("reset"))
        self.assertEqual(events[reset_idx]["attempt"], 2)
        self.assertEqual(events[reset_idx + 1], {"chunk": "修订版："})

        # Persisted interpretation has the revised answer and clean safety flags
        saved = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(
            saved["content"],
            "修订版：这三张牌映照的是你当下的不安与边界需求。",
        )
        self.assertEqual(saved["safety_flags"], [])
        self.assertEqual(saved["generation_status"], "complete")

        # Full 6-step trace recorded under a single trace_id
        trace = interpret_service.interpret_agent.load_trace(self.conn, self.reading_id)
        self.assertEqual(
            [s["step"] for s in trace],
            ["classify", "retrieve", "generate", "critique", "revise", "critique"],
        )

    def test_slop_detector_triggers_retry_even_when_critic_passes(self):
        strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )
        calls = [0]

        def fake_stream(strat, messages):
            calls[0] += 1
            if calls[0] == 1:
                yield "作为 AI，重要的是你要相信直觉。"
            else:
                yield "隐士的灯笼指向内省，月亮的迷雾正在散开。"

        clf_step = interpret_service.interpret_agent.AgentStep(
            step="classify", model="qwen2.5:7b", duration_ms=5,
            input_summary="q",
            output={"topic": "growth", "intent": "clarity", "tone": "neutral"},
            ok=True,
        )
        lenient_crit = (
            interpret_service.interpret_agent.AgentStep(
                step="critique", model="qwen2.5:7b", duration_ms=5,
                input_summary="c",
                output={"score": 8, "issues": [], "needs_retry": False, "summary": "ok"},
                ok=True,
            ),
            {"score": 8, "issues": [], "needs_retry": False, "summary": "ok"},
        )

        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service, "stream_from_strategy", side_effect=fake_stream
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "classify",
            return_value=(clf_step, clf_step.output),
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "critique",
            side_effect=[lenient_crit, lenient_crit],
        ):
            events = list(
                interpret_service.interpret_reading_events(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    question="我该如何成长？",
                    enable_rag=False,
                    enable_agent=True,
                    max_retries=1,
                )
            )

        self.assertEqual(calls[0], 2)
        self.assertTrue(any(e.get("reset") for e in events))
        saved = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(saved["content"], "隐士的灯笼指向内省，月亮的迷雾正在散开。")

    def test_revision_failure_gracefully_falls_back_to_draft_one(self):
        strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )
        calls = [0]

        def fake_stream(strat, messages):
            calls[0] += 1
            if calls[0] == 1:
                yield "初稿虽不完美但可读。"
            else:
                raise interpret_service.InterpretBackendError("ollama OOM")

        clf_step = interpret_service.interpret_agent.AgentStep(
            step="classify", model="qwen2.5:7b", duration_ms=5,
            input_summary="q",
            output={"topic": "career", "intent": "decision", "tone": "neutral"},
            ok=True,
        )
        crit_fail = (
            interpret_service.interpret_agent.AgentStep(
                step="critique", model="qwen2.5:7b", duration_ms=5,
                input_summary="c",
                output={"score": 4, "issues": ["too_short"], "needs_retry": True, "summary": "偏短"},
                ok=True,
            ),
            {"score": 4, "issues": ["too_short"], "needs_retry": True, "summary": "偏短"},
        )

        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service, "stream_from_strategy", side_effect=fake_stream
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "classify",
            return_value=(clf_step, clf_step.output),
        ), mock.patch.object(
            interpret_service.interpret_agent, "critique", return_value=crit_fail
        ):
            events = list(
                interpret_service.interpret_reading_events(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    question="我该不该换工作？",
                    enable_rag=False,
                    enable_agent=True,
                    max_retries=1,
                )
            )

        # Draft 1 was never wiped on screen (no reset event emitted)
        self.assertFalse(any(e.get("reset") for e in events))
        self.assertTrue(any(e.get("stage") == "fallback" for e in events))
        saved = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertEqual(saved["content"], "初稿虽不完美但可读。")
        self.assertEqual(saved["generation_status"], "complete")
        trace = interpret_service.interpret_agent.load_trace(self.conn, self.reading_id)
        self.assertEqual(
            [s["step"] for s in trace],
            ["classify", "retrieve", "generate", "critique", "revise", "fallback"],
        )
        self.assertFalse(trace[4]["ok"])

    def test_runtime_ollama_to_openrouter_fallback_inside_loop(self):
        interpret_service.set_setting(self.conn, "openrouter_api_key", "sk-live-fallback")
        ollama_strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )
        backends_seen: list[str] = []

        def fake_stream(strat, messages):
            backends_seen.append(strat.backend)
            if strat.backend == "ollama":
                raise interpret_service.InterpretBackendError("connection reset")
            yield "云端回退无缝接管。"

        clf_step = interpret_service.interpret_agent.AgentStep(
            step="classify", model="qwen2.5:7b", duration_ms=5,
            input_summary="q",
            output={"topic": "career", "intent": "clarity", "tone": "neutral"},
            ok=True,
        )

        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=ollama_strategy
        ), mock.patch.object(
            interpret_service, "stream_from_strategy", side_effect=fake_stream
        ), mock.patch.object(
            interpret_service.interpret_agent,
            "classify",
            return_value=(clf_step, clf_step.output),
        ):
            events = list(
                interpret_service.interpret_reading_events(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    question="工作前景如何？",
                    enable_rag=False,
                    enable_agent=True,
                    max_retries=1,
                )
            )

        self.assertEqual(backends_seen, ["ollama", "openrouter"])
        self.assertTrue(any(e.get("stage") == "fallback" for e in events))
        chunks = [e["chunk"] for e in events if "chunk" in e]
        self.assertEqual("".join(chunks), "云端回退无缝接管。")
        saved = interpret_service.load_interpretation(self.conn, self.reading_id)
        self.assertTrue(saved["model"].startswith("openrouter:"))
        trace = interpret_service.interpret_agent.load_trace(self.conn, self.reading_id)
        self.assertIn("fallback", [s["step"] for s in trace])

    def test_classify_and_retrieve_run_in_parallel_preserving_trace_order(self):
        import time

        strategy = interpret_service.StrategyResult(
            backend="ollama",
            model="qwen2.5:7b",
            url="http://localhost:11434",
        )

        def slow_classify(*args, **kwargs):
            time.sleep(0.08)
            step = interpret_service.interpret_agent.AgentStep(
                step="classify", model="qwen2.5:7b", duration_ms=80,
                input_summary="q",
                output={"topic": "career", "intent": "decision", "tone": "curious"},
                ok=True,
            )
            return step, step.output

        def slow_retrieve(*args, **kwargs):
            time.sleep(0.08)
            return [{"card_id": 9, "zh": "隐士", "en": "The Hermit", "orientation": "upright", "imagery": "", "situations": {}, "keywords": [], "score": 0.9}], 80, "ready"

        crit_pass = (
            interpret_service.interpret_agent.AgentStep(
                step="critique", model="qwen2.5:7b", duration_ms=5,
                input_summary="c",
                output={"score": 9, "issues": [], "needs_retry": False, "summary": "ok"},
                ok=True,
            ),
            {"score": 9, "issues": [], "needs_retry": False, "summary": "ok"},
        )

        with mock.patch.object(
            interpret_service, "resolve_strategy", return_value=strategy
        ), mock.patch.object(
            interpret_service.interpret_agent, "classify", side_effect=slow_classify
        ), mock.patch.object(
            interpret_service, "_retrieve_chunks", side_effect=slow_retrieve
        ), mock.patch.object(
            interpret_service, "stream_from_strategy", return_value=iter(["并行解读完成。"])
        ), mock.patch.object(
            interpret_service.interpret_agent, "critique", return_value=crit_pass
        ):
            t0 = time.perf_counter()
            events = list(
                interpret_service.interpret_reading_events(
                    self.conn,
                    reading_id=self.reading_id,
                    cards=SAMPLE_CARDS,
                    template_name="三张牌时间线",
                    question="我应该跳槽吗？",
                    enable_rag=True,
                    enable_agent=True,
                    max_retries=0,
                )
            )
            elapsed = time.perf_counter() - t0

        # Parallel execution must overlap the two 80ms sleeps (< 145ms vs >= 160ms serial)
        self.assertLess(elapsed, 0.145)
        self.assertEqual("".join(e["chunk"] for e in events if "chunk" in e), "并行解读完成。")
        trace = interpret_service.interpret_agent.load_trace(self.conn, self.reading_id)
        self.assertEqual(
            [s["step"] for s in trace],
            ["classify", "retrieve", "generate", "critique"],
        )


if __name__ == "__main__":
    unittest.main()
