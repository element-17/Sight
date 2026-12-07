"""
长期多目标情报库（Intelligence Vault）与 Write-time Hybrid RAG 全栈测试套件

覆盖范围：
1. Entity CRUD、多平台账号绑定与 social_edges `same` 边自动同步；
2. Graphiti 风格双时态事实账本（有效写入、幂等去重、事实变更自动 superseded + invalid_at）；
3. 活档案增量演化（sync_session_to_entity & 零 LLM evolve_entity_from_snapshots Delta Revision）；
4. SQLite FTS5 (trigram) + 2字中文兜底 + 特征词元 + sqlite-vec/NumPy 稠密向量 RRF 三路混合检索；
5. OpenAleph / OpenCTI 四维自动撞库（共同非大V社交同圈、过滤大V防误报、视觉 face_same/co_appear、
   IDF 稀有线索词碰撞、稠密语义向量碰撞、未归档节点疑似跨平台小号发现与一键合并）；
6. 多目标对比矩阵（最短路径 BFS / 共享联系人 / 共享关键词）、以人搜人（Lookalike）与真实图谱社区聚类；
7. LangGraph Agent 新增工具（search_local_archive / check_entity_collisions）与完整 REST API 路由测试。
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
from app.agent.tools import dispatch_tool_call
from app.data.store import DataStore
from app.routes import api as api_module
from app.services.intel import (
    compare_entities,
    detect_communities,
    embed_pending_chunks,
    evolve_entity_from_snapshots,
    find_similar_entities,
    hybrid_search,
    index_entity,
    rebuild_full_index,
    run_all_collisions,
    run_entity_collisions,
    sync_session_to_entity,
)


def _deterministic_fake_embed(texts: list[str]) -> tuple[list[list[float]], str, str]:
    """
    轻量确定性语义伪向量生成器（8 维），让语义相近主题落在接近方向上，
    用于在离线单测中真实演练 sqlite-vec / NumPy 向量检索与跨实体语义碰撞。
    """
    topics = [
        ("摄影", "胶片", "富士", "徕卡", "扫街", "相机"),
        ("杭州", "西湖", "浙大", "滨江", "浙江"),
        ("前端", "react", "typescript", "vite", "开源", "github"),
        ("音乐", "摇滚", "独立乐队", "吉他", "演出", "livehouse"),
        ("咖啡", "手冲", "拿铁", "烘焙"),
        ("旅行", "徒步", "川西", "露营"),
        ("游戏", "原神", "塞尔达", "steam"),
        ("猫", "宠物", "布偶"),
    ]
    vecs: list[list[float]] = []
    for text in texts:
        low = text.lower()
        v = [0.05] * len(topics)
        for idx, kws in enumerate(topics):
            for kw in kws:
                if kw in low:
                    v[idx] += 1.0
        # 附加微小哈希扰动避免零向量
        h = int(hashlib.sha256(low.encode("utf-8")).hexdigest()[:4], 16)
        v[h % len(topics)] += 0.08
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        vecs.append([x / norm for x in v])
    return vecs, "fake_provider", "fake-embed-8d"


class IntelVaultTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_intel.db"
        self.store = DataStore(db_path=self.db_path)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _seed_two_entities_and_graph(self):
        """构造两个具有多维弱关联与大V噪音的实体 + 未归档疑似小号 + 历史快照。"""
        # 写入真实快照（含超过 20 条动态，验证突破 Top20 截断的全量检索）
        self.store.save_snapshot(
            "bilibili",
            "1001",
            "profile",
            {
                "platform": "bilibili",
                "uid": "1001",
                "nickname": "林深时见鹿",
                "signature": "杭州滨江独立开发者，富士胶片扫街爱好者，喜欢万能青年旅店",
                "location": "浙江杭州",
                "avatar_url": "https://example.com/a.jpg",
            },
        )
        events_a = [
            {
                "event_id": f"ev_a_{i}",
                "event_type": "动态",
                "content": f"日常打卡记录 #{i}" if i != 25 else "周末去西湖宝石山用富士XT5拍了胶片扫街，晚上去MAO Livehouse听摇滚",
                "timestamp": 1700000000 + i * 3600,
            }
            for i in range(30)
        ]
        self.store.save_snapshot("bilibili", "1001", "events", {"items": events_a})

        self.store.save_snapshot(
            "github",
            "lin_dev",
            "profile",
            {
                "platform": "github",
                "uid": "lin_dev",
                "nickname": "lin_dev",
                "signature": "TypeScript & React open-source builder in Hangzhou",
                "location": "Hangzhou",
                "extra": {"company": "NebulaLab", "public_repos": 18},
            },
        )

        # 实体 B 快照（无直接共同关注前，先制造线索词/语义 + 非大V共同联系人 + 人脸同框）
        self.store.save_snapshot(
            "bilibili",
            "2002",
            "profile",
            {
                "platform": "bilibili",
                "uid": "2002",
                "nickname": "川西胶片君",
                "signature": "徕卡胶片摄影，常驻杭州宝石山与西湖边，爱听万能青年旅店，NebulaLab 校友",
                "location": "浙江杭州",
                "avatar_url": "https://example.com/b.jpg",
            },
        )
        self.store.save_snapshot(
            "bilibili",
            "2002",
            "events",
            {
                "items": [
                    {
                        "event_id": "ev_b_1",
                        "event_type": "动态",
                        "content": "昨晚在 MAO Livehouse 看了独立摇滚演出，顺便测试新买的富士胶片卷",
                        "timestamp": 1700080000,
                    }
                ]
            },
        )

        # 实体 C（无关对照目标，验证不会乱碰撞）
        self.store.save_snapshot(
            "bilibili",
            "3003",
            "profile",
            {
                "platform": "bilibili",
                "uid": "3003",
                "nickname": "深海钓鱼佬",
                "signature": "三亚海钓船长，专注金枪鱼路亚教学",
                "location": "海南三亚",
            },
        )

        # 创建三个实体并绑定跨平台账号
        ent_a = self.store.create_entity(
            "目标A-林深",
            aliases=["林深时见鹿", "lin_dev"],
            tags=["杭州", "前端", "摄影"],
            headline="杭州独立开发者与胶片摄影爱好者",
            watchlist=True,
            accounts=[
                {"platform": "bilibili", "uid": "1001", "nickname": "林深时见鹿"},
                {"platform": "github", "uid": "lin_dev", "nickname": "lin_dev"},
            ],
        )
        ent_b = self.store.create_entity(
            "目标B-胶片君",
            aliases=["川西胶片君"],
            tags=["摄影", "杭州"],
            headline="胶片摄影与独立音乐爱好者",
            accounts=[{"platform": "bilibili", "uid": "2002", "nickname": "川西胶片君"}],
        )
        ent_c = self.store.create_entity(
            "目标C-海钓",
            tags=["钓鱼"],
            headline="三亚海钓爱好者",
            accounts=[{"platform": "bilibili", "uid": "3003", "nickname": "深海钓鱼佬"}],
        )

        # 写入真实社交图谱节点与边：
        # 1) 两个普通非大V共同好友（应该触发 shared_social）
        # 2) 一个 500万粉认证大V（应该被过滤，不触发误报）
        # 3) 一条 A 与 B 的 co_appear 合照视觉边（应该触发 face_match）
        # 4) 一个未归档跨平台疑似小号 weibo:9001（昵称高度相似 + 共享非大V好友 + face_same）
        self.store.save_graph(
            "测试关系网",
            "seed",
            {
                "nodes": [
                    {"id": "bilibili:1001", "platform": "bilibili", "uid": "1001", "nickname": "林深时见鹿", "fans": 120},
                    {"id": "bilibili:2002", "platform": "bilibili", "uid": "2002", "nickname": "川西胶片君", "fans": 240},
                    {"id": "bilibili:3003", "platform": "bilibili", "uid": "3003", "nickname": "深海钓鱼佬", "fans": 88},
                    {"id": "bilibili:5001", "platform": "bilibili", "uid": "5001", "nickname": "暗房冲扫老张", "fans": 310, "signature": "杭州胶片冲扫暗房"},
                    {"id": "bilibili:5002", "platform": "bilibili", "uid": "5002", "nickname": "吉他手阿明", "fans": 180, "signature": "滨江乐队排练"},
                    {"id": "bilibili:999999", "platform": "bilibili", "uid": "999999", "nickname": "影视飓风官方", "fans": 9000000, "verified": True},
                    {"id": "weibo:9001", "platform": "weibo", "uid": "9001", "nickname": "林深时见鹿_", "fans": 95, "signature": "杭州滨江富士胶片日常"},
                ],
                "edges": [
                    # A 和 B 共享两个非大V好友
                    {"source": "bilibili:1001", "target": "bilibili:5001", "relation": "follows"},
                    {"source": "bilibili:5001", "target": "bilibili:1001", "relation": "follows"},
                    {"source": "bilibili:2002", "target": "bilibili:5001", "relation": "follows"},
                    {"source": "bilibili:1001", "target": "bilibili:5002", "relation": "follows"},
                    {"source": "bilibili:2002", "target": "bilibili:5002", "relation": "follows"},
                    # A、B、C 都关注大V（验证大V被过滤，C 不会和 A/B 产生社交碰撞）
                    {"source": "bilibili:1001", "target": "bilibili:999999", "relation": "follows"},
                    {"source": "bilibili:2002", "target": "bilibili:999999", "relation": "follows"},
                    {"source": "bilibili:3003", "target": "bilibili:999999", "relation": "follows"},
                    # 未归档疑似小号 weibo:9001 也关注共同好友并有 face_same 边
                    {"source": "weibo:9001", "target": "bilibili:5001", "relation": "follows"},
                    {"source": "weibo:9001", "target": "bilibili:5002", "relation": "follows"},
                ],
            },
        )
        self.store.upsert_social_edge("bilibili:1001", "bilibili:2002", "co_appear", confidence=0.71)
        self.store.upsert_social_edge("bilibili:1001", "weibo:9001", "face_same", confidence=0.84)

        return ent_a, ent_b, ent_c

    def test_bitemporal_claims_and_living_dossier_evolution(self):
        # 1. 创建初始 AI 侧写会话并沉降为实体活档案
        self.store.create_agent_profile(
            "sess_v1",
            "林深侧写",
            target_query="林深时见鹿",
            uids={"bilibili": "1001"},
            status="done",
        )
        self.store.update_agent_profile(
            "sess_v1",
            report_markdown="## 一、核心概览\n常驻杭州的开发者，热爱胶片摄影。",
            structured={
                "profile_meta": {
                    "headline": "杭州前端开发者，偏好胶片摄影",
                    "tags": ["杭州", "前端", "摄影"],
                    "confidence_overall": "high",
                    "dimensions": [
                        {
                            "key": "location",
                            "title": "地域线索",
                            "summary": "多处线索指向浙江杭州",
                            "confidence": "high",
                            "evidence_ids": ["E1"],
                        }
                    ],
                },
                "baseline_stats": {
                    "activity": {
                        "chronotype": "常规日间型",
                        "peak_hours": [10, 14, 20],
                        "late_night_ratio": 0.08,
                        "total_timed_events": 42,
                        "locations": ["浙江杭州"],
                    }
                },
            },
            evidence={"E1": {"id": "E1", "platform": "bilibili", "uid": "1001", "title": "B站主页", "snippet": "地区：浙江杭州"}},
        )

        ent_v1 = sync_session_to_entity(self.store, "sess_v1", run_collisions=False)
        self.assertIsNotNone(ent_v1)
        self.assertEqual(ent_v1["name"], "林深侧写")

        # 2. 二次侧写会话（同账号，地域与作息发生迁移 → 验证 Graphiti 双时态失效保留历史）
        self.store.create_agent_profile(
            "sess_v2",
            "林深复查",
            target_query="林深时见鹿",
            uids={"bilibili": "1001", "github": "lin_dev"},
            status="done",
        )
        self.store.update_agent_profile(
            "sess_v2",
            report_markdown="## 一、核心概览\n近期移居深圳，深夜编码频率明显上升。",
            structured={
                "profile_meta": {
                    "headline": "移居深圳的独立开发者，深夜活跃",
                    "tags": ["深圳", "前端", "独立开发"],
                    "confidence_overall": "high",
                    "dimensions": [
                        {
                            "key": "location",
                            "title": "地域线索",
                            "summary": "近期动态显示已迁至广东深圳",
                            "confidence": "high",
                            "evidence_ids": ["E2"],
                        }
                    ],
                },
                "baseline_stats": {
                    "activity": {
                        "chronotype": "深夜活跃型",
                        "peak_hours": [0, 1, 23],
                        "late_night_ratio": 0.41,
                        "total_timed_events": 55,
                        "locations": ["广东深圳"],
                    }
                },
            },
            evidence={"E2": {"id": "E2", "platform": "bilibili", "uid": "1001", "title": "B站新动态", "snippet": "搬来深圳南山两周了"}},
        )

        ent_v2 = sync_session_to_entity(self.store, "sess_v2", run_collisions=False)
        self.assertEqual(ent_v2["id"], ent_v1["id"])
        self.assertIn("github", ent_v2["uids"])

        # 验证历史事实未硬删，而是标为 superseded + invalid_at
        all_claims = self.store.list_entity_claims(ent_v2["id"], status="all")
        active_claims = [c for c in all_claims if c["status"] == "active"]
        superseded_claims = [c for c in all_claims if c["status"] == "superseded"]
        self.assertGreaterEqual(len(superseded_claims), 3)
        self.assertTrue(all(bool(c["invalid_at"]) and bool(c["superseded_by"]) for c in superseded_claims))
        self.assertTrue(any("深圳" in c["statement"] for c in active_claims))
        self.assertTrue(any("杭州" in c["statement"] for c in superseded_claims))

        # 验证演化版本 Delta Revision 记录了标签增删与作息偏移
        revs = self.store.list_entity_revisions(ent_v2["id"])
        self.assertEqual(len(revs), 2)
        latest_delta = revs[0]["delta"]
        self.assertIn("深圳", latest_delta.get("added_tags") or [])
        self.assertEqual(
            (latest_delta.get("activity_shift") or {}).get("chronotype"),
            {"from": "常规日间型", "to": "深夜活跃型"},
        )

        # 验证零 LLM 增量演化接口正常工作
        self.store.save_snapshot(
            "bilibili",
            "1001",
            "profile",
            {"platform": "bilibili", "uid": "1001", "nickname": "林深时见鹿", "location": "上海"},
        )
        ev_res = evolve_entity_from_snapshots(self.store, ent_v2["id"], run_collisions=False)
        self.assertEqual(ev_res["revision"]["version"], 3)

    def test_hybrid_search_fts5_and_sqlite_vec_and_four_dim_collisions(self):
        ent_a, ent_b, ent_c = self._seed_two_entities_and_graph()
        rebuild_res = rebuild_full_index(self.store, embed=True, embed_fn=_deterministic_fake_embed)
        self.assertGreater(rebuild_res["upserted"], 0)
        self.assertGreater(rebuild_res["embedded"], 0)

        # 1. 突破 Top20 截断的全历史检索（第 26 条动态里的“宝石山 / 富士XT5”）
        search_res = hybrid_search(
            self.store,
            "宝石山 富士XT5",
            embed_fn=_deterministic_fake_embed,
        )
        self.assertGreater(search_res["total"], 0)
        self.assertEqual(search_res["hits"][0]["entity_id"], ent_a["id"])
        # 验证启用了 sqlite-vec 或 numpy 向量路径
        self.assertIn(search_res["backend"], ("sqlite-vec", "numpy", "python"))

        # 2. 两字中文短词检索（验证绕过 trigram <3 字限制）
        short_res = hybrid_search(self.store, "杭州", use_vector=False)
        self.assertGreaterEqual(short_res["total"], 2)

        # 3. 四维自动撞库（A ↔ B 命中 shared_social / face_match / keyword_overlap / semantic_overlap；A ↔ weibo:9001 命中 identity_suspect）
        scan_res = run_all_collisions(self.store)
        self.assertGreaterEqual(scan_res["new_collisions"], 4)

        colls_a = self.store.list_entity_collisions(entity_id=ent_a["id"])
        types_a_b = {
            c["collision_type"]
            for c in colls_a
            if {c["entity_a"], c["entity_b"]} == {ent_a["id"], ent_b["id"]}
        }
        self.assertIn("shared_social", types_a_b)
        self.assertIn("face_match", types_a_b)
        self.assertIn("keyword_overlap", types_a_b)
        self.assertIn("semantic_overlap", types_a_b)

        # 验证大V被过滤：无关实体 C 不应与 A 产生 shared_social 碰撞
        types_a_c = {
            c["collision_type"]
            for c in colls_a
            if {c["entity_a"], c["entity_b"]} == {ent_a["id"], ent_c["id"]}
        }
        self.assertNotIn("shared_social", types_a_c)

        # 验证未归档疑似跨平台小号发现（weibo:9001）
        suspects = [c for c in colls_a if c["collision_type"] == "identity_suspect"]
        self.assertTrue(any(c["entity_b"] == "node:weibo:9001" for c in suspects))

        # 4. 多目标对比矩阵、以人搜人、真实图谱社区发现
        cmp_res = compare_entities(self.store, [ent_a["id"], ent_b["id"], ent_c["id"]])
        self.assertEqual(len(cmp_res["entities"]), 3)
        pair_ab = next(
            p for p in cmp_res["pairs"] if {p["entity_a"]["id"], p["entity_b"]["id"]} == {ent_a["id"], ent_b["id"]}
        )
        # 因存在直接 co_appear 视觉同框边，最短图谱路径为 1 跳，同时共享 >=2 个非大V联系人
        self.assertEqual(pair_ab["hops"], 1)
        self.assertGreaterEqual(pair_ab["shared_contacts_count"], 2)
        self.assertIsNotNone(pair_ab["semantic_similarity"])
        self.assertGreater(len(pair_ab["face_matches"]), 0)

        sim_a = find_similar_entities(self.store, ent_a["id"])
        self.assertTrue(sim_a and sim_a[0]["entity_id"] == ent_b["id"])

        comm_res = detect_communities(self.store, min_size=2)
        self.assertGreaterEqual(comm_res["total_communities"], 1)
        self.assertTrue(
            any(
                {e["id"] for e in c["entities"]} >= {ent_a["id"], ent_b["id"]}
                for c in comm_res["communities"]
            )
        )

        # 5. LangGraph Agent 新增工具测试（search_local_archive & check_entity_collisions）
        msg_search, ev_search, _, res_search = dispatch_tool_call(
            "search_local_archive",
            {"query": "宝石山", "platform": "bilibili", "uid": "1001"},
            self.store,
            {},
        )
        self.assertTrue(res_search.ok)
        self.assertIn("宝石山", msg_search)
        self.assertGreater(len(ev_search), 0)

        msg_col, ev_col, _, res_col = dispatch_tool_call(
            "check_entity_collisions",
            {},
            self.store,
            {},
            confirmed_accounts={"bilibili": "1001"},
        )
        self.assertTrue(res_col.ok)
        self.assertGreater(res_col.data["collision_count"], 0)
        self.assertGreater(len(ev_col), 0)

    def test_intel_rest_routes_end_to_end(self):
        ent_a, ent_b, _ = self._seed_two_entities_and_graph()
        rebuild_full_index(self.store, embed=False)
        run_all_collisions(self.store)

        app = create_app()
        client = app.test_client()

        with patch.object(api_module, "_store", self.store):
            ov = client.get("/api/intel/overview").get_json()
            self.assertEqual(ov["code"], 200)
            self.assertEqual(ov["data"]["stats"]["entity_count"], 3)

            detail = client.get(f"/api/intel/entities/{ent_a['id']}").get_json()
            self.assertEqual(detail["code"], 200)
            self.assertGreater(len(detail["data"]["collisions"]), 0)

            # 确认疑似小号碰撞并一键合并账号到实体 A
            suspect = next(
                c for c in detail["data"]["collisions"] if c["collision_type"] == "identity_suspect"
            )
            merged = client.patch(
                f"/api/intel/collisions/{suspect['id']}",
                json={"status": "confirmed", "merge_account": True},
            ).get_json()
            self.assertEqual(merged["code"], 200)
            self.assertIn("weibo", merged["data"]["merged_entity"]["uids"])

            # 混合检索 API
            sr = client.get("/api/intel/search?q=宝石山").get_json()
            self.assertEqual(sr["code"], 200)
            self.assertGreater(sr["data"]["total"], 0)

            # 多目标对比 API
            cr = client.post(
                "/api/intel/compare",
                json={"entity_ids": [ent_a["id"], ent_b["id"]]},
            ).get_json()
            self.assertEqual(cr["code"], 200)
            self.assertEqual(len(cr["data"]["pairs"]), 1)

            # 社区发现 API
            cm = client.get("/api/intel/communities").get_json()
            self.assertEqual(cm["code"], 200)
            self.assertGreaterEqual(cm["data"]["total_communities"], 1)


if __name__ == "__main__":
    unittest.main()
