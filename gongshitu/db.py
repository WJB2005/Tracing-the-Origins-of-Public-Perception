"""SQLite 持久化层 —— 对应方案 §6 的五张数据表。

职责：建表（DDL）、连接管理、JSON 字段编解码、事件/派生行/反馈的读写。
五张表：
  event_project      事件主表：一次运行一行，结构化列 + payload（完整事件视图 JSON）
  source_material    来源表：本次采集/检索到的每条资料（等级、发布者、偏差说明）
  fact_claim         事实表：核查后的主张（状态、置信度、证据来源、是否需人工复核）
  narrative_package  叙事包表：每个受众一版可直接使用的叙事产物
  feedback_log       反馈表：发布后收到的评论/纠错建议与处理状态

表间关系：后四张表都以 event_id 关联 event_project（逻辑外键，未建 FK 约束）；
读详情时先取结构化列，再展开 event_project.payload 补全长文本字段。

被谁调用：
  - pipeline._persist → upsert_event / save_derived_rows（写入整次运行结果）；
  - pipeline.build_initial_state → new_id / now_iso（生成主键与时间戳）；
  - api/app.py（列表/详情/反馈接口）与 cli.py（events 子命令）→ 查询与反馈。

数据流：State(dict) --_persist--> 五张表 --查询接口--> 前端 / CLI。
全部使用标准库 sqlite3；写入加锁，读连接启用 Row 工厂。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("gongshitu.db")

# 建表脚本：五张业务表 + 四个按 event_id 的索引，整体由 executescript 一次性执行。
# 为什么不拆成多次 execute：DDL 只有启动时跑一次，整体执行更省往返；IF NOT EXISTS 保证可重复执行。
# 表 1 event_project      事件主表：event_id 为主键，payload 存完整视图 JSON（便于视图字段演进）
# 表 2 source_material    来源表：source_level 为可信等级；credibility_note 记录可能的偏差/局限
# 表 3 fact_claim         事实表：status ∈ 已确认/基本确认/待核实/存在争议/不应传播；
#                         source_ids 为证据来源 ID 的 JSON 数组；human_review 用 0/1 表示待人工复核
# 表 4 narrative_package  叙事包表：一个受众一版；script / visual_plan 均为 JSON 文本
# 表 5 feedback_log       反馈表：misinformation / handled 用 0/1 存布尔（SQLite 无原生 bool）
# 索引都建在 event_id 上：所有查询都按事件聚合，避免 FULL SCAN。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_project (
    event_id       TEXT PRIMARY KEY,
    event_name     TEXT,
    event_type     TEXT,
    user_goal      TEXT,
    target_audiences TEXT,
    status         TEXT,
    created_time   TEXT,
    updated_time   TEXT,
    review_status  TEXT,
    payload        TEXT
);
CREATE TABLE IF NOT EXISTS source_material (
    source_id      TEXT PRIMARY KEY,
    event_id       TEXT,
    title          TEXT,
    url            TEXT,
    source_level   TEXT,
    publisher      TEXT,
    publish_time   TEXT,
    content        TEXT,
    credibility_note TEXT
);
CREATE TABLE IF NOT EXISTS fact_claim (
    claim_id       TEXT PRIMARY KEY,
    event_id       TEXT,
    claim          TEXT,
    status         TEXT,
    confidence     REAL,
    source_ids     TEXT,
    safe_expression TEXT,
    risk_level     TEXT,
    human_review   INTEGER
);
CREATE TABLE IF NOT EXISTS narrative_package (
    package_id     TEXT PRIMARY KEY,
    event_id       TEXT,
    audience       TEXT,
    platform       TEXT,
    narrative_goal TEXT,
    script         TEXT,
    visual_plan    TEXT,
    version        TEXT,
    review_status  TEXT
);
CREATE TABLE IF NOT EXISTS feedback_log (
    feedback_id    TEXT PRIMARY KEY,
    event_id       TEXT,
    platform       TEXT,
    comment        TEXT,
    question_type  TEXT,
    misinformation INTEGER,
    suggested_update TEXT,
    handled        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_source_event ON source_material(event_id);
CREATE INDEX IF NOT EXISTS idx_claim_event ON fact_claim(event_id);
CREATE INDEX IF NOT EXISTS idx_package_event ON narrative_package(event_id);
CREATE INDEX IF NOT EXISTS idx_feedback_event ON feedback_log(event_id);
"""

