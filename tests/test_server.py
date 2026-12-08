import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse

import server
import consultation_service
import interpret_agent
import interpret_service


class TarotServerTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "tarot.sqlite3"
        server.DB_PATH = self.db_path
        server.init_db()

    def request_json(self, method, path, payload=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        return server.handle_api_request(method, urlparse(path), body)

    def manual_consultation_payload(self):
        return {
            "language": "zh",
            "moduleType": "general_reading",
            "inputMode": "manual",
            "userQuery": "我应该如何看待这次工作机会？",
            "userContext": "目前工作稳定，但成长空间有限。",
            "modulePayload": {},
            "spreadNumber": 1,
            "templateKey": "three_timeline",
            "templateName": "三张牌时间线",
            "cards": [
                {
                    "slot": 1,
                    "slotLabel": "过去",
                    "cardId": 9,
                    "zh": "隐者",
                    "en": "The Hermit",
                    "imageFile": "RWS_Tarot_09_Hermit.jpg",
                    "isReversed": False,
                },
                {
                    "slot": 2,
                    "slotLabel": "现在",
                    "cardId": 10,
                    "zh": "命运之轮",
                    "en": "Wheel of Fortune",
                    "imageFile": "RWS_Tarot_10_Wheel_of_Fortune.jpg",
                    "isReversed": False,
                },
                {
                    "slot": 3,
                    "slotLabel": "未来",
                    "cardId": 8,
                    "zh": "力量",
                    "en": "Strength",
                    "imageFile": "RWS_Tarot_08_Strength.jpg",
                    "isReversed": False,
                },
            ],
        }

    def choice_consultation_payload(self):
        payload = self.manual_consultation_payload()
        payload.update(
            {
                "moduleType": "choice_compare",
                "userQuery": "客户端伪造的问题应被忽略",
                "userContext": "",
                "modulePayload": {
                    "optionA": "留在当前岗位",
                    "optionB": "接受新的工作机会",
                    "decisionPriorities": "成长空间与生活平衡",
                },
                "templateKey": "choice_six",
                "templateName": "二选一 / Choice Comparison",
                "cards": [
                    {
                        "slot": slot,
                        "slotLabel": f"二选一位置 {slot}",
                        "cardId": slot - 1,
                        "zh": f"测试牌 {slot}",
                        "en": f"Test Card {slot}",
                        "imageFile": f"card-{slot}.jpg",
                        "isReversed": slot % 2 == 0,
                    }
                    for slot in range(1, 7)
                ],
            }
        )
        return payload

    def symbolic_message_payload(self):
        payload = self.manual_consultation_payload()
        payload.update(
            {
                "moduleType": "symbolic_message",
                "inputMode": "three_d",
                "userQuery": "客户端伪造的问题应被忽略",
                "userContext": "",
                "modulePayload": {
                    "relationshipContext": "暂时减少联系的朋友",
                    "focus": "我该如何理解现在的距离",
                },
                "templateKey": "symbolic_message_three",
                "templateName": "即时传讯 / Symbolic Message",
            }
        )
        return payload

    def test_health_reports_ready_database(self):
        status, headers, body = self.request_json("GET", "/api/health")

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(json.loads(body), {"ok": True, "database": "ready"})

    def test_lists_public_consultation_modules(self):
        status, _, body = self.request_json("GET", "/api/consultation-modules")

        modules = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(
            [module["moduleType"] for module in modules],
            ["general_reading", "choice_compare", "symbolic_message"],
        )
        for module in modules:
            self.assertNotIn("promptOverlay", module)
            self.assertNotIn("outputContract", module)
            self.assertNotIn("safetyRules", module)

    def test_interpretation_module_context_comes_from_saved_consultation(self):
        context = server.get_interpretation_module_context(
            {
                "moduleType": "symbolic_message",
                "modulePayload": {
                    "relationshipContext": "暂时减少联系的朋友",
                    "focus": "我该如何理解现在的距离",
                },
            }
        )

        self.assertEqual(context["prompt_version"], "symbolic-message-v1")
        self.assertIn("不是读取第三方真实内心", context["module_overlay"])
        self.assertEqual(
            context["module_payload"],
            {
                "relationshipContext": "暂时减少联系的朋友",
                "focus": "我该如何理解现在的距离",
            },
        )
        self.assertIn("mind_reading", context["module_safety_rules"])
        context["module_payload"]["focus"] = "修改副本"
        self.assertEqual(
            server.get_interpretation_module_context(
                {
                    "moduleType": "symbolic_message",
                    "modulePayload": {"focus": "原值"},
                }
            )["module_payload"]["focus"],
            "原值",
        )

    def test_create_choice_consultation_round_trip(self):
        payload = self.choice_consultation_payload()
        status, _, body = self.request_json("POST", "/api/consultations", payload)

        self.assertEqual(status, 201)
        created = json.loads(body)
        detail_status, _, detail_body = self.request_json(
            "GET", f"/api/consultations/{created['id']}"
        )
        detail = json.loads(detail_body)
        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["moduleType"], "choice_compare")
        self.assertEqual(detail["modulePayload"], payload["modulePayload"])
        self.assertIn("A「留在当前岗位」", detail["userQuery"])
        self.assertIn("B「接受新的工作机会」", detail["userQuery"])
        self.assertNotIn("客户端伪造", detail["userQuery"])
        self.assertEqual(detail["reading"]["templateKey"], "choice_six")
        self.assertEqual(len(detail["reading"]["cards"]), 6)

    def test_choice_consultation_validation_is_atomic(self):
        invalid_payloads = []
        missing_option = self.choice_consultation_payload()
        missing_option["modulePayload"].pop("optionA")
        invalid_payloads.append(missing_option)
        underfilled = self.choice_consultation_payload()
        underfilled["cards"] = underfilled["cards"][:3]
        invalid_payloads.append(underfilled)
        wrong_spread = self.choice_consultation_payload()
        wrong_spread["templateKey"] = "three_timeline"
        wrong_spread["templateName"] = "三张牌"
        invalid_payloads.append(wrong_spread)

        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                status, _, _ = self.request_json(
                    "POST", "/api/consultations", payload
                )
                self.assertEqual(status, 400)

        _, _, readings_body = self.request_json("GET", "/api/readings?limit=20")
        _, _, consultations_body = self.request_json(
            "GET", "/api/consultations?limit=20"
        )
        self.assertEqual(json.loads(readings_body), [])
        self.assertEqual(json.loads(consultations_body), [])

    def test_create_symbolic_message_three_d_round_trip(self):
        payload = self.symbolic_message_payload()
        status, _, body = self.request_json("POST", "/api/consultations", payload)

        self.assertEqual(status, 201)
        created = json.loads(body)
        _, _, detail_body = self.request_json(
            "GET", f"/api/consultations/{created['id']}"
        )
        detail = json.loads(detail_body)
        self.assertEqual(detail["moduleType"], "symbolic_message")
        self.assertEqual(detail["inputMode"], "three_d")
        self.assertIn("象征性反思", detail["userQuery"])
        self.assertIn("不读取或断言他人的真实想法", detail["userQuery"])
        self.assertEqual(
            detail["reading"]["templateKey"], "symbolic_message_three"
        )
        self.assertEqual(len(detail["reading"]["cards"]), 3)

    def test_reading_insert_list_and_detail_roundtrip(self):
        payload = {
            "spreadNumber": 7,
            "cards": [
                {
                    "slot": 1,
                    "cardId": 0,
                    "zh": "愚人",
                    "en": "The Fool",
                    "imageFile": "RWS_Tarot_00_Fool.jpg",
                    "isReversed": False,
                },
                {
                    "slot": 2,
                    "cardId": 10,
                    "zh": "命运之轮",
                    "en": "Wheel of Fortune",
                    "imageFile": "RWS_Tarot_10_Wheel_of_Fortune.jpg",
                    "isReversed": True,
                },
            ],
        }

        post_status, _, post_body = self.request_json("POST", "/api/readings", payload)
        created = json.loads(post_body)

        self.assertEqual(post_status, 201)
        self.assertEqual(created["id"], 1)
        self.assertIn("createdAt", created)

        list_status, _, list_body = self.request_json("GET", "/api/readings?limit=20")
        readings = json.loads(list_body)

        self.assertEqual(list_status, 200)
        self.assertEqual(readings[0]["id"], 1)
        self.assertEqual(readings[0]["spreadNumber"], 7)
        self.assertEqual([card["slot"] for card in readings[0]["cards"]], [1, 2])
        self.assertTrue(readings[0]["cards"][1]["isReversed"])

        detail_status, _, detail_body = self.request_json("GET", "/api/readings/1")
        detail = json.loads(detail_body)

        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["cards"][0]["zh"], "愚人")
        self.assertEqual(detail["cards"][1]["cardId"], 10)

    def test_database_indexes_are_created(self):
        conn = sqlite3.connect(self.db_path)
        try:
            reading_indexes = {
                row[1] for row in conn.execute("PRAGMA index_list(readings)")
            }
            card_indexes = {
                row[1] for row in conn.execute("PRAGMA index_list(reading_cards)")
            }
        finally:
            conn.close()

        self.assertIn("idx_readings_created_at", reading_indexes)
        self.assertIn("idx_reading_cards_reading_id_slot", card_indexes)
        self.assertIn("idx_reading_cards_card_id", card_indexes)

    def test_list_limit_100_and_detail_preserve_card_order(self):
        for idx in range(12):
            status, _, _ = self.request_json(
                "POST",
                "/api/readings",
                {
                    "spreadNumber": idx + 1,
                    "cards": [
                        {
                            "slot": 2,
                            "cardId": 10,
                            "zh": "命运之轮",
                            "en": "Wheel of Fortune",
                            "imageFile": "RWS_Tarot_10_Wheel_of_Fortune.jpg",
                            "isReversed": True,
                        },
                        {
                            "slot": 1,
                            "cardId": 0,
                            "zh": "愚人",
                            "en": "The Fool",
                            "imageFile": "RWS_Tarot_00_Fool.jpg",
                            "isReversed": False,
                        },
                    ],
                },
            )
            self.assertEqual(status, 201)

        list_status, _, list_body = self.request_json("GET", "/api/readings?limit=100")
        readings = json.loads(list_body)

        self.assertEqual(list_status, 200)
        self.assertEqual(len(readings), 12)
        self.assertEqual(readings[0]["spreadNumber"], 12)

        latest_id = readings[0]["id"]
        detail_status, _, detail_body = self.request_json("GET", f"/api/readings/{latest_id}")
        detail = json.loads(detail_body)

        self.assertEqual(detail_status, 200)
        self.assertEqual([card["slot"] for card in detail["cards"]], [1, 2])
        self.assertEqual([card["en"] for card in detail["cards"]], ["The Fool", "Wheel of Fortune"])

    def test_delete_readings_clears_records_and_resets_ids(self):
        payload = self.manual_consultation_payload()
        post_status, _, post_body = self.request_json(
            "POST", "/api/consultations", payload
        )
        created = json.loads(post_body)

        self.assertEqual(post_status, 201)
        self.assertEqual(created["id"], 1)
        self.assertEqual(created["readingId"], 1)

        conn = server.get_connection()
        try:
            interpretation_id = interpret_service.save_interpretation(
                conn,
                reading_id=created["readingId"],
                model="test-model",
                style="psychological",
                language="zh",
                content="这是一条用于验证级联清理的测试解读。",
                prompt_hash="delete-test",
                duration_ms=12,
                created_at="2026-07-11T00:00:00+00:00",
                trace_id="delete-trace",
            )
            consultation_service.upsert_review(
                conn,
                interpretation_id=interpretation_id,
                payload={
                    "verdict": "accepted",
                    "rating": 5,
                    "privacyConfirmed": True,
                },
                reviewed_at="2026-07-11T00:00:01+00:00",
            )
            interpret_agent.record_step(
                conn,
                reading_id=created["readingId"],
                trace_id="delete-trace",
                step_index=0,
                step=interpret_agent.AgentStep(
                    step="classify",
                    model="test-model",
                    duration_ms=3,
                    input_summary="测试清理",
                    output={"topic": "career"},
                    ok=True,
                ),
            )
        finally:
            conn.close()

        delete_status, _, delete_body = self.request_json("DELETE", "/api/readings")
        self.assertEqual(delete_status, 200)
        self.assertEqual(json.loads(delete_body), {"ok": True, "deleted": True})

        list_status, _, list_body = self.request_json("GET", "/api/readings?limit=100")
        self.assertEqual(list_status, 200)
        self.assertEqual(json.loads(list_body), [])

        detail_status, _, _ = self.request_json(
            "GET", f"/api/consultations/{created['id']}"
        )
        self.assertEqual(detail_status, 404)

        conn = sqlite3.connect(self.db_path)
        try:
            for table in (
                "readings",
                "reading_cards",
                "consultations",
                "interpretations",
                "interpretation_reviews",
                "agent_steps",
            ):
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                    0,
                    table,
                )
            sequence_names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_sequence WHERE name IN "
                    "('readings', 'reading_cards', 'consultations', "
                    "'interpretations', 'interpretation_reviews', 'agent_steps')"
                )
            }
        finally:
            conn.close()
        self.assertEqual(sequence_names, set())

        second_status, _, second_body = self.request_json(
            "POST", "/api/consultations", payload
        )
        second = json.loads(second_body)

        self.assertEqual(second_status, 201)
        self.assertEqual(second["id"], 1)
        self.assertEqual(second["readingId"], 1)

    def test_template_metadata_and_slot_label_roundtrip(self):
        payload = {
            "kind": "spread",
            "templateKey": "three_timeline",
            "templateName": "三张牌 / Past Present Future",
            "readingDate": "2026-04-25",
            "spreadNumber": 3,
            "cards": [
                {
                    "slot": 1,
                    "slotLabel": "过去 / Past",
                    "cardId": 0,
                    "zh": "愚人",
                    "en": "The Fool",
                    "imageFile": "RWS_Tarot_00_Fool.jpg",
                    "isReversed": False,
                }
            ],
        }

        post_status, _, post_body = self.request_json("POST", "/api/readings", payload)
        created = json.loads(post_body)
        self.assertEqual(post_status, 201)

        detail_status, _, detail_body = self.request_json("GET", f"/api/readings/{created['id']}")
        detail = json.loads(detail_body)

        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["kind"], "spread")
        self.assertEqual(detail["templateKey"], "three_timeline")
        self.assertEqual(detail["templateName"], "三张牌 / Past Present Future")
        self.assertEqual(detail["readingDate"], "2026-04-25")
        self.assertEqual(detail["cards"][0]["slotLabel"], "过去 / Past")

    def test_init_db_migrates_old_database_shape(self):
        self.db_path.unlink()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    spread_number INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE reading_cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reading_id INTEGER NOT NULL,
                    slot INTEGER NOT NULL,
                    card_id INTEGER NOT NULL,
                    zh TEXT NOT NULL,
                    en TEXT NOT NULL,
                    image_file TEXT NOT NULL,
                    is_reversed INTEGER NOT NULL CHECK (is_reversed IN (0, 1))
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

        server.init_db()

        conn = sqlite3.connect(self.db_path)
        try:
            reading_cols = {row[1] for row in conn.execute("PRAGMA table_info(readings)")}
            card_cols = {row[1] for row in conn.execute("PRAGMA table_info(reading_cards)")}
        finally:
            conn.close()

        self.assertIn("kind", reading_cols)
        self.assertIn("template_key", reading_cols)
        self.assertIn("template_name", reading_cols)
        self.assertIn("reading_date", reading_cols)
        self.assertIn("slot_label", card_cols)

    def test_daily_draw_is_unique_per_date(self):
        payload = {
            "readingDate": "2026-04-25",
            "card": {
                "slot": 1,
                "slotLabel": "今日牌 / Daily Card",
                "cardId": 0,
                "zh": "愚人",
                "en": "The Fool",
                "imageFile": "RWS_Tarot_00_Fool.jpg",
                "isReversed": True,
            },
        }

        first_status, _, first_body = self.request_json("POST", "/api/daily-draw", payload)
        second_status, _, second_body = self.request_json("POST", "/api/daily-draw", payload)

        first = json.loads(first_body)
        second = json.loads(second_body)

        self.assertEqual(first_status, 201)
        self.assertEqual(second_status, 200)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["cards"][0]["slotLabel"], "今日牌 / Daily Card")

        get_status, _, get_body = self.request_json("GET", "/api/daily-draw?date=2026-04-25")
        daily = json.loads(get_body)

        self.assertEqual(get_status, 200)
        self.assertEqual(daily["id"], first["id"])
        self.assertEqual(daily["kind"], "daily")
        self.assertEqual(daily["templateKey"], "daily_draw")


    def test_load_reading_for_interpret_preserves_card_id(self):
        """Regression guard: _load_reading_for_interpret used to drop the
        ``cardId`` field, which silently disabled RAG retrieval on the
        production path (eval runner builds cards independently, so eval
        results stayed clean while live traces showed retrieve.count=0).

        Surfaced via the agent-trace telemetry viewer; the fix is one
        line in server.py — this test pins it.
        """
        payload = {
            "spreadNumber": 3,
            "templateKey": "three_timeline",
            "templateName": "三张牌 / Past Present Future",
            "cards": [
                {"slot": 1, "slotLabel": "过去 / Past",
                 "cardId": 9, "zh": "隐士", "en": "The Hermit",
                 "imageFile": "RWS_Tarot_09_Hermit.jpg", "isReversed": False},
                {"slot": 2, "slotLabel": "现在 / Present",
                 "cardId": 21, "zh": "世界", "en": "The World",
                 "imageFile": "RWS_Tarot_21_The_World.jpg", "isReversed": True},
                {"slot": 3, "slotLabel": "未来 / Future",
                 "cardId": 13, "zh": "死神", "en": "Death",
                 "imageFile": "RWS_Tarot_13_Death.jpg", "isReversed": True},
            ],
        }
        self.request_json("POST", "/api/readings", payload)

        loaded = server._load_reading_for_interpret(1)
        self.assertIsNotNone(loaded)
        _template_name, cards = loaded
        self.assertEqual(len(cards), 3)
        # Every card MUST carry the card_id field that the RAG retriever
        # uses to look up canonical entries.
        for c, expected_id in zip(cards, [9, 21, 13]):
            self.assertIn("card_id", c, f"card_id missing on slot {c['slot']}")
            self.assertEqual(c["card_id"], expected_id)
        # Other fields the prompt builder needs survived the transform.
        self.assertEqual(cards[0]["zh"], "隐士")
        self.assertEqual(cards[1]["is_reversed"], True)

    def test_create_and_fetch_manual_consultation(self):
        status, _, body = self.request_json(
            "POST", "/api/consultations", self.manual_consultation_payload()
        )
        created = json.loads(body)
        self.assertEqual(status, 201)
        self.assertEqual(created["readingId"], 1)
        self.assertEqual(len(created["publicId"]), 32)

        get_status, _, get_body = self.request_json(
            "GET", f"/api/consultations/{created['id']}"
        )
        detail = json.loads(get_body)
        self.assertEqual(get_status, 200)
        self.assertEqual(
            detail["userQuery"], "我应该如何看待这次工作机会？"
        )
        self.assertEqual(
            [card["cardId"] for card in detail["reading"]["cards"]],
            [9, 10, 8],
        )

        list_status, _, list_body = self.request_json(
            "GET", "/api/consultations?limit=10"
        )
        items = json.loads(list_body)
        self.assertEqual(list_status, 200)
        self.assertEqual([item["id"] for item in items], [created["id"]])

    def test_create_three_d_consultation(self):
        payload = self.manual_consultation_payload().copy()
        payload["inputMode"] = "three_d"

        status, _, body = self.request_json(
            "POST", "/api/consultations", payload
        )

        created = json.loads(body)
        self.assertEqual(status, 201)
        self.assertEqual(created["inputMode"], "three_d")
        self.assertEqual(created["readingId"], 1)

    def test_rejects_daily_kind_as_unregistered_consultation_spread(self):
        payload = self.manual_consultation_payload().copy()
        payload["kind"] = "daily"
        payload.pop("templateKey")
        payload.pop("templateName")

        status, _, body = self.request_json(
            "POST", "/api/consultations", payload
        )

        self.assertEqual(status, 400)
        self.assertIn("Spread is not allowed", json.loads(body)["error"])
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM consultations"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_rejects_non_acquisition_consultation_input_modes(self):
        expected_error = (
            "POST /api/consultations requires manual or three_d inputMode"
        )
        for input_mode in ("eval", "synthetic"):
            with self.subTest(input_mode=input_mode):
                payload = self.manual_consultation_payload().copy()
                payload["inputMode"] = input_mode

                status, _, body = self.request_json(
                    "POST", "/api/consultations", payload
                )

                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["error"], expected_error)

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM consultations"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_plain_reading_does_not_create_consultation(self):
        payload = self.manual_consultation_payload().copy()
        payload.pop("userQuery")

        status, _, _ = self.request_json("POST", "/api/readings", payload)

        self.assertEqual(status, 201)
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM consultations"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_invalid_consultation_rolls_back_reading(self):
        payload = self.manual_consultation_payload()
        payload["userQuery"] = "短"
        status, _, _ = self.request_json("POST", "/api/consultations", payload)
        self.assertEqual(status, 400)
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM consultations").fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_put_interpretation_review(self):
        _, _, created_body = self.request_json(
            "POST", "/api/consultations", self.manual_consultation_payload()
        )
        created = json.loads(created_body)
        conn = server.get_connection()
        try:
            consultation = consultation_service.load_consultation(
                conn, created["id"]
            )
            input_snapshot = consultation_service.build_input_snapshot(
                consultation=consultation,
                reading_id=created["readingId"],
                template_name=self.manual_consultation_payload()["templateName"],
                cards=self.manual_consultation_payload()["cards"],
                style="traditional",
                language="zh",
            )
            interpretation_id = interpret_service.save_interpretation(
                conn,
                reading_id=created["readingId"],
                model="ollama:qwen2.5:7b",
                style="traditional",
                language="zh",
                content="模型原始回答",
                prompt_hash="hash",
                duration_ms=10,
                created_at="2026-07-10T00:00:00+00:00",
                input_snapshot=input_snapshot,
            )
        finally:
            conn.close()

        status, _, body = self.request_json(
            "PUT",
            f"/api/interpretations/{interpretation_id}/review",
            {
                "verdict": "accepted",
                "rating": 5,
                "issueTags": [],
                "privacyConfirmed": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["verdict"], "accepted")

        _, _, detail_body = self.request_json(
            "GET", f"/api/consultations/{created['id']}"
        )
        detail = json.loads(detail_body)
        self.assertEqual(
            [card["cardId"] for card in detail["reading"]["cards"]],
            [9, 10, 8],
        )
        self.assertEqual(
            detail["interpretations"][0]["input_snapshot"]["userQuery"],
            self.manual_consultation_payload()["userQuery"],
        )
        self.assertEqual(
            [
                card["cardId"]
                for card in detail["interpretations"][0]["input_snapshot"][
                    "cards"
                ]
            ],
            [9, 10, 8],
        )
        self.assertEqual(
            detail["interpretations"][0]["review"]["verdict"],
            "accepted",
        )
        self.assertTrue(
            detail["interpretations"][0]["review"]["privacyConfirmed"]
        )

    def test_static_path_allowlist_blocks_sensitive_files(self):
        for allowed in (
            "/Three.html",
            "/admin.html",
            "/telemetry.html",
            "/js/main.js",
            "/css/tokens.css",
            "/image2/00.jpg",
            "/assets/textures/velvet-table.png",
            "/docs/demo/akashic-tour-poster.jpg",
        ):
            with self.subTest(allowed=allowed):
                self.assertTrue(server.is_allowed_static_path(allowed))

        for blocked in (
            "/data/tarot.sqlite3",
            "/server.py",
            "/.git/HEAD",
            "/.env",
            "/output/doc/resume.pdf",
            "/tmp/pdfs/resume_page_1.png",
            "/js/../data/tarot.sqlite3",
            "/js/",
            "/css/..%2Fserver.py",
            "/tests/test_server.py",
        ):
            with self.subTest(blocked=blocked):
                self.assertFalse(server.is_allowed_static_path(blocked))

    def test_cors_origin_allows_localhost_only(self):
        for allowed in (
            "http://localhost:8080",
            "http://127.0.0.1:5173",
            "http://[::1]:3000",
            "https://localhost",
        ):
            with self.subTest(allowed=allowed):
                self.assertEqual(server.resolve_cors_origin(allowed), allowed)

        for blocked in (
            None,
            "",
            "null",
            "https://evil.example",
            "http://localhost.evil.example",
            "http://evil.example?http://localhost",
            "file://localhost",
        ):
            with self.subTest(blocked=blocked):
                self.assertIsNone(server.resolve_cors_origin(blocked))

    def test_sqlite_uses_wal_mode(self):
        conn = server.get_connection()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")

    def test_cli_args_default_and_port_override(self):
        parsed = server.parse_cli_args(["--port", "9090", "--host", "127.0.0.1"])
        self.assertEqual(parsed.port, 9090)
        self.assertEqual(parsed.host, "127.0.0.1")

    def test_http_server_routes_rag_build_and_enforces_security(self):
        import http.client
        import threading
        from unittest import mock

        class QuietHandler(server.TarotRequestHandler):
            def log_message(self, format, *args):
                pass

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        def req(method, path, headers=None, body=b""):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                return resp.status, dict(resp.getheaders()), resp.read()
            finally:
                conn.close()

        # Root redirects to /Three.html instead of exposing directory listing
        status, headers, _ = req("GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/Three.html")

        # Sensitive files and directories are blocked
        for blocked in ("/data/tarot.sqlite3", "/server.py", "/.git/HEAD", "/js/"):
            status, _, _ = req("GET", blocked)
            self.assertEqual(status, 404, f"{blocked} should be blocked")

        # Public page is served
        status, _, body = req("GET", "/Three.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Akashic Tarot", body)

        # CORS blocks untrusted external Origin and reflects localhost Origin
        status, headers, _ = req(
            "GET", "/api/health", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(status, 200)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

        status, headers, _ = req(
            "GET", "/api/health", headers={"Origin": "http://localhost:3000"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            headers.get("Access-Control-Allow-Origin"), "http://localhost:3000"
        )

        # POST /api/interpret/rag-build reaches handle_api_request instead of
        # being hijacked by the streaming reading_id handler
        fake_stats = {"corpus_sig": "abc", "model": "nomic-embed-text", "total": 156, "embedded": 0, "skipped": 156}
        with mock.patch.object(server, "interpret_rag_build", return_value=fake_stats):
            status, _, body = req(
                "POST",
                "/api/interpret/rag-build",
                headers={"Content-Length": "0"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), fake_stats)

    def test_http_static_gzip_etag_304_and_cache_control(self):
        import gzip
        import http.client
        import threading

        class QuietHandler(server.TarotRequestHandler):
            def log_message(self, format, *args):
                pass

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)

        # Static JS returns gzipped bytes + ETag + Cache-Control + Vary
        conn.request("GET", "/js/consultation_flow.js", headers={"Accept-Encoding": "gzip"})
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", resp.getheader("Vary") or "")
        self.assertIn("must-revalidate", resp.getheader("Cache-Control") or "")
        etag = resp.getheader("ETag")
        self.assertTrue(etag)
        raw_disk = (server.ROOT_DIR / "js" / "consultation_flow.js").read_bytes()
        self.assertLess(len(body), len(raw_disk) // 3)
        self.assertEqual(gzip.decompress(body), raw_disk)

        # Conditional If-None-Match returns 304 Not Modified with 0 bytes over the wire
        conn.request(
            "GET",
            "/js/consultation_flow.js",
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        resp_304 = conn.getresponse()
        body_304 = resp_304.read()
        self.assertEqual(resp_304.status, 304)
        self.assertEqual(body_304, b"")

        # Image asset gets long-lived Cache-Control and stays uncompressed
        conn.request("GET", "/image2/00.jpg", headers={"Accept-Encoding": "gzip"})
        resp_img = conn.getresponse()
        resp_img.read()
        self.assertEqual(resp_img.status, 200)
        self.assertIsNone(resp_img.getheader("Content-Encoding"))
        self.assertIn("max-age=86400", resp_img.getheader("Cache-Control") or "")

    def test_api_read_cache_invalidates_on_write_and_batch_loads_reviews(self):
        # Prime empty readings cache
        s1, _, b1 = self.request_json("GET", "/api/readings?limit=20")
        self.assertEqual(s1, 200)
        self.assertEqual(json.loads(b1), [])

        # Write via POST must invalidate read cache immediately
        status, _, body = self.request_json(
            "POST", "/api/consultations", self.manual_consultation_payload()
        )
        self.assertEqual(status, 201)
        created = json.loads(body)

        s2, _, b2 = self.request_json("GET", "/api/readings?limit=20")
        self.assertEqual(s2, 200)
        self.assertEqual(len(json.loads(b2)), 1)

        # Attach multiple interpretations + reviews via direct DB connection
        # and verify consultation detail batch-loads all reviews and reflects out-of-band writes.
        with server.closing(server.get_connection()) as conn:
            for idx in range(3):
                iid = interpret_service.save_interpretation(
                    conn,
                    reading_id=created["readingId"],
                    model="ollama:qwen2.5:7b",
                    style="traditional",
                    language="zh",
                    content=f"解读版本 {idx}",
                    prompt_hash=f"h{idx}",
                    duration_ms=100,
                    created_at=f"2026-12-08T10:0{idx}:00+00:00",
                )
                if idx != 1:
                    consultation_service.upsert_review(
                        conn,
                        interpretation_id=iid,
                        payload={
                            "verdict": "accepted",
                            "rating": 4 + (idx == 2),
                            "issueTags": [],
                            "reviewNote": f"note-{idx}",
                            "privacyConfirmed": True,
                        },
                        reviewed_at=f"2026-12-08T11:0{idx}:00+00:00",
                    )

        ds, _, db = self.request_json("GET", f"/api/consultations/{created['id']}")
        self.assertEqual(ds, 200)
        detail = json.loads(db)
        self.assertEqual(len(detail["interpretations"]), 3)
        by_content = {item["content"]: item["review"] for item in detail["interpretations"]}
        self.assertEqual(by_content["解读版本 0"]["reviewNote"], "note-0")
        self.assertIsNone(by_content["解读版本 1"])
        self.assertEqual(by_content["解读版本 2"]["reviewNote"], "note-2")


if __name__ == "__main__":
    unittest.main()
