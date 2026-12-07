import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import ViewIntel from "../../src/components/ViewIntel";

const ok = (data: unknown) => new Response(JSON.stringify({ code: 200, data }));

describe("ViewIntel Intelligence Vault UI", () => {
  it("renders living dossier, bi-temporal claims, auto-collisions, compare matrix, and hybrid search", async () => {
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (url.includes("/intel/overview")) {
        return Promise.resolve(
          ok({
            stats: {
              entity_count: 2,
              watchlist_count: 1,
              bound_accounts: 3,
              active_claims: 4,
              historical_claims: 1,
              revision_count: 2,
              chunk_count: 18,
              embedding_count: 18,
              new_collisions: 1,
              confirmed_collisions: 0,
              social_node_count: 25,
              social_edge_count: 40,
              face_embedding_count: 4,
              sqlite_vec_available: true,
              fts5_available: true,
            },
            retrieval: {
              embedding_configured: false,
              embedding_provider: "",
              embedding_model: "",
              vector_backend: "sqlite-vec",
              sqlite_vec_available: true,
              has_numpy: true,
              chunk_count: 18,
              embedding_count: 18,
              retrieval_mode: "hybrid_fts5+sqlite-vec",
            },
          }),
        );
      }
      if (url.endsWith("/intel/entities")) {
        return Promise.resolve(
          ok([
            {
              id: "ent_a",
              name: "目标A-林深",
              aliases: ["林深时见鹿"],
              tags: ["杭州", "摄影"],
              headline: "杭州独立开发者",
              notes: "",
              watchlist: true,
              status: "active",
              primary_session_id: "sess_1",
              avatar_url: "",
              created_at: "2026-12-01T10:00:00+08:00",
              updated_at: "2026-12-07T10:00:00+08:00",
              accounts: [
                {
                  id: 1,
                  entity_id: "ent_a",
                  platform: "bilibili",
                  uid: "1001",
                  node_id: "bilibili:1001",
                  nickname: "林深时见鹿",
                  avatar_url: "",
                  source: "agent_profile",
                  confidence: 1,
                  created_at: "2026-12-01T10:00:00+08:00",
                },
              ],
              uids: { bilibili: "1001" },
              counts: {
                active_claims: 2,
                history_claims: 1,
                revision_count: 2,
                new_collisions: 1,
                total_collisions: 1,
                chunk_count: 10,
              },
            },
            {
              id: "ent_b",
              name: "目标B-胶片君",
              aliases: [],
              tags: ["摄影"],
              headline: "胶片摄影爱好者",
              notes: "",
              watchlist: false,
              status: "active",
              primary_session_id: "",
              avatar_url: "",
              created_at: "2026-12-01T10:00:00+08:00",
              updated_at: "2026-12-07T10:00:00+08:00",
              accounts: [],
              uids: {},
              counts: { active_claims: 1, history_claims: 0, revision_count: 1, new_collisions: 1 },
            },
          ]),
        );
      }
      if (url.includes("/intel/entities/ent_a")) {
        return Promise.resolve(
          ok({
            id: "ent_a",
            name: "目标A-林深",
            aliases: ["林深时见鹿"],
            tags: ["杭州", "摄影"],
            headline: "杭州独立开发者",
            notes: "",
            watchlist: true,
            status: "active",
            primary_session_id: "sess_1",
            avatar_url: "",
            created_at: "2026-12-01T10:00:00+08:00",
            updated_at: "2026-12-07T10:00:00+08:00",
            accounts: [
              {
                id: 1,
                entity_id: "ent_a",
                platform: "bilibili",
                uid: "1001",
                node_id: "bilibili:1001",
                nickname: "林深时见鹿",
                avatar_url: "",
                source: "agent_profile",
                confidence: 1,
                created_at: "2026-12-01T10:00:00+08:00",
              },
            ],
            uids: { bilibili: "1001" },
            counts: { active_claims: 1, history_claims: 1, revision_count: 2, new_collisions: 1 },
            claims: [
              {
                id: "clm_2",
                entity_id: "ent_a",
                dimension: "location",
                fact_key: "locations",
                statement: "公开资料地域线索：广东深圳",
                confidence: "high",
                evidence_ids: ["E2"],
                source_session_id: "sess_2",
                status: "active",
                valid_at: "2026-12-07T10:00:00+08:00",
                invalid_at: "",
                superseded_by: "",
                created_at: "2026-12-07T10:00:00+08:00",
              },
              {
                id: "clm_1",
                entity_id: "ent_a",
                dimension: "location",
                fact_key: "locations",
                statement: "公开资料地域线索：浙江杭州",
                confidence: "high",
                evidence_ids: ["E1"],
                source_session_id: "sess_1",
                status: "superseded",
                valid_at: "2026-12-01T10:00:00+08:00",
                invalid_at: "2026-12-07T10:00:00+08:00",
                superseded_by: "clm_2",
                created_at: "2026-12-01T10:00:00+08:00",
              },
            ],
            revisions: [
              {
                id: 2,
                entity_id: "ent_a",
                session_id: "sess_2",
                version: 2,
                headline: "移居深圳",
                tags: ["深圳"],
                stats: {},
                delta: { summary_text: "更新/覆写历史判断 1 条", added_tags: ["深圳"] },
                created_at: "2026-12-07T10:00:00+08:00",
              },
            ],
            collisions: [
              {
                id: 9,
                entity_a: "ent_a",
                entity_b: "ent_b",
                target_type: "entity",
                collision_type: "shared_social",
                score: 0.82,
                title: "社交圈层重叠：目标A-林深 ↔ 目标B-胶片君",
                summary: "共享 2 个非大V共同联系人",
                evidence: {},
                status: "new",
                created_at: "2026-12-07T10:00:00+08:00",
                updated_at: "2026-12-07T10:00:00+08:00",
                entity_a_info: { id: "ent_a", name: "目标A-林深", avatar_url: "", headline: "" },
                entity_b_info: { id: "ent_b", name: "目标B-胶片君", avatar_url: "", headline: "" },
              },
            ],
            similar_entities: [],
          }),
        );
      }
      if (url.includes("/intel/search")) {
        return Promise.resolve(
          ok({
            query: "宝石山",
            backend: "sqlite-vec",
            total: 1,
            sqlite_vec_available: true,
            hits: [
              {
                chunk_id: 1,
                chunk_key: "events:bilibili:1001:2",
                entity_id: "ent_a",
                entity_name: "目标A-林深",
                platform: "bilibili",
                platform_name: "哔哩哔哩",
                uid: "1001",
                node_id: "bilibili:1001",
                source_type: "event",
                title: "哔哩哔哩 动态记录 #21-30",
                snippet: "周末去西湖宝石山用富士XT5拍了胶片扫街",
                content: "周末去西湖宝石山用富士XT5拍了胶片扫街",
                score: 1.0,
                vector_similarity: 0.91,
                match_sources: ["fts5", "vector:sqlite-vec"],
                event_time: "2026-12-01",
                meta: {},
              },
            ],
          }),
        );
      }
      if (url.includes("/intel/communities")) {
        return Promise.resolve(ok({ communities: [], total_vertices: 0, total_communities: 0 }));
      }
      if (url.includes("/intel/compare") && init?.method === "POST") {
        return Promise.resolve(
          ok({
            entities: [],
            pairs: [
              {
                entity_a: { id: "ent_a", name: "目标A-林深" },
                entity_b: { id: "ent_b", name: "目标B-胶片君" },
                shortest_path: [
                  { node_id: "bilibili:1001", nickname: "林深时见鹿", platform: "bilibili" },
                  { node_id: "bilibili:5001", nickname: "暗房冲扫老张", platform: "bilibili" },
                  { node_id: "bilibili:2002", nickname: "川西胶片君", platform: "bilibili" },
                ],
                hops: 2,
                shared_contacts: [{ node_id: "bilibili:5001", nickname: "暗房冲扫老张", platform: "bilibili" }],
                shared_contacts_count: 1,
                shared_keywords: ["胶片", "杭州"],
                semantic_similarity: 0.86,
                face_matches: [],
              },
            ],
            group_shared_contacts: [],
            group_shared_keywords: [],
          }),
        );
      }
      return Promise.resolve(ok([]));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<ViewIntel />);

    // 1. 验证实体活档案、双时态事实与碰撞线索均正确展示
    expect(await screen.findByText("社交圈层重叠：目标A-林深 ↔ 目标B-胶片君")).toBeInTheDocument();
    expect(screen.getByText("公开资料地域线索：广东深圳")).toBeInTheDocument();
    expect(screen.getByText("公开资料地域线索：浙江杭州")).toBeInTheDocument();

    // 2. 点击「并排对比」自动切至对比矩阵 Tab 并渲染语义表格
    fireEvent.click(screen.getByRole("button", { name: "并排对比" }));
    expect(await screen.findByText(/2 跳：/)).toBeInTheDocument();
    expect(screen.getByText("胶片、杭州")).toBeInTheDocument();

    // 3. 切至「全库混合检索」Tab 并验证 sqlite-vec + FTS5 召回结果
    fireEvent.click(screen.getByRole("tab", { name: "全库混合检索" }));
    fireEvent.change(screen.getByLabelText("全库混合检索关键词"), {
      target: { value: "宝石山" },
    });
    fireEvent.click(screen.getByRole("button", { name: "混合检索" }));
    await waitFor(() => {
      expect(screen.getByText("周末去西湖宝石山用富士XT5拍了胶片扫街")).toBeInTheDocument();
    });
    expect(screen.getByText("vector:sqlite-vec")).toBeInTheDocument();
  });
});