_lock = threading.RLock()  # 单连接 + 可重入锁：多线程（FastAPI）复用同一 sqlite3 连接时串行化访问
_conn: sqlite3.Connection | None = None  # 进程内单例连接；init_db 可置空以切换数据库路径


def _get_conn(db_path: Path) -> sqlite3.Connection:
    """懒加载并复用全局连接：首次调用时建目录、建表、设置 PRAGMA。

    输入：数据库文件路径。输出：已就绪的连接。
    副作用：创建父目录、执行建表脚本（幂等）。
    注意：本函数不持锁，互斥由调用方（_exec / _query_* / 各写函数）保证。
    """
    global _conn
    if _conn is None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False：允许工作线程复用同一连接，安全性由 _lock 兜底
        _conn = sqlite3.connect(str(db_path), check_same_thread=False)
        _conn.row_factory = sqlite3.Row  # 结果行支持按列名取值，可直接 dict(row)
        _conn.execute("PRAGMA journal_mode=WAL")  # WAL：读写不互相阻塞，适合“执行中回读”
        _conn.executescript(_SCHEMA)  # 建表 + 索引（IF NOT EXISTS，可重复调用）
        _conn.commit()
    return _conn


def init_db(db_path: Path | str) -> None:
    """显式初始化或切换数据库：丢弃旧连接并按新路径重建。

    输入：数据库文件路径。输出：无。
    副作用：关闭旧连接（置空后由 GC 回收）、建目录与建表。
    用途：应用启动、测试夹具与 CLI 切换数据库时调用。
    """
    global _conn
    with _lock:
        if _conn is not None:
            # 显式关闭，避免切换数据库/测试结束时把连接留给 GC 造成文件锁残留
            _conn.close()
            _conn = None
        _get_conn(Path(db_path))


def close_db() -> None:
    """关闭进程级连接（测试/评估结束、切换临时数据库前调用）。"""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


# ------------------------------------------------------------ 底层读写
def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    """执行单条写语句并提交（持锁）。params 一律用占位符绑定，禁止拼接 SQL。"""
    with _lock:
        conn = _get_conn(db_path)
        conn.execute(sql, params)
        conn.commit()


