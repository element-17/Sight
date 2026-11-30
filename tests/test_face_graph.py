"""
规范化社交图谱表、人脸特征向量存储、相似度比对与关系推理单元测试。

覆盖：
1. 老库 graphs.data_json 自动幂等回填迁移至 social_nodes / social_edges / graph_members。
2. save_graph / get_graph / delete_graph 双向同步与 face_same / co_appear 边自动回显。
3. 索引驱动 k-hop 邻居查询（双向/有向、环路安全、图谱隔离）。
4. 向量 L2 归一化编解码、异常输入拦截、不同 model_ver 隔离。
5. 主脸标定与语义区分：本人主脸一致 → face_same；合照同框 → co_appear。
6. 可插拔 FaceExtractor 注册、防盗链拉图提取与自动比对建边。
7. 全套 /api/face/* 与 /api/graph/neighbors REST 路由契约。
8. AI Agent 社交圈分析器对 face_same / co_appear 边的识别与加权。
"""
from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from app.agent.analyzers import analyze_social_network
from app.agent.graph_explorer import score_and_prune_candidates, seed_social_workspace
from app.data.store import DataStore
from app.routes import api as api_module
from app.services.face_service import (
    DetectedFace,
    ExtractorNotConfiguredError,
    FaceGraphService,
    decode_embedding,
    encode_embedding,
    register_face_extractor,
    unregister_face_extractor,
)


def _basis(dim: int, hot: dict[int, float]) -> list[float]:
    vec = [0.0] * dim
    for idx, val in hot.items():
        vec[idx] = float(val)
    return vec


class _FakeCachedMedia:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read_bytes(self) -> bytes:
        return self._payload


class _FakeExtractor:
    def __init__(self, model_ver: str, mapping: dict[bytes, list[DetectedFace]]):
        self.model_ver = model_ver
        self._mapping = mapping

    def extract_from_bytes(self, image_bytes: bytes) -> list[DetectedFace]:
        return list(self._mapping.get(image_bytes, []))


class NormalizedGraphStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "snapshots.db"

    def test_legacy_graphs_auto_backfill_is_idempotent(self):
        """老库仅含 graphs 表时，DataStore 初始化应自动幂等回填规范化表。"""
        legacy_graph = {
            "keyword": "Alice",
            "platforms": ["douyin", "bilibili"],
            "nodes": [
                {"id": "keyword", "platform": "keyword", "uid": "", "nickname": "Alice"},
                {
                    "id": "douyin:1001",
                    "platform": "douyin",
                    "uid": "1001",
                    "nickname": "AliceDY",
                    "fans": 250,
                },
                {
                    "id": "bilibili:2001",
                    "platform": "bilibili",
                    "uid": "2001",
                    "nickname": "AliceBili",
                    "fans": 120,
                },
            ],
            "edges": [
                {"source": "keyword", "target": "douyin:1001", "relation": "hit"},
                {"source": "douyin:1001", "target": "bilibili:2001", "relation": "same"},
            ],
        }
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            """
            CREATE TABLE graphs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                keyword TEXT DEFAULT '',
                node_count INTEGER DEFAULT 0,
                edge_count INTEGER DEFAULT 0,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO graphs (name, keyword, node_count, edge_count, data_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "LegacyAlice",
                "Alice",
                3,
                2,
                json.dumps(legacy_graph, ensure_ascii=False),
                "2026-09-01T10:00:00+08:00",
                "2026-09-01T10:00:00+08:00",
            ),
        )
        conn.commit()
        conn.close()

        store = DataStore(self.db_path)
        nodes = store.list_social_nodes()
        self.assertEqual({n["node_id"] for n in nodes}, {"douyin:1001", "bilibili:2001"})

        edges = store.get_social_edges()
        self.assertEqual(len(edges), 1)
        # 无向边 same 自动按字典序规范化: bilibili:2001 < douyin:1001
        self.assertEqual(edges[0]["source"], "bilibili:2001")
        self.assertEqual(edges[0]["target"], "douyin:1001")
        self.assertEqual(edges[0]["relation"], "same")

        # 重复初始化保持幂等
        store2 = DataStore(self.db_path)
        self.assertEqual(len(store2.list_social_nodes()), 2)
        self.assertEqual(len(store2.get_social_edges()), 1)

    def test_k_hop_neighbors_with_cycle_direction_and_graph_scope(self):
        """验证 k-hop 邻居查询在有环、多图交叉、有向/双向模式下均准确无重复。"""
        store = DataStore(self.db_path)
        g1 = store.save_graph(
            "G1",
            "A",
            {
                "keyword": "A",
                "platforms": ["douyin"],
                "nodes": [
                    {"id": "douyin:A", "platform": "douyin", "uid": "A", "nickname": "A"},
                    {"id": "douyin:B", "platform": "douyin", "uid": "B", "nickname": "B"},
                    {"id": "douyin:C", "platform": "douyin", "uid": "C", "nickname": "C"},
                    {"id": "douyin:D", "platform": "douyin", "uid": "D", "nickname": "D"},
                ],
                "edges": [
                    {"source": "douyin:A", "target": "douyin:B", "relation": "follows"},
                    {"source": "douyin:B", "target": "douyin:C", "relation": "follows"},
                    {"source": "douyin:C", "target": "douyin:D", "relation": "follows"},
                    {"source": "douyin:C", "target": "douyin:A", "relation": "follows"},  # 成环
                ],
            },
        )
        # 另一张图挂在 B 上的外图节点 Z
        store.save_graph(
            "G2",
            "B",
            {
                "keyword": "B",
                "platforms": ["douyin"],
                "nodes": [
                    {"id": "douyin:B", "platform": "douyin", "uid": "B", "nickname": "B"},
                    {"id": "douyin:Z", "platform": "douyin", "uid": "Z", "nickname": "Z"},
                ],
                "edges": [
                    {"source": "douyin:B", "target": "douyin:Z", "relation": "follows"},
                ],
            },
        )

        # 双向 1 跳：B (A->B) 与 C (C->A)
        hop1_both = store.get_k_hop_neighbors("douyin:A", max_hops=1, graph_id=g1)
        self.assertEqual(
            {item["node_id"]: item["hop"] for item in hop1_both},
            {"douyin:B": 1, "douyin:C": 1},
        )

        # 仅出边 2 跳（限定 G1）：B(1), C(2)，不含外图 Z
        hop2_out_g1 = store.get_k_hop_neighbors(
            "douyin:A", max_hops=2, direction="out", graph_id=g1
        )
        self.assertEqual(
            {item["node_id"]: item["hop"] for item in hop2_out_g1},
            {"douyin:B": 1, "douyin:C": 2},
        )

        # 不限图谱的出边 2 跳：应跨图找到 Z(2)
        hop2_out_global = store.get_k_hop_neighbors(
            "douyin:A", max_hops=2, direction="out"
        )
        self.assertEqual(
            {item["node_id"]: item["hop"] for item in hop2_out_global},
            {"douyin:B": 1, "douyin:C": 2, "douyin:Z": 2},
        )

    def test_delete_graph_cleans_members_but_keeps_face_assets(self):
        store = DataStore(self.db_path)
        gid = store.save_graph(
            "KeepAssets",
            "X",
            {
                "keyword": "X",
                "platforms": ["douyin"],
                "nodes": [
                    {"id": "douyin:X", "platform": "douyin", "uid": "X", "nickname": "X"},
                ],
                "edges": [],
            },
        )
        svc = FaceGraphService(store)
        svc.ingest_embeddings(
            [
                {
                    "node_id": "douyin:X",
                    "media_url": "https://img.example/x.jpg",
                    "embedding": _basis(8, {0: 3.0, 1: 4.0}),
                }
            ]
        )
        self.assertTrue(store.delete_graph(gid))
        self.assertEqual(store.get_graph_node_ids(gid), [])
        # 全局账号节点与人脸特征仍完整保留
        self.assertIsNotNone(store.get_social_node("douyin:X"))
        self.assertEqual(len(store.list_face_embeddings(node_id="douyin:X")), 1)


class FaceEmbeddingAndInferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.store = DataStore(Path(self.tmpdir.name) / "snapshots.db")
        self.svc = FaceGraphService(self.store)
        self.addCleanup(unregister_face_extractor)

    def test_encode_decode_l2_normalization_and_validation(self):
        blob, dim = encode_embedding([3.0, 4.0, 0.0, 0.0])
        self.assertEqual(dim, 4)
        self.assertEqual(len(blob), 16)
        vec = decode_embedding(blob, dim=4)
        norm = math.sqrt(sum(v * v for v in vec))
        self.assertAlmostEqual(norm, 1.0, places=5)
        self.assertAlmostEqual(vec[0], 0.6, places=5)
        self.assertAlmostEqual(vec[1], 0.8, places=5)

        for bad in ([], [0.0, 0.0], [1.0, float("nan")], [1.0, float("inf")]):
            with self.assertRaises(ValueError):
                encode_embedding(bad)

    def test_primary_face_clustering_and_same_vs_coappear_inference(self):
        """
        构造完整社交场景验证语义区分：
          - Alice (douyin:1) 有本人头像 + 与好友 Bob 的双人合照
          - AliceBili (bilibili:2) 是 Alice 的 B 站号，头像与 Alice 一致 → 应推导出 face_same
          - Bob (douyin:3) 是 Alice 的关注好友，头像命中 Alice 合照里的第二张脸 → 应推导出 co_appear
          - Stranger (douyin:4) 与所有人无关 → 不建边
          - OtherModel (douyin:5) 使用不同 model_ver 即使向量一致也不混比
        """
        gid = self.store.save_graph(
            "SocialCircle",
            "Alice",
            {
                "keyword": "Alice",
                "platforms": ["douyin", "bilibili"],
                "nodes": [
                    {"id": "keyword", "platform": "keyword", "uid": "", "nickname": "Alice"},
                    {"id": "douyin:1", "platform": "douyin", "uid": "1", "nickname": "Alice"},
                    {"id": "bilibili:2", "platform": "bilibili", "uid": "2", "nickname": "Ali_B"},
                    {"id": "douyin:3", "platform": "douyin", "uid": "3", "nickname": "Bob"},
                    {"id": "douyin:4", "platform": "douyin", "uid": "4", "nickname": "Stranger"},
                    {"id": "douyin:5", "platform": "douyin", "uid": "5", "nickname": "OtherModel"},
                ],
                "edges": [
                    {"source": "douyin:1", "target": "douyin:3", "relation": "follows"},
                    {"source": "douyin:3", "target": "bilibili:2", "relation": "follows"},  # B 是 A 的 2 跳
                    {"source": "douyin:1", "target": "douyin:4", "relation": "follows"},
                    {"source": "douyin:1", "target": "douyin:5", "relation": "follows"},
                ],
            },
        )

        v_alice = _basis(16, {0: 1.0, 1: 0.2})
        v_alice_alt = _basis(16, {0: 0.98, 1: 0.25})
        v_bob = _basis(16, {5: 1.0, 6: 0.15})
        v_bob_alt = _basis(16, {5: 0.96, 6: 0.22})
        v_stranger = _basis(16, {12: 1.0})

        self.svc.ingest_embeddings(
            [
                # Alice 头像（单人）
                {
                    "node_id": "douyin:1",
                    "media_url": "https://img/alice_avatar.jpg",
                    "media_type": "avatar",
                    "face_index": 0,
                    "face_count": 1,
                    "model_ver": "arcface:v1",
                    "embedding": v_alice,
                },
                # Alice 合照里的 Alice 自己（face_index=0）
                {
                    "node_id": "douyin:1",
                    "media_url": "https://img/alice_bob_group.jpg",
                    "media_type": "post",
                    "face_index": 0,
                    "face_count": 2,
                    "model_ver": "arcface:v1",
                    "embedding": v_alice_alt,
                },
                # Alice 合照里的好友 Bob（face_index=1）
                {
                    "node_id": "douyin:1",
                    "media_url": "https://img/alice_bob_group.jpg",
                    "media_type": "post",
                    "face_index": 1,
                    "face_count": 2,
                    "model_ver": "arcface:v1",
                    "embedding": v_bob,
                },
                # Alice 的 B 站号头像
                {
                    "node_id": "bilibili:2",
                    "media_url": "https://img/bili_avatar.jpg",
                    "media_type": "avatar",
                    "face_index": 0,
                    "face_count": 1,
                    "model_ver": "arcface:v1",
                    "embedding": v_alice_alt,
                },
                # Bob 的头像
                {
                    "node_id": "douyin:3",
                    "media_url": "https://img/bob_avatar.jpg",
                    "media_type": "avatar",
                    "face_index": 0,
                    "face_count": 1,
                    "model_ver": "arcface:v1",
                    "embedding": v_bob_alt,
                },
                # Stranger 的头像
                {
                    "node_id": "douyin:4",
                    "media_url": "https://img/stranger.jpg",
                    "media_type": "avatar",
                    "face_index": 0,
                    "face_count": 1,
                    "model_ver": "arcface:v1",
                    "embedding": v_stranger,
                },
                # 不同模型版本的相同向量，应被隔离
                {
                    "node_id": "douyin:5",
                    "media_url": "https://img/other_model.jpg",
                    "media_type": "avatar",
                    "face_index": 0,
                    "face_count": 1,
                    "model_ver": "other:v2",
                    "embedding": v_alice,
                },
            ]
        )

        # 验证 Alice 的主脸标定：本人头像与合照里的本人被标为 primary，合照里的 Bob 不是 primary
        alice_faces = self.store.list_face_embeddings(node_id="douyin:1")
        by_key = {(f["media_url"], f["face_index"]): f["is_primary"] for f in alice_faces}
        self.assertTrue(by_key[("https://img/alice_avatar.jpg", 0)])
        self.assertTrue(by_key[("https://img/alice_bob_group.jpg", 0)])
        self.assertFalse(by_key[("https://img/alice_bob_group.jpg", 1)])

        # 针对 Alice 执行 2 跳附近节点比对
        res = self.svc.match_node_faces("douyin:1", scope="neighbors", hops=2, graph_id=gid)
        discovered = {(e["source"], e["target"]): e for e in res["discovered_edges"]}
        self.assertEqual(len(discovered), 2)

        # Alice <-> AliceBili : face_same (2 跳)
        e_same = discovered[("bilibili:2", "douyin:1")]
        self.assertEqual(e_same["relation"], "face_same")
        self.assertGreater(e_same["confidence"], 0.95)
        self.assertEqual(e_same["evidence"]["hop"], 2)

        # Alice <-> Bob : co_appear (1 跳)
        e_co = discovered[("douyin:1", "douyin:3")]
        self.assertEqual(e_co["relation"], "co_appear")
        self.assertGreater(e_co["confidence"], 0.95)
        self.assertEqual(e_co["evidence"]["hop"], 1)

        # get_graph() 应自动把持久化后的 face_same 和 co_appear 边合并返回给前端
        loaded = self.store.get_graph(gid)
        rels = {(e["source"], e["target"], e["relation"]) for e in loaded["data"]["edges"]}
        self.assertIn(("bilibili:2", "douyin:1", "face_same"), rels)
        self.assertIn(("douyin:1", "douyin:3", "co_appear"), rels)

        # AI Agent 分析器与图探索评分也能识别这两种视觉强信号边
        ws = seed_social_workspace(
            target_accounts={"douyin": "1"},
            raw_payloads={},
            graph_data=loaded["data"],
        )
        scored = score_and_prune_candidates(ws, top_k=10)
        cand_by_id = {c["id"]: c for c in scored["priority_candidates"]}
        self.assertIn("bilibili:2", cand_by_id)
        self.assertIn("douyin:3", cand_by_id)
        self.assertTrue(any("面部" in r for r in cand_by_id["bilibili:2"]["reasons"]))
        self.assertTrue(any("合照同框" in r for r in cand_by_id["douyin:3"]["reasons"]))

        net = analyze_social_network(
            graph_data=loaded["data"],
            target_accounts={"douyin": "1"},
        )
        cross_rels = {e["relation"] for e in net["cross_platform_links"]}
        self.assertIn("face_same", cross_rels)
        self.assertIn("co_appear", cross_rels)

    def test_pluggable_extractor_flow(self):
        """验证可插拔 FaceExtractor 注册前后行为与自动拉图提脸+比对建边。"""
        with self.assertRaises(ExtractorNotConfiguredError):
            self.svc.extract_node_media("douyin:10")

        self.store.save_graph(
            "ExtractTest",
            "Target",
            {
                "keyword": "Target",
                "platforms": ["douyin", "xhs"],
                "nodes": [
                    {
                        "id": "douyin:10",
                        "platform": "douyin",
                        "uid": "10",
                        "nickname": "T1",
                        "avatarUrl": "https://img/t1.jpg",
                    },
                    {
                        "id": "xhs:20",
                        "platform": "xhs",
                        "uid": "20",
                        "nickname": "T2",
                        "avatarUrl": "https://img/t2.jpg",
                    },
                ],
                "edges": [
                    {"source": "douyin:10", "target": "xhs:20", "relation": "alike"},
                ],
            },
        )

        vec_same = _basis(8, {2: 1.0, 3: 0.1})
        self.svc.ingest_embeddings(
            [
                {
                    "node_id": "xhs:20",
                    "media_url": "https://img/t2.jpg",
                    "media_type": "avatar",
                    "model_ver": "fake:v1",
                    "embedding": vec_same,
                }
            ]
        )

        img_bytes = b"fake-jpeg-bytes-t1"
        extractor = _FakeExtractor(
            "fake:v1",
            {
                img_bytes: [
                    DetectedFace(
                        embedding=vec_same,
                        bbox=[10, 10, 90, 90],
                        det_score=0.99,
                        quality_score=0.95,
                        face_index=0,
                        face_count=1,
                    )
                ]
            },
        )
        register_face_extractor(extractor)

        with patch(
            "app.services.media_fetcher.download_media",
            return_value=_FakeCachedMedia(img_bytes),
        ):
            out = self.svc.extract_node_media(
                "douyin:10",
                auto_match=True,
                match_kwargs={"scope": "neighbors", "hops": 1},
            )

        self.assertEqual(out["processed_media"], 1)
        self.assertEqual(out["extracted_faces"], 1)
        self.assertEqual(len(out["match_result"]["discovered_edges"]), 1)
        self.assertEqual(out["match_result"]["discovered_edges"][0]["relation"], "face_same")


class FaceRoutesContractTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.store = DataStore(Path(self.tmpdir.name) / "snapshots.db")
        self.store_patch = patch.object(api_module, "_store", self.store)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.addCleanup(unregister_face_extractor)

        app = Flask(__name__)
        app.register_blueprint(api_module.bp)
        self.client = app.test_client()

    def test_rest_api_end_to_end(self):
        gid = self.store.save_graph(
            "ApiGraph",
            "Demo",
            {
                "keyword": "Demo",
                "platforms": ["douyin", "weibo"],
                "nodes": [
                    {"id": "douyin:u1", "platform": "douyin", "uid": "u1", "nickname": "U1"},
                    {"id": "weibo:u2", "platform": "weibo", "uid": "u2", "nickname": "U2"},
                ],
                "edges": [
                    {"source": "douyin:u1", "target": "weibo:u2", "relation": "alike"},
                ],
            },
        )

        # 1. 状态查询
        r = self.client.get("/api/face/status")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["code"], 200)
        self.assertFalse(body["data"]["extractor_configured"])
        self.assertEqual(body["data"]["stats"]["social_nodes"], 2)

        # 2. k-hop 邻居查询
        r = self.client.get(f"/api/graph/neighbors?node_id=douyin:u1&hops=2&graph_id={gid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["data"]["count"], 1)
        self.assertEqual(r.get_json()["data"]["neighbors"][0]["node_id"], "weibo:u2")

        # 3. 批量写入人脸特征
        v = _basis(8, {0: 1.0, 4: 0.3})
        r = self.client.post(
            "/api/face/embeddings",
            json={
                "items": [
                    {
                        "node_id": "douyin:u1",
                        "media_url": "https://img/u1.jpg",
                        "media_type": "avatar",
                        "embedding": v,
                    },
                    {
                        "node_id": "weibo:u2",
                        "media_url": "https://img/u2.jpg",
                        "media_type": "avatar",
                        "embedding": v,
                    },
                ]
            },
        )
        self.assertEqual(r.status_code, 200)
        saved_faces = r.get_json()["data"]["faces"]
        self.assertEqual(len(saved_faces), 2)
        f1_id = saved_faces[0]["id"]

        # 4. 查询已存储人脸（含向量解码选项）
        r = self.client.get("/api/face/embeddings?node_id=douyin:u1&include_vector=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["data"]["faces"][0]["embedding"]), 8)

        # 5. 全图比对并建边
        r = self.client.post("/api/face/match/graph", json={"graph_id": gid})
        self.assertEqual(r.status_code, 200)
        edges = r.get_json()["data"]["discovered_edges"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["relation"], "face_same")

        # 6. 以脸搜人（按 face_id）
        r = self.client.post("/api/face/search", json={"face_id": f1_id, "graph_id": gid})
        self.assertEqual(r.status_code, 200)
        hits = r.get_json()["data"]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["node_id"], "weibo:u2")

        # 7. 未注册提取器时 /api/face/extract 返回 503
        r = self.client.post("/api/face/extract", json={"node_id": "douyin:u1"})
        self.assertEqual(r.status_code, 503)

        # 8. 删除单条人脸
        r = self.client.delete(f"/api/face/embeddings/{f1_id}")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["data"]["deleted"])

        # 9. 非法 crop_id 防路径穿越
        r = self.client.get("/api/face/crop/..secret")
        self.assertEqual(r.status_code, 404)

    def test_auto_scan_node_collects_works_extracts_and_links_neighbors(self):
        """验证一键全自动流水线：采作品 → 跳过大V → 提脸存人像 → 异步任务轮询 → 建 face_same/co_appear 边。"""
        import time

        gid = self.store.save_graph(
            "AutoScanGraph",
            "Alice",
            {
                "keyword": "Alice",
                "platforms": ["douyin", "bilibili"],
                "nodes": [
                    {
                        "id": "douyin:100",
                        "platform": "douyin",
                        "uid": "100",
                        "sec_uid": "MS4wLjAB_alice",
                        "nickname": "Alice",
                        "avatarUrl": "https://img/alice_av.jpg",
                        "fans": 120,
                    },
                    {
                        "id": "bilibili:200",
                        "platform": "bilibili",
                        "uid": "200",
                        "nickname": "AliceB",
                        "avatarUrl": "https://img/alice_b_av.jpg",
                        "fans": 80,
                    },
                    {
                        "id": "douyin:300",
                        "platform": "douyin",
                        "uid": "300",
                        "nickname": "FriendBob",
                        "avatarUrl": "https://img/bob_av.jpg",
                        "fans": 95,
                    },
                    {
                        "id": "douyin:999",
                        "platform": "douyin",
                        "uid": "999",
                        "nickname": "BigStar",
                        "avatarUrl": "https://img/star_av.jpg",
                        "fans": 500000,
                        "verified": True,
                    },
                ],
                "edges": [
                    {"source": "douyin:100", "target": "bilibili:200", "relation": "alike"},
                    {"source": "douyin:100", "target": "douyin:300", "relation": "follows"},
                    {"source": "douyin:100", "target": "douyin:999", "relation": "follows"},
                ],
            },
        )

        v_alice = _basis(16, {0: 1.0, 1: 0.15})
        v_bob = _basis(16, {7: 1.0, 8: 0.12})

        fake_bytes = {
            "https://img/alice_av.jpg": b"img_alice_av",
            "https://img/alice_work_group.jpg": b"img_alice_group",
            "https://img/alice_b_cover.jpg": b"img_alice_b_cover",
            "https://img/bob_av.jpg": b"img_bob_av",
        }
        extractor = _FakeExtractor(
            "buffalo_l:test",
            {
                b"img_alice_av": [
                    DetectedFace(
                        embedding=v_alice,
                        face_index=0,
                        face_count=1,
                        meta={"crop_id": "a" * 24},
                    )
                ],
                b"img_alice_group": [
                    DetectedFace(
                        embedding=v_alice,
                        face_index=0,
                        face_count=2,
                        meta={"crop_id": "b" * 24},
                    ),
                    DetectedFace(
                        embedding=v_bob,
                        face_index=1,
                        face_count=2,
                        meta={"crop_id": "c" * 24},
                    ),
                ],
                b"img_alice_b_cover": [
                    DetectedFace(
                        embedding=v_alice,
                        face_index=0,
                        face_count=1,
                        meta={"crop_id": "d" * 24},
                    )
                ],
                b"img_bob_av": [
                    DetectedFace(
                        embedding=v_bob,
                        face_index=0,
                        face_count=1,
                        meta={"crop_id": "e" * 24},
                    )
                ],
            },
        )
        register_face_extractor(extractor)

        def _fake_fetch_all(platform, uid, store, **_kwargs):
            if platform == "douyin" and uid == "MS4wLjAB_alice":
                return (
                    {
                        "platform": "douyin",
                        "uid": uid,
                        "profile": {"nickname": "Alice", "avatar_url": "https://img/alice_av.jpg"},
                        "playlists": [
                            {
                                "item_id": "w1",
                                "title": "周末出游合照",
                                "extra": {"images": ["https://img/alice_work_group.jpg"]},
                            }
                        ],
                        "events": [],
                    },
                    [],
                )
            if platform == "bilibili" and uid == "200":
                return (
                    {
                        "platform": "bilibili",
                        "uid": uid,
                        "profile": {"nickname": "AliceB", "avatar_url": ""},
                        "playlists": [
                            {
                                "item_id": "bv1",
                                "title": "Vlog",
                                "cover_url": "https://img/alice_b_cover.jpg",
                                "extra": {},
                            }
                        ],
                        "events": [],
                    },
                    [],
                )
            if platform == "douyin" and uid == "300":
                return (
                    {
                        "platform": "douyin",
                        "uid": uid,
                        "profile": {"nickname": "FriendBob", "avatar_url": "https://img/bob_av.jpg"},
                        "playlists": [],
                        "events": [],
                    },
                    [],
                )
            raise AssertionError(f"不应该抓取大V节点: {platform}:{uid}")

        def _fake_dl(url, **_kwargs):
            return _FakeCachedMedia(fake_bytes[url])

        with (
            patch("app.services.face_pipeline.fetch_platform_all", side_effect=_fake_fetch_all),
            patch("app.services.media_fetcher.download_media", side_effect=_fake_dl),
        ):
            r = self.client.post(
                "/api/face/scan/node",
                json={
                    "node_id": "douyin:100",
                    "graph_id": gid,
                    "async": True,
                    "include_neighbors": True,
                    "neighbor_hops": 1,
                    "skip_celebrity": True,
                },
            )
            self.assertEqual(r.status_code, 200)
            job = r.get_json()["data"]
            job_id = job["job_id"]

            for _ in range(50):
                jr = self.client.get(f"/api/face/scan/jobs/{job_id}")
                self.assertEqual(jr.status_code, 200)
                job = jr.get_json()["data"]
                if job["status"] in ("done", "failed"):
                    break
                time.sleep(0.05)

        self.assertEqual(job["status"], "done", msg=job.get("error"))
        res = job["result"]
        # 应跳过 50 万粉认证大V BigStar，仅扫描 Alice / AliceB / FriendBob 3 个节点
        self.assertEqual(res["scanned_nodes"], 3)
        self.assertEqual(res["new_faces"], 5)

        edges = {(e["source"], e["target"]): e for e in res["discovered_edges"]}
        self.assertEqual(edges[("bilibili:200", "douyin:100")]["relation"], "face_same")
        self.assertEqual(edges[("douyin:100", "douyin:300")]["relation"], "co_appear")

        # 验证规范化端点后的双人像 crop_url 精准对应左右两端节点
        m_same = edges[("bilibili:200", "douyin:100")]["evidence"]["matches"][0]
        self.assertEqual(m_same["source_node"], "bilibili:200")
        self.assertEqual(m_same["source_crop_url"], f"/api/face/crop/{'d' * 24}")
        self.assertTrue(m_same["target_crop_url"].startswith("/api/face/crop/"))

        # 验证真实 ONNX 模型在本地就绪时可正常完成推理与裁剪落盘
        from app.services.face_extractor import (
            InsightFaceOnnxExtractor,
            get_model_status,
            lookup_face_crop,
        )

        st = get_model_status()
        if st["cv_runtime_available"] and st["models_ready"]:
            sample_img = Path("data/media_cache/4bbcbe1d771891584828253d.jpg")
            if sample_img.is_file():
                real_ext = InsightFaceOnnxExtractor()
                real_faces = real_ext.extract_from_bytes(
                    sample_img.read_bytes(),
                    media_hash="real_sample_hash_for_unittest",
                    save_crops=True,
                )
                self.assertGreaterEqual(len(real_faces), 1)
                self.assertEqual(len(real_faces[0].embedding), 512)
                crop_id = real_faces[0].meta.get("crop_id", "")
                self.assertTrue(bool(crop_id))
                self.assertIsNotNone(lookup_face_crop(crop_id))
                crop_resp = self.client.get(f"/api/face/crop/{crop_id}")
                self.assertEqual(crop_resp.status_code, 200)
                self.assertEqual(crop_resp.mimetype, "image/jpeg")
                crop_resp.close()

    def test_batch_scan_nodes_and_match_route(self):
        """验证 /api/face/scan/batch 支持显式 node_ids（框选多节点）与全图批量自动提脸比对。"""
        import time

        gid = self.store.save_graph(
            "BatchFaceGraph",
            "Alice",
            {
                "keyword": "Alice",
                "platforms": ["douyin", "bilibili"],
                "nodes": [
                    {"id": "douyin:100", "platform": "douyin", "uid": "100", "nickname": "Alice", "fans": 80},
                    {"id": "bilibili:200", "platform": "bilibili", "uid": "200", "nickname": "AliceB", "fans": 60},
                    {"id": "douyin:999", "platform": "douyin", "uid": "999", "nickname": "BigStar", "fans": 500000, "verified": True},
                ],
                "edges": [],
            },
        )

        v_alice = _basis(8, {0: 1.0})
        fake_bytes = {
            "https://img.example/b_a1.jpg": b"batch_a1",
            "https://img.example/b_a2.jpg": b"batch_a2",
            "https://img.example/b_star.jpg": b"batch_star",
        }
        extractor = _FakeExtractor(
            "batch_test_v1",
            {
                b"batch_a1": [
                    DetectedFace(embedding=v_alice, det_score=0.98, quality_score=0.95, face_index=0, face_count=1),
                ],
                b"batch_a2": [
                    DetectedFace(embedding=_basis(8, {0: 0.99, 1: 0.08}), det_score=0.96, quality_score=0.9, face_index=0, face_count=1),
                ],
                b"batch_star": [
                    DetectedFace(embedding=_basis(8, {2: 1.0}), det_score=0.95, quality_score=0.9, face_index=0, face_count=1),
                ],
            },
        )
        register_face_extractor(extractor)

        def _fake_fetch_all(platform, uid, store, **_kw):
            avatars = {
                ("douyin", "100"): "https://img.example/b_a1.jpg",
                ("bilibili", "200"): "https://img.example/b_a2.jpg",
                ("douyin", "999"): "https://img.example/b_star.jpg",
            }
            return (
                {"profile": {"avatar_url": avatars.get((platform, uid), "")}, "playlists": [], "events": []},
                [],
            )

        def _fake_dl(url, **_kw):
            return _FakeCachedMedia(fake_bytes[url])

        with (
            patch("app.services.face_pipeline.fetch_platform_all", side_effect=_fake_fetch_all),
            patch("app.services.media_fetcher.download_media", side_effect=_fake_dl),
        ):
            # 1. 全图模式：自动跳过 50 万粉认证大V BigStar，仅扫描 2 个普通节点并发现 face_same
            r = self.client.post(
                "/api/face/scan/batch",
                json={"graph_id": gid, "async": True, "skip_celebrity": True},
            )
            self.assertEqual(r.status_code, 200)
            job = r.get_json()["data"]
            for _ in range(50):
                jr = self.client.get(f"/api/face/scan/jobs/{job['job_id']}")
                job = jr.get_json()["data"]
                if job["status"] in ("done", "failed"):
                    break
                time.sleep(0.05)

            self.assertEqual(job["status"], "done", msg=job.get("error"))
            res = job["result"]
            self.assertEqual(res["scanned_nodes"], 2)
            self.assertEqual(res["new_faces"], 2)
            self.assertTrue(
                any(
                    e["relation"] == "face_same"
                    and {e["source"], e["target"]} == {"douyin:100", "bilibili:200"}
                    for e in res["discovered_edges"]
                )
            )

            # 2. 框选显式 node_ids 模式：默认 skip_celebrity=False，显式选中的大V也会被扫描
            r_sel = self.client.post(
                "/api/face/scan/batch",
                json={"node_ids": ["douyin:999"], "graph_id": gid, "async": False},
            )
            self.assertEqual(r_sel.status_code, 200)
            res_sel = r_sel.get_json()["data"]
            self.assertEqual(res_sel["scanned_nodes"], 1)
            self.assertEqual(res_sel["new_faces"], 1)

    def test_cancel_running_batch_face_scan_job(self):
        """验证 POST /api/face/scan/jobs/<job_id>/cancel 可在扫描中途协作中断并保留已提人像。"""
        import threading
        import time

        gid = self.store.save_graph(
            "CancelFaceGraph",
            "Alice",
            {
                "keyword": "Alice",
                "platforms": ["douyin"],
                "nodes": [
                    {"id": "douyin:1", "platform": "douyin", "uid": "1", "nickname": "N1", "fans": 10},
                    {"id": "douyin:2", "platform": "douyin", "uid": "2", "nickname": "N2", "fans": 20},
                    {"id": "douyin:3", "platform": "douyin", "uid": "3", "nickname": "N3", "fans": 30},
                ],
                "edges": [],
            },
        )

        extractor = _FakeExtractor(
            "cancel_test_v1",
            {
                b"c1": [DetectedFace(embedding=_basis(8, {0: 1.0}), det_score=0.95, quality_score=0.9, face_index=0, face_count=1)],
                b"c2": [DetectedFace(embedding=_basis(8, {1: 1.0}), det_score=0.95, quality_score=0.9, face_index=0, face_count=1)],
                b"c3": [DetectedFace(embedding=_basis(8, {2: 1.0}), det_score=0.95, quality_score=0.9, face_index=0, face_count=1)],
            },
        )
        register_face_extractor(extractor)

        node1_started = threading.Event()
        allow_node1_finish = threading.Event()
        fetched_uids: list[str] = []

        def _fake_fetch_all(platform, uid, store, **_kw):
            fetched_uids.append(uid)
            if uid == "1":
                node1_started.set()
                allow_node1_finish.wait(timeout=3.0)
            return (
                {"profile": {"avatar_url": f"https://img.example/c{uid}.jpg"}, "playlists": [], "events": []},
                [],
            )

        def _fake_dl(url, **_kw):
            suffix = url.rsplit("/c", 1)[-1].split(".")[0]
            return _FakeCachedMedia(f"c{suffix}".encode("ascii"))

        with (
            patch("app.services.face_pipeline.fetch_platform_all", side_effect=_fake_fetch_all),
            patch("app.services.media_fetcher.download_media", side_effect=_fake_dl),
        ):
            r = self.client.post(
                "/api/face/scan/batch",
                json={"node_ids": ["douyin:1", "douyin:2", "douyin:3"], "graph_id": gid, "async": True},
            )
            self.assertEqual(r.status_code, 200)
            job_id = r.get_json()["data"]["job_id"]
            self.assertTrue(node1_started.wait(timeout=3.0), "node 1 should start fetching")

            cr = self.client.post(f"/api/face/scan/jobs/{job_id}/cancel")
            self.assertEqual(cr.status_code, 200)
            allow_node1_finish.set()

            job = None
            for _ in range(60):
                jr = self.client.get(f"/api/face/scan/jobs/{job_id}")
                job = jr.get_json()["data"]
                if job["status"] in ("cancelled", "done", "failed"):
                    break
                time.sleep(0.03)

            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "cancelled")
            self.assertTrue(job["result"]["cancelled"])
            # 应在节点 1 之后立刻中断，不再抓取节点 2 和节点 3
            self.assertEqual(fetched_uids, ["1"])

            # 批量取消接口也应返回 200
            cr_all = self.client.post("/api/face/scan/cancel", json={"graph_id": gid})
            self.assertEqual(cr_all.status_code, 200)
            self.assertEqual(cr_all.get_json()["data"]["cancelled"], 0)

    def test_expand_social_cooperative_cancel(self):
        """验证 expand_social 在 cancel_check 返回 True 时立即跳过后续拉取与邻居互查。"""
        from contextlib import contextmanager
        from app.services.social_expander import expand_social

        intercheck_called = []

        class _StubAdapter:
            def get_follows(self, uid, limit, offset=0):
                if uid != "u1":
                    intercheck_called.append(uid)
                return [{"uid": "u2", "nickname": "N2"}], False, 1

            def get_followers(self, uid, limit, offset=0):
                return [], False, 0

        class _StubPool:
            size = 1

            @contextmanager
            def lease(self):
                yield _StubAdapter()

            def label_for(self, _ad):
                return "主账号"

        cancelled = {"flag": False}

        def _check():
            return cancelled["flag"]

        with patch("app.services.social_expander.get_pool", return_value=_StubPool()):
            # 预先触发中断：应直接跳过拉取与互查并返回 cancelled=True
            cancelled["flag"] = True
            res = expand_social(
                {"platform": "douyin", "uid": "u1", "follows_limit": 10, "followers_limit": 10},
                cancel_check=_check,
            )
            self.assertTrue(res["cancelled"])
            self.assertEqual(res["nodes"], [])
            self.assertEqual(intercheck_called, [])


if __name__ == "__main__":
    unittest.main()
