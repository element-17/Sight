"""
SQLite 建表 DDL 注释规范化与老库安全同步工具

SQLite 原生不提供 `COMMENT ON COLUMN` 元数据目录，但会将 `CREATE TABLE (...)`
内部的 `-- ...` 行内注释原样保存在系统表 `sqlite_master.sql` 中。

本模块确保：
  1. 新库建表时自动去除多余缩进，将表级与字段级中文注释整洁写入 `sqlite_master.sql`。
  2. 老库升级启动时，在不重写表数据、不触发锁表膨胀的前提下，严格校验
     「去注释与空白后的 SQL Token 完全一致」且「内存 SQLite 解析后的 PRAGMA table_info 完全一致」后，
     才幂等地把注释同步到 `sqlite_master.sql`；若老表列顺序曾因 `ALTER TABLE` 不同则自动跳过，零数据损坏风险。
"""
from __future__ import annotations

import re
import sqlite3
import textwrap
from typing import Mapping, Sequence, Union

DDLSpec = Union[str, Sequence[str]]

_CREATE_TABLE_IF_NOT_EXISTS_RE = re.compile(
    r"^\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+",
    re.IGNORECASE,
)
_CREATE_VTABLE_IF_NOT_EXISTS_RE = re.compile(
    r"^\s*CREATE\s+VIRTUAL\s+TABLE\s+IF\s+NOT\s+EXISTS\s+",
    re.IGNORECASE,
)


def format_ddl(ddl: str) -> str:
    """去除 Python 三引号公共缩进与首尾空行，保持建表 DDL 整洁可读。"""
    return textwrap.dedent(ddl).strip()


def normalize_ddl_for_sqlite_master(ddl: str) -> str:
    """将带 IF NOT EXISTS 的建表语句转为 sqlite_master.sql 实际存储形式。"""
    sql = format_ddl(ddl).rstrip(";").strip()
    sql = _CREATE_VTABLE_IF_NOT_EXISTS_RE.sub("CREATE VIRTUAL TABLE ", sql, count=1)
    sql = _CREATE_TABLE_IF_NOT_EXISTS_RE.sub("CREATE TABLE ", sql, count=1)
    return sql


