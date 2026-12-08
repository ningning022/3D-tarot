#!/usr/bin/env python3
"""Reproducible before/after performance benchmark for Akashic Tarot.

Measures:
  1. Backend API throughput (readings, consultation detail N+1, interpret health)
  2. Static HTTP serving (payload bytes w/ gzip, ETag 304 conditional hits)
  3. RAG index build (156 corpus entries, simulated HTTP RTT) & retrieval cache
  4. Agent pipeline TTFT (classify + retrieve overlap before first token)
  5. Frontend 3D + DOM frame-loop hot paths (via Node.js simulation)

Uses temporary SQLite databases and mocked network latency so results are
deterministic and never touch production data/tarot.sqlite3.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import consultation_service
import interpret_agent
import interpret_rag
import interpret_service
import server


def _seed_benchmark_db(db_path: Path) -> tuple[int, int]:
    """Create a realistic DB with 30 readings and 1 consultation having 15 interpretations."""
    server.DB_PATH = db_path
    server._INITIALIZED_DB_PATHS.clear()
    if hasattr(server, "close_thread_connections"):
        server.close_thread_connections()
    server.init_db()

    sample_cards = [
        {
            "slot": 1, "slotLabel": "过去", "cardId": 0,
            "zh": "愚者", "en": "The Fool", "imageFile": "RWS_Tarot_00_Fool.jpg", "isReversed": False,
        },
        {
            "slot": 2, "slotLabel": "现在", "cardId": 1,
            "zh": "魔术师", "en": "The Magician", "imageFile": "RWS_Tarot_01_Magician.jpg", "isReversed": True,
        },
        {
            "slot": 3, "slotLabel": "未来", "cardId": 19,
            "zh": "太阳", "en": "The Sun", "imageFile": "RWS_Tarot_19_Sun.jpg", "isReversed": False,
        },
    ]
    for i in range(30):
        server.create_reading({
            "kind": "spread",
            "templateKey": "three_timeline",
            "templateName": "三张牌 / Past Present Future",
            "spreadNumber": i + 1,
            "cards": sample_cards,
        })

    created = server.create_consultation({
        "language": "zh",
        "moduleType": "general_reading",
        "inputMode": "manual",
        "userQuery": "接下来三个月我的事业发展会遇到什么关键节点？",
        "userContext": "正在考虑从大厂跳槽到早期 AI 创业公司。",
        "templateKey": "three_timeline",
        "templateName": "三张牌 / Past Present Future",
        "cards": sample_cards,
    })
    cid = created["id"]
    rid = created["readingId"]

    with contextlib.closing(server.get_connection()) as conn:
        for i in range(15):
            iid = interpret_service.save_interpretation(
                conn,
                reading_id=rid,
                model="ollama:qwen2.5:7b",
                style="traditional",
                language="zh",
                content=f"这是第 {i + 1} 版测试塔罗解读内容，涵盖了愚者、魔术师与太阳的象征意涵。",
                prompt_hash=f"hash_{i}",
                duration_ms=1200,
                created_at=f"2026-12-07T10:{i:02d}:00+00:00",
                input_snapshot={"readingId": rid, "version": i},
                rag_snapshot={"status": "ready", "count": 3},
                trace_id=f"trace_{i}",
            )
            consultation_service.upsert_review(
                conn,
                interpretation_id=iid,
                payload={
                    "verdict": "accepted",
                    "rating": 5,
                    "issueTags": [],
                    "reviewNote": f"版本 {i + 1} 准确清晰",
                    "privacyConfirmed": True,
                },
                reviewed_at=f"2026-12-07T11:{i:02d}:00+00:00",
            )
    return cid, rid


def bench_backend_api(cid: int) -> dict:
    # 1. GET /api/readings?limit=20 (200 iterations)
    parsed_readings = urllib.parse.urlparse("/api/readings?limit=20")
    t0 = time.perf_counter()
    for _ in range(200):
        status, _, _ = server.handle_api_request("GET", parsed_readings)
        assert status == 200
    readings_ms = (time.perf_counter() - t0) * 1000

    # 2. GET /api/consultations/<cid> with 15 interpretations + reviews (200 iterations)
    parsed_consult = urllib.parse.urlparse(f"/api/consultations/{cid}")
    t0 = time.perf_counter()
    for _ in range(200):
        status, _, _ = server.handle_api_request("GET", parsed_consult)
        assert status == 200
    consult_ms = (time.perf_counter() - t0) * 1000

    # 3. GET /api/interpret/health (200 iterations, cached Ollama probe)
    parsed_health = urllib.parse.urlparse("/api/interpret/health")
    interpret_service.clear_health_cache()
    with mock.patch.object(
        interpret_service,
        "check_ollama_health",
        return_value={"status": "ready", "model": "qwen2.5:7b", "message": "ok"},
    ):
        t0 = time.perf_counter()
        for _ in range(200):
            status, _, _ = server.handle_api_request("GET", parsed_health)
            assert status == 200
        health_ms = (time.perf_counter() - t0) * 1000

    return {
        "readings_200_ms": round(readings_ms, 2),
        "consultation_detail_200_ms": round(consult_ms, 2),
        "interpret_health_200_ms": round(health_ms, 2),
    }


def bench_http_static() -> dict:
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.TarotRequestHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        # Measure gzip compression on js/consultation_flow.js (63KB text)
        conn.request("GET", "/js/consultation_flow.js", headers={"Accept-Encoding": "gzip"})
        r1 = conn.getresponse()
        body1 = r1.read()
        etag = r1.getheader("ETag")
        cache_ctrl = r1.getheader("Cache-Control")
        encoding = r1.getheader("Content-Encoding") or "identity"

        # Measure conditional 304 response if ETag is present
        status_304 = 0
        body_304_len = len(body1)
        if etag:
            conn.request(
                "GET",
                "/js/consultation_flow.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
            )
            r2 = conn.getresponse()
            body2 = r2.read()
            status_304 = r2.status
            body_304_len = len(body2)

        # Measure image cache headers
        conn.request("GET", "/image2/00.jpg")
        r3 = conn.getresponse()
        r3.read()
        img_cache = r3.getheader("Cache-Control")
        conn.close()

        return {
            "js_wire_bytes": len(body1),
            "js_content_encoding": encoding,
            "js_cache_control": cache_ctrl,
            "js_etag_present": bool(etag),
            "js_conditional_status": status_304,
            "js_conditional_bytes": body_304_len,
            "img_cache_control": img_cache,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()


def bench_rag_and_agent(db_path: Path, rid: int) -> dict:
    """Benchmark RAG index build (simulated 5ms HTTP RTT per call), retrieval cache, and Agent TTFT."""
    corpus = interpret_rag.load_corpus()
    vec = [0.01 * ((i % 13) + 1) for i in range(interpret_rag.EMBED_DIM)]
    http_calls = {"embed": 0}

    def fake_urlopen(req, timeout=30):
        http_calls["embed"] += 1
        time.sleep(0.005)  # 5ms realistic local loopback RTT
        payload = json.loads(req.data.decode("utf-8"))
        inp = payload.get("input")
        if isinstance(inp, list):
            embs = [vec for _ in inp]
        else:
            embs = [vec]
        raw = json.dumps({"embeddings": embs}).encode("utf-8")

        class _Resp:
            def read(self):
                return raw
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        return _Resp()

    rag_db = db_path.parent / "rag_bench.sqlite3"
    with contextlib.closing(sqlite3.connect(rag_db)) as conn:
        interpret_rag.migrate(conn)
        with mock.patch.object(interpret_rag.urllib.request, "urlopen", side_effect=fake_urlopen):
            t0 = time.perf_counter()
            interpret_rag.build_index(conn, entries=corpus, force=True)
            build_ms = (time.perf_counter() - t0) * 1000
            build_http_calls = http_calls["embed"]

            # Repeated retrieval benchmark (100 calls with same question + cards)
            cards = [
                {"card_id": 0, "is_reversed": False},
                {"card_id": 1, "is_reversed": True},
                {"card_id": 19, "is_reversed": False},
            ]
            http_calls["embed"] = 0
            t0 = time.perf_counter()
            for _ in range(50):
                interpret_rag.retrieve_for_cards(
                    conn, cards=cards, question="事业发展方向如何？"
                )
            retrieve_50_ms = (time.perf_counter() - t0) * 1000
            retrieve_http_calls = http_calls["embed"]

    # Agent TTFT benchmark: classify=120ms, retrieve=80ms, first token=10ms
    def slow_classify(*args, **kwargs):
        time.sleep(0.12)
        step = interpret_agent.AgentStep(
            step="classify", model="qwen2.5:7b", duration_ms=120,
            input_summary="q", output={"topic": "career", "intent": "decision", "tone": "curious"},
            ok=True,
        )
        return step, {"topic": "career", "intent": "decision", "tone": "curious"}

    def slow_retrieve(*args, **kwargs):
        time.sleep(0.08)
        return [{"card_id": 0, "zh": "愚者", "en": "The Fool", "orientation": "upright", "imagery": "", "situations": {}, "keywords": [], "score": 0.9}], 80, "ready"

    def fast_stream(*args, **kwargs):
        time.sleep(0.01)
        yield "愚者牌"
        yield "提醒你保持开放心态。"

    def fast_critique(*args, **kwargs):
        out = {"score": 9, "issues": [], "needs_retry": False, "summary": "ok"}
        step = interpret_agent.AgentStep(
            step="critique", model="qwen2.5:7b", duration_ms=5,
            input_summary="a", output=out, ok=True,
        )
        return step, out

    with contextlib.closing(server.get_connection()) as conn:
        with (
            mock.patch.object(
                interpret_service,
                "resolve_strategy",
                return_value=interpret_service.StrategyResult("ollama", "qwen2.5:7b", "http://localhost:11434"),
            ),
            mock.patch.object(interpret_agent, "classify", side_effect=slow_classify),
            mock.patch.object(interpret_service, "_retrieve_chunks", side_effect=slow_retrieve),
            mock.patch.object(interpret_service, "stream_from_strategy", side_effect=fast_stream),
            mock.patch.object(interpret_agent, "critique", side_effect=fast_critique),
        ):
            t0 = time.perf_counter()
            ttft_ms = None
            for ev in interpret_service.interpret_reading_events(
                conn,
                reading_id=rid,
                cards=[{"card_id": 0, "zh": "愚者", "en": "The Fool", "is_reversed": False, "slot": 1, "slot_label": "现在"}],
                template_name="三张牌",
                question="我应该跳槽吗？",
                persist=False,
            ):
                if "chunk" in ev and ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000

    return {
        "rag_build_156_ms": round(build_ms, 2),
        "rag_build_http_calls": build_http_calls,
        "rag_retrieve_50_ms": round(retrieve_50_ms, 2),
        "rag_retrieve_50_http_calls": retrieve_http_calls,
        "agent_ttft_ms": round(ttft_ms or 0.0, 2),
    }


def bench_frontend_js() -> dict:
    """Run a lightweight Node.js instrumentation benchmark on carousel.js, ui.js, particles.js."""
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

let geomCount = 0;
let matCount = 0;
let texCount = 0;
let colorAllocCount = 0;
let vec3AllocCount = 0;
let innerHtmlWrites = 0;
let layoutReads = 0;
let styleLeftTopWrites = 0;
let styleTransformWrites = 0;

class Vector3 {
  constructor(x = 0, y = 0, z = 0) { vec3AllocCount++; this.x = x; this.y = y; this.z = z; }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
  setScalar(s) { this.x = s; this.y = s; this.z = s; return this; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
  lerp(v, a) { this.x += (v.x - this.x) * a; this.y += (v.y - this.y) * a; this.z += (v.z - this.z) * a; return this; }
  addScaledVector(v, s) { this.x += v.x * s; this.y += v.y * s; this.z += v.z * s; return this; }
  project() { return this; }
}
class Quaternion {}
class Color {
  constructor(c = 0) { colorAllocCount++; this.c = c; }
  setHex(c) { this.c = c; return this; }
  lerp() { return this; }
}
class BoxGeometry { constructor() { geomCount++; } dispose() {} }
class BufferGeometry {
  constructor() { this.attributes = {}; }
  setAttribute(k, v) { this.attributes[k] = v; }
  dispose() {}
}
class BufferAttribute {
  constructor(arr, itemSize) { this.array = arr; this.itemSize = itemSize; this.count = arr.length / itemSize; }
}
class MeshStandardMaterial {
  constructor(opts = {}) {
    matCount++;
    this.color = new Color(opts.color || 0xffffff);
    this.emissive = new Color(opts.emissive || 0x000000);
    this.map = opts.map || null;
  }
  dispose() {}
}
class PointsMaterial { constructor() { matCount++; this.opacity = 1; } dispose() {} }
class Group { constructor() { this.position = new Vector3(); this.children = []; } add(o) { this.children.push(o); } }
class Mesh {
  constructor(geo, mat) {
    this.geometry = geo; this.material = mat;
    this.position = new Vector3(); this.rotation = { x: 0, y: 0, z: 0 };
    this.scale = new Vector3(1, 1, 1); this.userData = {}; this.visible = true;
    this.uuid = 'u-' + Math.random().toString(36).slice(2);
  }
  getWorldPosition(t) { t.copy(this.position); return t; }
}
class Points {
  constructor(geo, mat) { this.geometry = geo; this.material = mat; this.userData = {}; }
}

function makeFakeElement() {
  let _html = '';
  const styleTarget = { left: '', top: '', opacity: '', display: '', transform: '' };
  const style = new Proxy(styleTarget, {
    set(obj, prop, val) {
      if (prop === 'left' || prop === 'top') styleLeftTopWrites++;
      if (prop === 'transform') styleTransformWrites++;
      obj[prop] = val;
      return true;
    }
  });
  return {
    style,
    dataset: {},
    className: '',
    get innerHTML() { return _html; },
    set innerHTML(v) { innerHtmlWrites++; _html = v; },
    get offsetWidth() { layoutReads++; return 180; },
    get offsetHeight() { layoutReads++; return 72; },
    parentNode: { removeChild() {} },
  };
}

const idleLabelEl = makeFakeElement();
const sandbox = {
  THREE: {
    Vector3, Quaternion, Color, BoxGeometry, BufferGeometry, BufferAttribute,
    MeshStandardMaterial, PointsMaterial, Group, Mesh, Points,
    AdditiveBlending: 2,
    MathUtils: { lerp: (a, b, t) => a + (b - a) * t },
  },
  window: { innerWidth: 1440, innerHeight: 900 },
  document: {
    documentElement: { dataset: { theme: 'dark' } },
    body: { appendChild() {} },
    getElementById(id) { return id === 'idle-card-label' ? idleLabelEl : null; },
    createElement() { return makeFakeElement(); },
  },
  scene: { add() {}, remove() {} },
  camera: {},
  idleCards: [],
  activeCards: [],
  particles: [],
  spreadState: 'IDLE',
  isIdleRotating: true,
  fanAngle: 0,
  carouselVelocity: -0.0035,
  idleHeldCard: null,
  idlePointedCard: null,
  handScreenPos: { x: 0, y: 0 },
  makeRoundedTexture(src) { texCount++; return { src, userData: { keepCached: true } }; },
  disposeObject() {},
  zhWithRoman(s) { return s; },
  Date, Math, Map, Set, Array, Object, String, Number, Float32Array, console, setTimeout: () => {},
};
sandbox.globalThis = sandbox;
const ctx = vm.createContext(sandbox);

for (const file of ['js/deck.js', 'js/deck_order.js', 'js/carousel.js', 'js/ui.js', 'js/particles.js']) {
  const code = fs.readFileSync(path.resolve(process.cwd(), file), 'utf8');
  vm.runInContext(code, ctx, { filename: file });
}

// Reset counters and measure createIdleFan()
geomCount = 0; matCount = 0; texCount = 0;
vm.runInContext('createIdleFan();', ctx);
const fanStats = { idle_geometries: geomCount, idle_materials: matCount, idle_tex_calls: texCount };

// Measure 1000 frames of updateIdleFan() with 3 pinched cards
sandbox.idleCards[0].mesh.userData.isPinched = true;
sandbox.idleCards[1].mesh.userData.isPinched = true;
sandbox.idleCards[2].mesh.userData.isPinched = true;
colorAllocCount = 0; vec3AllocCount = 0;
const tFan0 = process.hrtime.bigint();
vm.runInContext('for (let f = 0; f < 1000; f++) updateIdleFan();', ctx);
const fanLoopMs = Number(process.hrtime.bigint() - tFan0) / 1e6;
const fanLoopAllocs = { color_allocs_1000f: colorAllocCount, vec3_allocs_1000f: vec3AllocCount };

// Measure 1000 frames of syncCardLabels() with 5 face-up cards
const faceUp = sandbox.idleCards.slice(0, 5).map((c, idx) => {
  c.mesh.position.set(idx * 1.5 - 3, 0, 0);
  c.mesh.userData.isReversed = idx % 2 === 1;
  return c.mesh;
});
sandbox.__faceUp = faceUp;
innerHtmlWrites = 0; layoutReads = 0; styleLeftTopWrites = 0; styleTransformWrites = 0;
const tLbl0 = process.hrtime.bigint();
vm.runInContext('for (let f = 0; f < 1000; f++) syncCardLabels(__faceUp, 3.5);', ctx);
const labelLoopMs = Number(process.hrtime.bigint() - tLbl0) / 1e6;

// Measure particle burst + 60 frames of updateParticles()
vec3AllocCount = 0;
const tPart0 = process.hrtime.bigint();
vm.runInContext(`
  for (let b = 0; b < 5; b++) createAshEffect(new THREE.Vector3(b, 0, 0));
  for (let f = 0; f < 60; f++) updateParticles();
`, ctx);
const particleMs = Number(process.hrtime.bigint() - tPart0) / 1e6;
const particleVecAllocs = vec3AllocCount;

console.log(JSON.stringify({
  ...fanStats,
  ...fanLoopAllocs,
  fan_loop_1000f_ms: Number(fanLoopMs.toFixed(2)),
  label_loop_1000f_ms: Number(labelLoopMs.toFixed(2)),
  label_innerhtml_writes_1000f: innerHtmlWrites,
  label_layout_reflow_reads_1000f: layoutReads,
  label_left_top_writes_1000f: styleLeftTopWrites,
  label_transform_writes_1000f: styleTransformWrites,
  particles_5x60f_ms: Number(particleMs.toFixed(2)),
  particles_vec3_allocs: particleVecAllocs,
}));
"""
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout.strip())


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "bench.sqlite3"
        cid, rid = _seed_benchmark_db(db_path)
        results = {
            "backend_api": bench_backend_api(cid),
            "http_static": bench_http_static(),
            "rag_and_agent": bench_rag_and_agent(db_path, rid),
            "frontend_js": bench_frontend_js(),
        }
        if hasattr(server, "close_thread_connections"):
            server.close_thread_connections()
    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
