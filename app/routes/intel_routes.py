"""
长期多目标情报库（Intelligence Vault）REST API 路由

路由清单：
  - GET  /intel/overview                      情报库总览统计与检索后端状态（首次空库自动回填既有侧写会话）
  - POST /intel/index/rebuild                 增量/全量同步 FTS5 + 特征词元 + 可选 sqlite-vec 向量索引
  - GET  /intel/search                        三路 RRF 混合检索（FTS5 + IDF 词元 + sqlite-vec / NumPy）
  - GET/POST /intel/entities                  实体档案列表 / 新建实体档案（自动绑定账号与撞库）
  - GET/PATCH/DELETE /intel/entities/<eid>    实体完整活档案工作台详情 / 更新 / 删除
  - POST/DELETE /intel/entities/<eid>/accounts 绑定 / 解绑跨平台账号（同步 same 边）
  - POST /intel/entities/<eid>/claims         手工录入双时态事实判断
  - PATCH /intel/claims/<cid>                 更新事实状态（active / superseded / contradicted / retracted）
  - POST /intel/entities/<eid>/evolve         零 LLM 增量演化核验（比对最新快照与时间线生成 Delta Revision）
  - POST /intel/entities/<eid>/collide        单目标四维自动撞库扫描
  - POST /intel/entities/sync-session/<sid>   将指定 AI 侧写会话同步沉淀为实体活档案
  - GET  /intel/collisions                    全库 / 指定实体的跨目标撞库告警列表
  - POST /intel/collisions/scan               全库批量撞库扫描
  - PATCH /intel/collisions/<cid>             处置碰撞告警（confirmed / dismissed / new；支持一键合并疑似账号）
  - POST /intel/compare                       多目标并排对比矩阵（2~6 个实体）
  - GET  /intel/communities                   真实图谱加权社区发现（隐性圈层聚类）
"""
from __future__ import annotations

from flask import request

from app.routes.common import _error, _result, bp, get_store
from app.services.intel import (
    bootstrap_entities_from_profiles,
    build_entity_detail,
    compare_entities,
    detect_communities,
    enrich_collisions_with_names,
    evolve_entity_from_snapshots,
    get_embedding_status,
    hybrid_search,
    index_entity,
    rebuild_full_index,
    run_all_collisions,
    run_entity_collisions,
    sync_session_to_entity,
)


def _auto_bootstrap_if_needed() -> None:
    """首次访问情报库时，将既有已完成的 agent_profiles 自动沉淀为实体档案（幂等无副作用）。"""
    store = get_store()
    try:
        stats = store.get_intel_stats()
        if int(stats.get("entity_count") or 0) == 0:
            bootstrap_entities_from_profiles(store)
    except Exception:
        pass


# ==================== 总览与索引 ====================


@bp.route("/intel/overview")
def intel_overview():
    try:
        _auto_bootstrap_if_needed()
        store = get_store()
        stats = store.get_intel_stats()
        emb = get_embedding_status(store)
        return _result({"stats": stats, "retrieval": emb})
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/index/rebuild", methods=["POST"])
def intel_index_rebuild():
    body = request.get_json(silent=True) or {}
    try:
        store = get_store()
        bootstrap_entities_from_profiles(store)
        embed = bool(body.get("embed", False))
        max_embed = int(body.get("max_embed_chunks", 200) or 200)
        res = rebuild_full_index(store, embed=embed, max_embed_chunks=max(1, min(1000, max_embed)))
        if body.get("run_collisions", True):
            res["collisions"] = run_all_collisions(store)
        res["stats"] = store.get_intel_stats()
        return _result(res)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/search")
def intel_search():
    q = str(request.args.get("q") or "").strip()
    entity_id = str(request.args.get("entity_id") or "").strip() or None
    platform = str(request.args.get("platform") or "").strip() or None
    uid = str(request.args.get("uid") or "").strip() or None
    src_raw = str(request.args.get("source_types") or "").strip()
    source_types = [s.strip() for s in src_raw.split(",") if s.strip()] if src_raw else None
    try:
        limit = max(1, min(60, int(request.args.get("limit", 24) or 24)))
    except ValueError:
        limit = 24
    try:
        store = get_store()
        if int(store.get_intel_stats().get("chunk_count") or 0) == 0:
            bootstrap_entities_from_profiles(store)
            rebuild_full_index(store, embed=False)
        res = hybrid_search(
            store,
            q,
            entity_id=entity_id,
            platform=platform,
            uid=uid,
            source_types=source_types,
            limit=limit,
        )
        return _result(res)
    except Exception as e:
        return _error(str(e))


# ==================== Entity 实体活档案 ====================


@bp.route("/intel/entities")
def intel_entities_list():
    status = str(request.args.get("status") or "active").strip()
    watchlist_only = str(request.args.get("watchlist") or "").strip().lower() in ("1", "true", "yes")
    try:
        _auto_bootstrap_if_needed()
        store = get_store()
        items = store.list_entities(status=status, watchlist_only=watchlist_only)
        return _result(items)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities", methods=["POST"])
