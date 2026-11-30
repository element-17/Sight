import { beforeEach, describe, it, expect, vi } from "vitest";
import { GraphController } from "../../src/components/graph/controller";
import { SerializedGraphSaver } from "../../src/components/graph/persistence";
import { useAppStore } from "../../src/store";
import type { GraphData, GraphNode, SavedGraph } from "../../src/types";
const node = (
  platform: GraphNode["platform"],
  uid: string,
  nickname = uid,
): GraphNode => ({
  id: platform === "keyword" ? "keyword" : `${platform}:${uid}`,
  platform,
  uid,
  nickname,
});
const graph = (): GraphData => ({
  keyword: "test",
  platforms: ["netease"],
  nodes: [node("keyword", "test"), node("netease", "1"), node("netease", "2")],
  edges: [
    { source: "keyword", target: "netease:1", relation: "hit" },
    { source: "netease:1", target: "netease:2", relation: "follows" },
  ],
});
const ok = (data: unknown) => new Response(JSON.stringify({ code: 200, data }));
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}
beforeEach(() => {
  localStorage.clear();
  useAppStore.setState({ activeGraphId: 1, pendingGraph: null });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) =>
      Promise.resolve(ok(url.includes("/saved") ? [] : { id: 1 })),
    ),
  );
});
describe("graph data and persistence", () => {
  it("publishes immutable view snapshots without leaking mutable model references", () => {
    const c = new GraphController();
    c.result = graph();
    c.publish();
    const previous = c.store.getState();
    c.result.nodes.push(node("weibo", "4"));
    c.hiddenNodeIds.add("netease:2");
    c.publish();
    expect(previous.result?.nodes).toHaveLength(3);
    expect(previous.hiddenNodeIds.size).toBe(0);
    expect(c.store.getState().result?.nodes).toHaveLength(4);
    c.dispose();
  });
  it("keeps pending saves for different graph names instead of discarding the older graph", async () => {
    const saver = new SerializedGraphSaver(),
      first = deferred<number | null>(),
      calls: string[] = [];
    const a = saver.enqueue(() => {
      calls.push("a");
      return first.promise;
    }, "a");
    const b = saver.enqueue(async () => {
      calls.push("b");
      return 2;
    }, "b");
    const a2 = saver.enqueue(async () => {
      calls.push("a2");
      return 3;
    }, "a");
    first.resolve(1);
    expect(await Promise.all([a, b, a2])).toEqual([3, 2, 3]);
    expect(calls).toEqual(["a", "b", "a2"]);
  });
  it("merges nodes and edges without duplicates and derives mutual/cross-platform aliases", () => {
    const c = new GraphController();
    c.result = graph();
    c.result.nodes[1].nickname = " A ";
    c.mergeGraph({
      nodes: [node("netease", "2"), node("bilibili", "3", "a")],
      edges: [
        { source: "netease:1", target: "netease:2", relation: "follows" },
        { source: "netease:2", target: "netease:1", relation: "follows" },
      ],
    });
    expect(c.result.nodes).toHaveLength(4);
    expect(c.result.edges).toHaveLength(3);
    expect(
      c.deriveDisplayEdges().filter((e) => e.relation === "mutual"),
    ).toHaveLength(1);
    expect(c.deriveDisplayEdges().some((e) => e.relation === "same")).toBe(
      true,
    );
    c.dispose();
  });
  it("only cascades hidden nodes that lose every path to the root", () => {
    const c = new GraphController();
    c.result = graph();
    expect(c.cascadeHiddenAfter("netease:1")).toEqual([
      "netease:1",
      "netease:2",
    ]);
    c.result.edges.push({
      source: "keyword",
      target: "netease:2",
      relation: "hit",
    });
    expect(c.cascadeHiddenAfter("netease:1")).toEqual(["netease:1"]);
    c.dispose();
  });
  it("retains manual identity edges without duplicates and supports removing them", async () => {
    const c = new GraphController();
    c.result = graph();
    const [a, b] = c.result.nodes.slice(1);
    c.addManualEdge(a, b);
    c.addManualEdge(b, a);
    expect(c.result.edges.filter((e) => e.relation === "manual")).toHaveLength(
      1,
    );
    c.removeManualEdge(a.id, b.id);
    expect(c.result.edges.some((e) => e.relation === "manual")).toBe(false);
    await c.persistGraph();
    c.dispose();
  });
  it("restores old graph fields and round-trips expansion/hidden state and unknown metadata", async () => {
    const c = new GraphController();
    const data = {
      ...graph(),
      keywords: { netease: "专属" },
      hidden_ids: ["netease:2"],
      expanded_keys: ["netease:1:follows"],
      interchecked_ids: ["netease:1"],
      expand_prog: {
        "netease:1": {
          followsLoaded: 20,
          followsMore: true,
          followsTotal: 50,
          followersLoaded: 0,
          followersMore: false,
          followersTotal: null,
        },
      },
      custom_metadata: { keep: true },
    };
    useAppStore.setState({
      pendingGraph: {
        id: 1,
        name: "旧图",
        keyword: data.keyword,
        node_count: 2,
        edge_count: 2,
        updated_at: "2026-10-19",
        data,
      } satisfies SavedGraph,
    });
    c.consumePendingGraph();
    c.stopQueuePolling();
    expect(c.graphName).toBe("旧图");
    expect(c.platformKeywords.netease).toBe("专属");
    expect(c.expandProg.get("netease:1")?.followsMore).toBe(true);
    await c.persistGraph();
    const fetch = vi.mocked(globalThis.fetch);
    const call = fetch.mock.calls.find(([url]) => url === "/api/graph/save")!;
    const body = JSON.parse(call[1]!.body as string);
    expect(body.data.custom_metadata).toEqual({ keep: true });
    expect(body.data.hidden_ids).toEqual(["netease:2"]);
    expect(body.data.expanded_keys).toEqual(["netease:1:follows"]);
    c.dispose();
  });
  it("coalesces pending saves and runs the latest snapshot after the in-flight request", async () => {
    const saver = new SerializedGraphSaver(),
      first = deferred<number | null>(),
      calls: string[] = [];
    const a = saver.enqueue(() => {
      calls.push("a");
      return first.promise;
    });
    const b = saver.enqueue(async () => {
      calls.push("b");
      return 2;
    });
    const c = saver.enqueue(async () => {
      calls.push("c");
      return 3;
    });
    expect(calls).toEqual(["a"]);
    first.resolve(1);
    expect(await Promise.all([a, b, c])).toEqual([3, 3, 3]);
    expect(calls).toEqual(["a", "c"]);
  });
  it("consumes all result pages before declaring the queue drained and ignores repeated tasks", async () => {
    const c = new GraphController();
    c.result = graph();
    const tasks = Array.from({ length: 50 }, (_, i) => ({
      id: i + 1,
      platform: "netease",
      uid: "1",
      status: "cancelled",
    }));
    let pages = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          ok(
            url.includes("/results")
              ? ++pages === 1
                ? { results: tasks, cursor: 50, pending: 0, paused: [] }
                : { results: [], cursor: 50, pending: 0, paused: [] }
              : url.includes("/saved")
                ? []
                : { id: 1 },
          ),
        ),
      ),
    );
    vi.spyOn(c, "sleep").mockResolvedValue();
    c.queuePoll.active = true;
    await c.pollQueueLoop();
    expect(pages).toBe(2);
    expect(c.queuePoll.active).toBe(false);
    expect(c.seenTaskIds.size).toBe(50);
    expect(c.applyTaskResult(tasks[0])).toBe(false);
    c.dispose();
  });
  it("does not merge a delayed response or save ID into another graph", async () => {
    const queue = deferred<Response>(),
      save = deferred<Response>();
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        url.includes("/results")
          ? queue.promise
          : url === "/api/graph/save"
            ? save.promise
            : Promise.resolve(ok([])),
      ),
    );
    const c = new GraphController();
    c.result = graph();
    c.queuePoll.active = true;
    const polling = c.pollQueueLoop();
    const saving = c.persistGraph();
    c.beginGraph();
    c.result = { ...graph(), keyword: "other" };
    useAppStore.setState({ activeGraphId: 2 });
    queue.resolve(
      ok({
        results: [
          {
            id: 99,
            platform: "netease",
            uid: "1",
            status: "done",
            result: { nodes: [node("weibo", "999")] },
          },
        ],
        cursor: 99,
        pending: 0,
        paused: [],
      }),
    );
    save.resolve(ok({ id: 1 }));
    await Promise.all([polling, saving]);
    expect(c.result.nodes.some((n) => n.uid === "999")).toBe(false);
    expect(useAppStore.getState().activeGraphId).toBe(2);
    c.dispose();
  });
  it("builds escaped tooltips and preserves frozen/layout behavior", () => {
    const c = new GraphController();
    c.result = graph();
    c.result.nodes[1].nickname = "<script>x</script>";
    expect(c.esc(c.result.nodes[1].nickname)).toBe(
      "&lt;script&gt;x&lt;/script&gt;",
    );
    expect(c.computeLayerPositions(c.result)["netease:1"]).toBeDefined();
    expect(c.buildOption()).toBeTruthy();
    c.dispose();
  });
  it("merges face_same and co_appear edges from matchNodeFaces and renders distinct styles", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("/face/match/node")) {
          return Promise.resolve(
            ok({
              node_id: "netease:1",
              candidate_nodes: 2,
              candidate_faces: 3,
              discovered_edges: [
                {
                  source: "bilibili:3",
                  target: "netease:1",
                  relation: "face_same",
                  confidence: 0.91,
                  evidence: { match_count: 2, reason: "双方主脸高度相似" },
                },
                {
                  source: "netease:1",
                  target: "netease:2",
                  relation: "co_appear",
                  confidence: 0.78,
                  evidence: { hop: 1, reason: "合照同框" },
                },
              ],
            }),
          );
        }
        return Promise.resolve(ok(url.includes("/saved") ? [] : { id: 1 }));
      }),
    );
    const c = new GraphController();
    c.result = {
      ...graph(),
      nodes: [...graph().nodes, node("bilibili", "3", "BiliSelf")],
    };
    c.selected = c.result.nodes[1];
    await c.matchNodeFaces("neighbors");
    expect(c.faceSameCount).toBe(1);
    expect(c.coAppearCount).toBe(1);
    expect(c.expandMsgs["netease:1"]).toContain("面部同人 1");
    expect(c.expandMsgs["netease:1"]).toContain("合照同框 1");
    const opt = c.buildOption() as {
      series?: Array<{
        links?: Array<{ relation?: string; lineStyle?: { color?: string } }>;
      }>;
    };
    const links = opt.series?.[0]?.links || [];
    expect(
      links.find((l) => l.relation === "face_same")?.lineStyle?.color,
    ).toBe(c.FACE_SAME_COLOR);
    expect(
      links.find((l) => l.relation === "co_appear")?.lineStyle?.color,
    ).toBe(c.CO_APPEAR_COLOR);
    c.dispose();
  });
  it("runs scanAndMatchNodeFaces polling job and loads node face thumbnails", async () => {
    let polls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("/face/scan/node")) {
          return Promise.resolve(
            ok({
              job_id: "job123",
              node_id: "netease:1",
              status: "running",
              stage: "正在采集作品…",
            }),
          );
        }
        if (url.includes("/face/scan/jobs/job123")) {
          polls++;
          return Promise.resolve(
            ok({
              job_id: "job123",
              node_id: "netease:1",
              status: "done",
              stage: "扫描与比对完成",
              result: {
                node_id: "netease:1",
                scanned_nodes: 3,
                processed_media: 8,
                new_faces: 4,
                root_faces_count: 2,
                candidate_nodes: 2,
                candidate_faces: 2,
                discovered_edges: [
                  {
                    source: "bilibili:3",
                    target: "netease:1",
                    relation: "face_same",
                    confidence: 0.88,
                    evidence: {
                      reason: "双方主脸一致",
                      matches: [
                        {
                          source_crop_url: "/api/face/crop/aaaaaaaaaaaaaaaaaaaaaaaa",
                          target_crop_url: "/api/face/crop/bbbbbbbbbbbbbbbbbbbbbbbb",
                        },
                      ],
                    },
                  },
                ],
              },
            }),
          );
        }
        if (url.includes("/face/embeddings")) {
          return Promise.resolve(
            ok({
              count: 1,
              faces: [
                {
                  id: 1,
                  node_id: "netease:1",
                  media_hash: "h1",
                  media_url: "",
                  media_type: "avatar",
                  face_index: 0,
                  face_count: 1,
                  is_primary: true,
                  det_score: 0.98,
                  quality_score: 0.9,
                  model_ver: "buffalo_l:w600k_r50",
                  dim: 512,
                  crop_id: "bbbbbbbbbbbbbbbbbbbbbbbb",
                  crop_url: "/api/face/crop/bbbbbbbbbbbbbbbbbbbbbbbb",
                  created_at: "2026-11-29T19:00:00+08:00",
                },
              ],
            }),
          );
        }
        return Promise.resolve(ok(url.includes("/saved") ? [] : { id: 1 }));
      }),
    );
    const c = new GraphController();
    c.sleep = () => Promise.resolve();
    c.result = {
      ...graph(),
      nodes: [...graph().nodes, node("bilibili", "3", "BiliSelf")],
    };
    c.selected = c.result.nodes[1];
    await c.scanAndMatchNodeFaces(true);
    await Promise.resolve();
    expect(polls).toBe(1);
    expect(c.faceSameCount).toBe(1);
    expect(c.expandMsgs["netease:1"]).toContain("扫描完成");
    expect(c.expandMsgs["netease:1"]).toContain("面部同人 1");
    expect(c.selectedFaces).toHaveLength(1);
    c.dispose();
  });
  it("toggles expanding big-V nodes in bulkExpand and expandSelectedNodes with localStorage persistence", async () => {
    const enqueuedPayloads: Array<Array<{ platform: string; uid: string }>> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url === "/api/graph/expand/enqueue") {
          const body = JSON.parse(String(init?.body || "{}"));
          enqueuedPayloads.push(body.items || []);
          return Promise.resolve(
            ok({
              queued: (body.items || []).length,
              duplicates: 0,
              rejected: 0,
              task_ids: (body.items || []).map((_: unknown, idx: number) => idx + 1),
              paused: [],
            }),
          );
        }
        if (url.includes("/graph/expand/results")) {
          return Promise.resolve(ok({ results: [], cursor: 0, pending: 0, paused: [] }));
        }
        return Promise.resolve(ok(url.includes("/saved") ? [] : { id: 1 }));
      }),
    );

    const c = new GraphController();
    c.result = {
      keyword: "test",
      platforms: ["netease", "bilibili"],
      nodes: [
        node("keyword", "test"),
        { ...node("netease", "1", "NormalUser"), fans: 80 },
        { ...node("bilibili", "2", "BigVUser"), fans: 50000, verified: true },
      ],
      edges: [
        { source: "keyword", target: "netease:1", relation: "hit" },
        { source: "keyword", target: "bilibili:2", relation: "hit" },
      ],
    };

    // 默认关闭展开大V：一键展开只入队普通用户
    expect(c.expandBigV).toBe(false);
    await c.bulkExpand();
    c.stopQueuePolling();
    c.bulk.busy = false;
    expect(enqueuedPayloads[0]?.map((x) => x.uid)).toEqual(["1"]);

    // 关闭状态下框选仅大V节点时应提示跳过
    c.setSelectedNodes(["bilibili:2"]);
    await c.expandSelectedNodes();
    expect(enqueuedPayloads).toHaveLength(1);
    expect(c.bulkMsg).toContain("大V/认证账号");

    // 开启展开大V开关并持久化后：一键展开与框选展开均包含大V
    c.setExpandBigV(true);
    expect(localStorage.getItem(c.EXPAND_BIG_V_KEY)).toBe("1");
    await c.expandSelectedNodes();
    c.stopQueuePolling();
    c.bulk.busy = false;
    expect(enqueuedPayloads[1]?.map((x) => x.uid)).toEqual(["2"]);

    // 新控制器实例能恢复持久化开关状态
    const c2 = new GraphController();
    expect(c2.expandBigV).toBe(true);
    c2.dispose();
    c.dispose();
  });
});