def _query_all(db_path: Path, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """查询多行并转成 dict 列表（持锁）。Row → dict 方便上层直接 JSON 序列化。"""
    with _lock:
        conn = _get_conn(db_path)
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def _query_one(db_path: Path, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    """查询单行；无结果返回 None（复用 _query_all，避免重复加锁逻辑）。"""
    rows = _query_all(db_path, sql, params)
    return rows[0] if rows else None


# ------------------------------------------------------------ JSON 编解码
def _j(value: Any) -> str:
    """序列化为 JSON 文本：ensure_ascii=False 保留中文可读，default=str 兜底 datetime 等类型。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def _uj(value: str | None, default: Any = None) -> Any:
    """反序列化 JSON 文本：None 或解析失败时返回 default，避免脏数据让整个读接口报错。"""
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------ ID / 时间
def now_iso() -> str:
    """本地时区的 ISO 时间（秒级），统一所有 created_time / updated_time 的格式。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    """生成业务主键：前缀-时间戳-6 位随机串。

    时间戳便于人工排序与定位，随机后缀避免同一秒内多次请求撞主键。
    """
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


# ------------------------------------------------------------ events
def upsert_event(db_path: Path, event: dict[str, Any]) -> None:
    """写入/覆盖一条事件主表记录（INSERT ... ON CONFLICT DO UPDATE）。

    输入：event dict；缺省字段用空串，payload 若存在则原样序列化为 JSON。
    输出：无。副作用：写 event_project，单条语句一次提交。
    位置：pipeline 先写“运行中”占位行，结束时用同一 event_id 覆盖为最终结果。
    """
    # payload 列只存 event["payload"] 本身，避免再次嵌套；
    # 调用方没给 payload 时，把“不属于结构化列”的键收进 payload，防止数据丢失
    if "payload" in event:
        stored_payload = event["payload"]
    else:
        cols = {
            "event_id", "event_name", "event_type", "user_goal",
            "target_audiences", "status", "created_time", "updated_time", "review_status",
        }
        stored_payload = {k: v for k, v in event.items() if k not in cols}
    with _lock:
        conn = _get_conn(db_path)
        # upsert 语义：占位行与最终结果共用 event_id；
        # ON CONFLICT 分支不更新 created_time，保留首次创建时间，只刷新更新时间与内容。
        conn.execute(
            """INSERT INTO event_project
               (event_id, event_name, event_type, user_goal, target_audiences,
                status, created_time, updated_time, review_status, payload)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(event_id) DO UPDATE SET
                 event_name=excluded.event_name, event_type=excluded.event_type,
                 user_goal=excluded.user_goal, target_audiences=excluded.target_audiences,
                 status=excluded.status, updated_time=excluded.updated_time,
                 review_status=excluded.review_status, payload=excluded.payload""",
            (
                event.get("event_id", ""),
                event.get("event_name", ""),
                event.get("event_type", ""),
                event.get("user_goal", ""),
                _j(event.get("target_audiences") or []),  # 列表以 JSON 文本落库（SQLite 无数组类型）
                event.get("status", "unknown"),
                event.get("created_time", now_iso()),
                event.get("updated_time", now_iso()),
                event.get("review_status", ""),
                _j(stored_payload),
            ),
        )
        conn.commit()


def get_event(db_path: Path, event_id: str) -> dict[str, Any] | None:
    """按 event_id 读取单条事件，并把 JSON 列还原为 Python 对象。

    输入：db_path、event_id。输出：dict 或 None（不存在）。
    副作用：无（只读）。
    位置：API 详情接口与反馈前置校验；payload 已解码为 dict，调用方可直接展开。
    """
    # SELECT *：单行数据量可控，取全列比维护列清单更省心
    row = _query_one(db_path, "SELECT * FROM event_project WHERE event_id=?", (event_id,))
    if not row:
        return None
    # 这两列都是 JSON 文本，必须解码，否则前端拿到的是字符串而不是数组/对象
    row["target_audiences"] = _uj(row["target_audiences"], [])
    row["payload"] = _uj(row["payload"], {})
    return row


def list_events(db_path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """列出最近的事件（列表页用），按创建时间倒序。

    只 SELECT 列表需要的列：不查 payload，避免为一个列表把完整视图
    （证据、脚本、日志）全部读出来。limit 由调用方负责上限校验。
    """
    rows = _query_all(
        db_path,
        "SELECT event_id, event_name, event_type, status, review_status, "
        "created_time, updated_time FROM event_project ORDER BY created_time DESC LIMIT ?",
        (limit,),
    )
    return rows


# ------------------------------------------------------- derived rows
def save_derived_rows(db_path: Path, event_id: str, state: dict[str, Any]) -> None:
    """把一次运行的派生结果写入 source_material / fact_claim / narrative_package。

    输入：event_id + 运行结束的 state。输出：无。
    副作用：写上述三张表；三表共用一个事务，只 commit 一次。
    位置：pipeline._persist 写完 event_project 之后调用。

    为什么先删后插：同一事件重跑/重试时以最新 state 为准，
    不需要逐行算差异，也不会残留旧行（幂等）。
    """
    with _lock:
        conn = _get_conn(db_path)
        # 清空该事件已有的派生行：每次以本次 state 整批替换
        conn.execute("DELETE FROM source_material WHERE event_id=?", (event_id,))
        conn.execute("DELETE FROM fact_claim WHERE event_id=?", (event_id,))
        conn.execute("DELETE FROM narrative_package WHERE event_id=?", (event_id,))
        # 来源：state 中是 source_* 命名，落表时映射为简化列名
        # （credibility_level → source_level，possible_bias → credibility_note）
        for s in state.get("sources") or []:
            conn.execute(
                """INSERT OR REPLACE INTO source_material
                   (source_id, event_id, title, url, source_level, publisher,
                    publish_time, content, credibility_note)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    s.get("source_id", ""), event_id, s.get("source_title", ""),
                    s.get("source_url", ""), s.get("credibility_level", ""),
                    s.get("publisher", ""), s.get("publish_time", ""),
                    s.get("content_summary", ""), s.get("possible_bias", ""),
                ),
            )
        # 事实主张：source_ids 只保留确实带 id 的证据，避免 None/空串混进 JSON 数组
        for c in state.get("claims") or []:
            conn.execute(
                """INSERT OR REPLACE INTO fact_claim
                   (claim_id, event_id, claim, status, confidence, source_ids,
                    safe_expression, risk_level, human_review)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    c.get("claim_id", ""), event_id, c.get("claim", ""),
                    c.get("status", ""), c.get("confidence", 0.0),
                    _j([e.get("source_id") for e in (c.get("evidence") or []) if e.get("source_id")]),
                    c.get("safe_expression", ""), c.get("risk_level", ""),
                    1 if c.get("need_human_review") else 0,  # 布尔转 0/1：SQLite 无原生 bool
                ),
            )
        # 叙事包：一个受众一版；package_id 用 event_id + 序号，天然唯一，重跑也不会串号
        for i, n in enumerate(state.get("narratives") or []):
            conn.execute(
                """INSERT OR REPLACE INTO narrative_package
                   (package_id, event_id, audience, platform, narrative_goal,
                    script, visual_plan, version, review_status)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    f"{event_id}-NP{i+1}", event_id, n.get("audience", ""),
                    "、".join(state.get("platforms") or []) or "多平台",  # 用户未指定平台时的展示兜底
                    n.get("core_goal", ""),
                    # 60s 结构与行动建议同属“脚本内容”，合并成一个 JSON 便于一起取用
                    _j({"structure_60s": n.get("structure_60s", []), "action_advice": n.get("action_advice", [])}),
                    _j(n.get("visual_forms", [])),  # 视觉形式（信息图/时间线/短视频…）以 JSON 数组保存
                    "v1.0",  # 版本号暂固定；做多版本迭代时再写真实版本
                    state.get("review_decision", ""),  # 随包保存审校结论，前端可直接提示“未审校/需人工”
                ),
            )
        # 三张表在同一个事务里提交：要么整次结果都写入，要么都不写，避免只存一半
        conn.commit()


# ---------------------------------------------------------- feedback
def add_feedback(db_path: Path, event_id: str, fb: dict[str, Any]) -> dict[str, Any]:
    """新增一条反馈（发布后的评论 / 纠错建议）。

    输入：event_id 与 fb（platform/comment/question_type/misinformation/suggested_update）。
    输出：落库后的完整记录（含新生成的 feedback_id），可直接返回给前端。
    副作用：写 feedback_log；handled 初始为 0（待处理）。
    """
    # 先组装完整记录再取 values() 作参数：保证参数顺序与 INSERT 列顺序严格一致
    record = {
        "feedback_id": new_id("FB"),
        "event_id": event_id,
        "platform": fb.get("platform", ""),
        "comment": fb.get("comment", ""),
        "question_type": fb.get("question_type", ""),
        "misinformation": 1 if fb.get("misinformation") else 0,  # 入参可能是 bool/None → 统一成 0/1
        "suggested_update": fb.get("suggested_update", ""),
        "handled": 0,
    }
    _exec(
        db_path,
        """INSERT INTO feedback_log
           (feedback_id, event_id, platform, comment, question_type,
            misinformation, suggested_update, handled)
           VALUES (?,?,?,?,?,?,?,?)""",
        tuple(record.values()),
    )
    return record


def list_feedback(db_path: Path, event_id: str) -> list[dict[str, Any]]:
    """按 event_id 列出反馈，新记录在前，供编辑侧处理纠错。

    feedback_id 内含时间戳，因此按其倒序即近似“时间倒序”。
    """
    return _query_all(
        db_path,
        "SELECT * FROM feedback_log WHERE event_id=? ORDER BY feedback_id DESC",
        (event_id,),
    )