def intel_entities_create():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return _error("请提供实体名称 (name)", http_status=400)
    try:
        store = get_store()
        accounts_input: list[dict] = []
        raw_accounts = body.get("accounts")
        if isinstance(raw_accounts, list):
            accounts_input.extend(a for a in raw_accounts if isinstance(a, dict))
        raw_uids = body.get("uids")
        if isinstance(raw_uids, dict):
            for pid, u in raw_uids.items():
                if str(pid).strip() and str(u).strip():
                    accounts_input.append({"platform": str(pid).strip(), "uid": str(u).strip()})

        ent = store.create_entity(
            name,
            aliases=body.get("aliases") if isinstance(body.get("aliases"), list) else [],
            tags=body.get("tags") if isinstance(body.get("tags"), list) else [],
            headline=str(body.get("headline") or ""),
            notes=str(body.get("notes") or ""),
            watchlist=bool(body.get("watchlist", False)),
            accounts=accounts_input,
        )
        index_entity(store, ent["id"], embed=bool(body.get("embed", False)))
        if body.get("run_collisions", True):
            run_entity_collisions(store, ent["id"])
        return _result(build_entity_detail(store, ent["id"]))
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>")
def intel_entity_detail(entity_id):
    try:
        store = get_store()
        detail = build_entity_detail(store, entity_id)
        if detail is None:
            return _error("实体档案不存在", http_status=404)
        return _result(detail)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>", methods=["PATCH"])
def intel_entity_update(entity_id):
    body = request.get_json(silent=True) or {}
    try:
        store = get_store()
        if not store.get_entity(entity_id):
            return _error("实体档案不存在", http_status=404)
        allowed = {
            k: body[k]
            for k in ("name", "aliases", "tags", "headline", "notes", "watchlist", "status", "avatar_url")
            if k in body
        }
        store.update_entity(entity_id, **allowed)
        index_entity(store, entity_id, embed=False)
        return _result(build_entity_detail(store, entity_id))
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>", methods=["DELETE"])
def intel_entity_delete(entity_id):
    try:
        store = get_store()
        if store.delete_entity(entity_id):
            return _result({"id": entity_id, "deleted": True})
        return _error("实体档案不存在", http_status=404)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>/accounts", methods=["POST"])
def intel_entity_bind_account(entity_id):
    body = request.get_json(silent=True) or {}
    platform = str(body.get("platform") or "").strip()
    uid = str(body.get("uid") or "").strip()
    if not platform or not uid:
        return _error("请提供 platform 和 uid", http_status=400)
    try:
        store = get_store()
        if not store.get_entity(entity_id):
            return _error("实体档案不存在", http_status=404)
        store.bind_entity_account(
            entity_id,
            platform,
            uid,
            nickname=str(body.get("nickname") or ""),
            avatar_url=str(body.get("avatar_url") or ""),
            source=str(body.get("source") or "manual"),
            confidence=float(body.get("confidence", 1.0) or 1.0),
        )
        index_entity(store, entity_id, embed=False)
        if body.get("run_collisions", True):
            run_entity_collisions(store, entity_id)
        return _result(build_entity_detail(store, entity_id))
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>/accounts", methods=["DELETE"])
def intel_entity_unbind_account(entity_id):
    body = request.get_json(silent=True) or {}
    platform = str(body.get("platform") or request.args.get("platform") or "").strip()
    uid = str(body.get("uid") or request.args.get("uid") or "").strip()
    if not platform or not uid:
        return _error("请提供 platform 和 uid", http_status=400)
    try:
        store = get_store()
        if not store.get_entity(entity_id):
            return _error("实体档案不存在", http_status=404)
        store.unbind_entity_account(entity_id, platform, uid)
        return _result(build_entity_detail(store, entity_id))
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>/claims", methods=["POST"])
def intel_entity_add_claim(entity_id):
    body = request.get_json(silent=True) or {}
    statement = str(body.get("statement") or "").strip()
    if not statement:
        return _error("事实陈述 statement 不能为空", http_status=400)
    try:
        store = get_store()
        if not store.get_entity(entity_id):
            return _error("实体档案不存在", http_status=404)
        claim = store.upsert_entity_claim(
            entity_id,
            dimension=str(body.get("dimension") or "general"),
            fact_key=str(body.get("fact_key") or ""),
            statement=statement,
            confidence=str(body.get("confidence") or "high"),
            evidence_ids=body.get("evidence_ids") if isinstance(body.get("evidence_ids"), list) else [],
        )
        index_entity(store, entity_id, embed=False)
        return _result({"claim": claim, "entity": build_entity_detail(store, entity_id)})
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/claims/<claim_id>", methods=["PATCH"])
def intel_claim_update(claim_id):
    body = request.get_json(silent=True) or {}
    status = str(body.get("status") or "").strip()
    if not status:
        return _error("请提供 status", http_status=400)
    try:
        store = get_store()
        updated = store.update_claim_status(
            claim_id,
            status,
            confidence=body.get("confidence"),
        )
        if not updated:
            return _error("事实条目不存在", http_status=404)
        return _result(updated)
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>/evolve", methods=["POST"])
def intel_entity_evolve(entity_id):
    body = request.get_json(silent=True) or {}
    try:
        store = get_store()
        res = evolve_entity_from_snapshots(
            store,
            entity_id,
            run_collisions=bool(body.get("run_collisions", True)),
            embed=bool(body.get("embed", False)),
        )
        res["entity"] = build_entity_detail(store, entity_id)
        return _result(res)
    except KeyError:
        return _error("实体档案不存在", http_status=404)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/<entity_id>/collide", methods=["POST"])