def strip_sql_comments_and_whitespace(sql: str) -> str:
    """
    剥离 SQL 注释（`-- ...` 与 `/* ... */`）并折叠空白与标点周边空格，
    同时严格保留单引号字符串与双引号标识符内部内容，用于语义等价校验。
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # 单引号字符串字面量（保留字面量内大小写与内容，处理 '' 转义）
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        # 双引号标识符（处理 "" 转义）
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        # 行注释 -- ...
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue

        # 块注释 /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue

        if ch.isspace():
            out.append(" ")
        else:
            out.append(ch.lower())
        i += 1

    # 折叠多空格并统一标点前后空白（仅作用于引号外）
    collapsed = _normalize_outside_quotes("".join(out))
    return collapsed.strip()


def _normalize_outside_quotes(sql: str) -> str:
    """仅对引号外区域折叠空白并去除括号/逗号/等号两侧冗余空格。"""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)

    def _flush() -> None:
        if not buf:
            return
        seg = re.sub(r"\s+", " ", "".join(buf))
        seg = re.sub(r"\s*([(),=])\s*", r"\1", seg)
        parts.append(seg)
        buf.clear()

    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            _flush()
            quote = ch
            lit = [ch]
            i += 1
            while i < n:
                lit.append(sql[i])
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        lit.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            parts.append("".join(lit))
            continue
        buf.append(ch)
        i += 1
    _flush()
    return "".join(parts)


def _table_info_signature(conn: sqlite3.Connection, table_name: str) -> list[tuple]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return [tuple(r) for r in rows]


def _verify_ddl_in_memory(
    conn: sqlite3.Connection,
    table_name: str,
    target_sql: str,
    prereq_ddls: Sequence[str] = (),
) -> bool:
    """在独立内存库中解析目标 DDL，确保语法完全有效且 PRAGMA table_info 逐列一致。"""
    live_info = _table_info_signature(conn, table_name)
    if not live_info:
        return False

    mem = sqlite3.connect(":memory:")
    try:
        for pre in prereq_ddls:
            mem.execute(format_ddl(pre))
        mem.execute(target_sql)
        mem_info = _table_info_signature(mem, table_name)
        return mem_info == live_info
    except sqlite3.Error:
        return False
    finally:
        mem.close()


def sync_sqlite_ddl_comments(
    conn: sqlite3.Connection,
    table_ddls: Mapping[str, DDLSpec],
    *,
    prereq_ddls: Mapping[str, Sequence[str]] | None = None,
) -> int:
    """
    安全、幂等地将最新带注释的建表 DDL 同步到已有 SQLite 库的 `sqlite_master.sql`。

    仅当满足以下全部条件时才更新某张表的 `sqlite_master.sql`：
      1. 当前 DDL 与目标带注释 DDL 不完全相同；
      2. 两者剥离注释与空白后的 SQL Token 逐字符一致（保证列顺序、类型、默认值、约束零变化）；
      3. 目标 DDL 在独立内存库中解析成功且 `PRAGMA table_info` 逐列完全一致。

    Returns:
        本次实际补齐/刷新注释的表数量（已同步时直接返回 0，不触碰 writable_schema）。
    """
    existing_rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL"
    ).fetchall()
    existing_sql = {str(r[0]): str(r[1]) for r in existing_rows}

    updates: list[tuple[str, str]] = []
    prereq_map = prereq_ddls or {}

    for table_name, spec in table_ddls.items():
        current_sql = existing_sql.get(table_name)
        if not current_sql:
            continue

        candidates = [spec] if isinstance(spec, str) else list(spec)
        current_norm = strip_sql_comments_and_whitespace(current_sql)

        matched_target: str | None = None
        for cand in candidates:
            target_sql = normalize_ddl_for_sqlite_master(cand)
            if strip_sql_comments_and_whitespace(target_sql) == current_norm:
                matched_target = target_sql
                break

        if matched_target is None or current_sql == matched_target:
            continue

        if not _verify_ddl_in_memory(
            conn,
            table_name,
            matched_target,
            prereq_ddls=prereq_map.get(table_name, ()),
        ):
            continue

        updates.append((table_name, matched_target))

    if not updates:
        return 0

    if conn.in_transaction:
        conn.commit()

    try:
        conn.execute("PRAGMA writable_schema = ON")
        for table_name, target_sql in updates:
            conn.execute(
                "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?",
                (target_sql, table_name),
            )
        sv_row = conn.execute("PRAGMA schema_version").fetchone()
        if sv_row is not None:
            conn.execute(f"PRAGMA schema_version = {int(sv_row[0]) + 1}")
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            conn.execute("PRAGMA writable_schema = RESET")
        except sqlite3.Error:
            pass

    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass

    return len(updates)


def parse_ddl_comments(ddl: str) -> dict[str, Union[str, dict[str, str]]]:
    """
    从建表 DDL 中解析表级注释与字段级行内 `--` 注释，供校验与文档导出使用。

    Returns:
        {"table_comment": str, "columns": {col_name: comment}}
    """
    table_comment = ""
    col_comments: dict[str, str] = {}
    lines = ddl.splitlines()
    for idx, line in enumerate(lines):
        if "--" not in line:
            continue
        code_part, comment_part = line.split("--", 1)
        comment = comment_part.strip()
        if not comment:
            continue
        code_stripped = code_part.strip()
        if idx == 0 or re.match(r"^CREATE\s+(?:VIRTUAL\s+)?TABLE\b", code_stripped, re.IGNORECASE):
            table_comment = comment
            continue
        if re.match(r"^(?:PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|CONSTRAINT)\b", code_stripped, re.IGNORECASE):
            continue
        m = re.match(r'^["`]?([A-Za-z_][A-Za-z0-9_]*)["`]?\b', code_stripped)
        if m:
            col_name = m.group(1)
            # 跳过 FTS5 选项行如 content='intel_chunks'
            if code_stripped.startswith(f"{col_name}="):
                continue
            col_comments[col_name] = comment
    return {"table_comment": table_comment, "columns": col_comments}