def intel_entity_collide(entity_id):
    try:
        store = get_store()
        if not store.get_entity(entity_id):
            return _error("实体档案不存在", http_status=404)
        res = run_entity_collisions(store, entity_id)
        res["collisions"] = enrich_collisions_with_names(store, res["collisions"])
        return _result(res)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/entities/sync-session/<session_id>", methods=["POST"])
def intel_sync_session(session_id):
    body = request.get_json(silent=True) or {}
    try:
        store = get_store()
        ent = sync_session_to_entity(
            store,
            session_id,
            entity_id=body.get("entity_id") or None,
            run_collisions=bool(body.get("run_collisions", True)),
            embed=bool(body.get("embed", False)),
        )
        if not ent:
            return _error("侧写会话不存在", http_status=404)
        return _result(build_entity_detail(store, ent["id"]))
    except Exception as e:
        return _error(str(e))


# ==================== 跨目标碰撞台 / 对比矩阵 / 社区聚类 ====================


@bp.route("/intel/collisions")
def intel_collisions_list():
    entity_id = str(request.args.get("entity_id") or "").strip() or None
    session_id = str(request.args.get("session_id") or "").strip() or None
    status = str(request.args.get("status") or "all").strip()
    collision_type = str(request.args.get("collision_type") or "all").strip()
    try:
        limit = max(1, min(200, int(request.args.get("limit", 100) or 100)))
    except ValueError:
        limit = 100
    try:
        _auto_bootstrap_if_needed()
        store = get_store()
        if session_id and not entity_id:
            ent = store.find_entity_by_session(session_id)
            if not ent:
                return _result({"entity_id": "", "collisions": []})
            entity_id = ent["id"]
        rows = store.list_entity_collisions(
            entity_id=entity_id,
            status=status,
            collision_type=collision_type,
            limit=limit,
        )
        enriched = enrich_collisions_with_names(store, rows)
        if session_id:
            return _result({"entity_id": entity_id, "collisions": enriched})
        return _result(enriched)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/collisions/scan", methods=["POST"])
def intel_collisions_scan():
    try:
        store = get_store()
        bootstrap_entities_from_profiles(store)
        res = run_all_collisions(store)
        return _result(res)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/collisions/<int:collision_id>", methods=["PATCH"])
def intel_collision_update(collision_id: int):
    body = request.get_json(silent=True) or {}
    status = str(body.get("status") or "").strip()
    merge_account = bool(body.get("merge_account", False))
    if not status:
        return _error("请提供 status (confirmed / dismissed / new)", http_status=400)
    try:
        store = get_store()
        updated = store.update_collision_status(collision_id, status)
        if not updated:
            return _error("碰撞告警不存在", http_status=404)

        merged_entity = None
        if (
            merge_account
            and status == "confirmed"
            and updated.get("target_type") == "node"
            and str(updated.get("entity_b") or "").startswith("node:")
        ):
            nd = (updated.get("evidence") or {}).get("node") or {}
            pid = str(nd.get("platform") or "").strip()
            uid = str(nd.get("uid") or "").strip()
            if pid and uid and store.get_entity(updated["entity_a"]):
                store.bind_entity_account(
                    updated["entity_a"],
                    pid,
                    uid,
                    nickname=str(nd.get("nickname") or ""),
                    avatar_url=str(nd.get("avatar_url") or ""),
                    source="collision_confirm",
                    confidence=float(updated.get("score") or 0.8),
                )
                index_entity(store, updated["entity_a"], embed=False)
                merged_entity = build_entity_detail(store, updated["entity_a"])

        enriched = enrich_collisions_with_names(store, [updated])[0]
        return _result({"collision": enriched, "merged_entity": merged_entity})
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/compare", methods=["POST"])
def intel_compare():
    body = request.get_json(silent=True) or {}
    entity_ids = body.get("entity_ids")
    if not isinstance(entity_ids, list):
        return _error("请提供 entity_ids 数组（2~6 个实体 ID）", http_status=400)
    try:
        store = get_store()
        return _result(compare_entities(store, entity_ids))
    except ValueError as e:
        return _error(str(e), http_status=400)
    except Exception as e:
        return _error(str(e))


@bp.route("/intel/communities")
def intel_communities():
    try:
        min_size = max(2, min(10, int(request.args.get("min_size", 2) or 2)))
    except ValueError:
        min_size = 2
    try:
        _auto_bootstrap_if_needed()
        store = get_store()
        return _result(detect_communities(store, min_size=min_size))
    except Exception as e:
        return _error(str(e))
