"""明鉴清源 · 数据层：案件、批次、材料、快照、段落、主张、证据、出处关系、失真、工具调用、评审动作。

设计约束（来自设计文档）：
* 快照与批次**不可变**：新证据进入新批次，历史结论保留；
* 原文快照**私下保存**（私有目录，不经 Web 暴露），页面只展示必要摘录；
* 摘要与原文分开保存：摘要默认只作线索（`materials.is_abstract=1`）。

职责：把"一次可核查的具体说法"及其全部来源材料持久化到 SQLite，
并把原文正文写到私有快照目录，形成"数据库存元数据 + 文件存原文"的组合。

被谁调用：`mingjian.service`（业务门面）、`mingjian.agents`（写证据与日志）、
`mingjian.tools`（读写快照）、`mingjian.report`（生成档案）。

数据流：
  入库：材料 → materials → snapshots（正文落文件、元数据入库）→ paragraphs（带 start/end 偏移）
  → claims（原子主张）→ evidence（主张 ↔ 段落偏移）→ relations / distortions
  → tool_calls / agent_log / review_actions（过程留痕）。
  出库：以上各表的查询方法，供报告与前端展示；展示层只取必要摘录，不直接暴露原文文件。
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

logger = logging.getLogger("mingjian.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id      TEXT PRIMARY KEY,
    title        TEXT,
    question     TEXT,              -- 待核实说法 / 事件问题
    scope_time   TEXT,              -- 适用时间范围
    scope_area   TEXT,              -- 适用范围
    status       TEXT,              -- draft / investigating / done / needs_review
    options      TEXT,              -- 高级选项（联网补查、预算等）
    active_batch TEXT,
    created_time TEXT,
    updated_time TEXT
);
CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT PRIMARY KEY,
    case_id      TEXT,
    seq          INTEGER,
    reason       TEXT,              -- initial / supplement / correction
    note         TEXT,
    status       TEXT,
    created_time TEXT
);
CREATE TABLE IF NOT EXISTS materials (
    material_id    TEXT PRIMARY KEY,
    case_id        TEXT,
    batch_id       TEXT,
    kind           TEXT,            -- text / url / abstract（摘要线索）
    title          TEXT,
    url            TEXT,
    submitted_text TEXT,
    is_abstract    INTEGER,
    submitted_time TEXT,
    snapshot_id    TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    case_id     TEXT,
    material_id TEXT,
    batch_id    TEXT,
    url         TEXT,
    title       TEXT,
    publisher   TEXT,
    publish_time TEXT,
    fetch_time  TEXT,
    status      TEXT,               -- ok / unreachable / http_error / empty / manual
    error       TEXT,
    text_path   TEXT,               -- 私有快照文件
    text_len    INTEGER,
    para_count  INTEGER,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS paragraphs (
    snapshot_id  TEXT,
    paragraph_id TEXT,
    idx          INTEGER,
    start        INTEGER,
    end          INTEGER,
    text         TEXT,
    PRIMARY KEY (snapshot_id, paragraph_id)
);
CREATE TABLE IF NOT EXISTS claims (
    claim_id    TEXT PRIMARY KEY,
    case_id     TEXT,
    batch_id    TEXT,
    seq         INTEGER,
    text        TEXT,
    subject     TEXT,   -- 主体
    action      TEXT,   -- 行为
    time_ref    TEXT,   -- 时间
    place       TEXT,   -- 地点
    quantity    TEXT,   -- 数量
    scope       TEXT,   -- 范围
    conditions  TEXT,   -- 前提条件
    parent_id   TEXT,   -- 复合说法的父主张
    created_time TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id  TEXT PRIMARY KEY,
    claim_id     TEXT,
    case_id      TEXT,
    batch_id     TEXT,
    snapshot_id  TEXT,
    paragraph_id TEXT,
    start        INTEGER,
    end          INTEGER,
    quote        TEXT,
    quote_ok     INTEGER,           -- 程序定位校验结果
    verify_note  TEXT,
    judgement    TEXT,              -- support / refute / distort / absent / conflict
    reason       TEXT,
    independent_cluster TEXT,       -- 独立性聚类标识
    weight       REAL,
    created_time TEXT
);
CREATE TABLE IF NOT EXISTS relations (
    relation_id   TEXT PRIMARY KEY,
    case_id       TEXT,
    batch_id      TEXT,
    from_snapshot TEXT,
    to_snapshot   TEXT,
    kind          TEXT,             -- repost / quote / link / candidate_same_source
    confidence    REAL,
    basis         TEXT,
    note          TEXT,
    created_time  TEXT
);
CREATE TABLE IF NOT EXISTS distortions (
    distortion_id TEXT PRIMARY KEY,
    case_id       TEXT,
    batch_id      TEXT,
    claim_id      TEXT,
    category      TEXT,             -- range_expand / condition_omit / cumulative_vs_new / old_news / under_investigation_as_confirmed
    detail        TEXT,
    source_quote  TEXT,
    claimed_text  TEXT,
    severity      TEXT,
    need_human    INTEGER,
    created_time  TEXT
);
CREATE TABLE IF NOT EXISTS tool_calls (
    call_id       TEXT PRIMARY KEY,
    case_id       TEXT,
    batch_id      TEXT,
    agent         TEXT,
    tool          TEXT,
    params        TEXT,
    ok            INTEGER,
    result_summary TEXT,
    error         TEXT,
    cost_units    REAL,
    created_time  TEXT
);
CREATE TABLE IF NOT EXISTS agent_log (
    log_id      TEXT PRIMARY KEY,
    case_id     TEXT,
    batch_id    TEXT,
    seq         INTEGER,
    agent       TEXT,
    action      TEXT,
    detail      TEXT,
    created_time TEXT
);
CREATE TABLE IF NOT EXISTS review_actions (
    action_id   TEXT PRIMARY KEY,
    case_id     TEXT,
    batch_id    TEXT,
    claim_id    TEXT,
    reviewer    TEXT,
    decision    TEXT,               -- approve / rework / human
    reason      TEXT,
    created_time TEXT
);
CREATE INDEX IF NOT EXISTS idx_para_snap ON paragraphs(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_claim_case ON claims(case_id, batch_id);
CREATE INDEX IF NOT EXISTS idx_ev_claim ON evidence(claim_id);
CREATE INDEX IF NOT EXISTS idx_rel_case ON relations(case_id);
CREATE INDEX IF NOT EXISTS idx_mat_case ON materials(case_id, batch_id);
"""


def now_iso() -> str:
    """当前带时区的 ISO 时间串（秒级精度），用于所有 created_time / fetch_time 字段。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    """生成业务主键：前缀-时间戳-6 位随机串。

    用"时间可读 + 随机后缀"而非自增，便于日志排查，也避免多进程同时写入时主键冲突。
    """
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


def _j(value: Any) -> str:
    """把任意对象序列化成 JSON 文本（保留中文；无法序列化的类型退化为 str）。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def _uj(value: str | None, default: Any = None) -> Any:
    """把库里的 JSON 文本反序列化；空值或坏数据时返回 default，避免查询因脏数据报错。"""
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class Store:
    """SQLite 存储 + 私有快照目录。

    一个实例即一个数据库连接（WAL 模式、可跨线程），额外维护一个快照根目录。
    关键约定：
      * 批次与快照只增不改，保证任何结论都能回到当时的材料状态；
      * 正文写文件、元数据写库，二者用 text_path 关联；
      * 对外只返回 dict，不暴露 sqlite3.Row，降低上层耦合。
    """

    def __init__(self, db_path: str | Path, snapshots_dir: str | Path):
        """记录路径并立即建库建表。

        输入：db_path 数据库文件路径，snapshots_dir 私有快照根目录。
        副作用：创建目录、打开连接、执行建表脚本（幂等）。
        """
        self.db_path = Path(db_path)
        self.snapshots_dir = Path(snapshots_dir)
        self._lock = threading.RLock()  # 连接被多线程复用时，用它串行化写操作
        self._conn: sqlite3.Connection | None = None
        self.init_db()

    # ------------------------------------------------------------ 基础
    def init_db(self) -> None:
        """确保数据库目录与快照目录存在，并执行建表脚本。

        副作用：mkdir + executescript（全部使用 IF NOT EXISTS，可反复调用）。
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        conn.executescript(SCHEMA)
        conn.commit()

    def _connect(self) -> sqlite3.Connection:
        """惰性建立并复用唯一连接。

        check_same_thread=False 允许跨线程复用同一连接（配合 _lock 串行化写）；
        WAL 模式让读操作不被写阻塞，适合"边调查边展示"的场景。
        """
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row  # 行可按列名访问，后续统一转 dict
            self._conn.execute("PRAGMA journal_mode=WAL")
        return self._conn

    def _exec(self, sql: str, params: tuple = ()) -> None:
        """执行单条写语句并提交（加锁，避免多线程交叉写）。"""
        with self._lock:
            conn = self._connect()
            conn.execute(sql, params)
            conn.commit()

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        """执行查询并把所有行转成 dict 列表。"""
        with self._lock:
            conn = self._connect()
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        """执行查询并只取第一行；无结果返回 None。"""
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ------------------------------------------------------------ 案件
    def create_case(
        self,
        question: str,
        title: str = "",
        scope_time: str = "",
        scope_area: str = "",
        options: dict | None = None,
    ) -> dict:
        """创建案件，并顺带建立首个批次。

        输入：question 待核实说法、title 标题、scope_time/scope_area 时地范围、options 调查选项。
        输出：创建后的案件 dict（active_batch 已指向初始批次）。
        副作用：写 cases 与 batches 表，并更新案件状态为 investigating。
        在流程中的位置：`MingjianService.create_case` 调用，是所有后续数据的根。
        """
        case_id = new_id("MJ")
        now = now_iso()
        self._exec(
            """INSERT INTO cases (case_id, title, question, scope_time, scope_area, status,
                                  options, active_batch, created_time, updated_time)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (case_id, title or question[:40], question, scope_time, scope_area,  # 标题缺省取问题前 40 字，保证列表有可显示文本
             "draft", _j(options or {}), "", now, now),
        )
        # 每个案件一定伴随一个初始批次：批次是"结论版本"的边界
        batch = self.create_batch(case_id, reason="initial", note="首次调查")
        self.update_case(case_id, active_batch=batch["batch_id"], status="investigating")
        case = self.get_case(case_id)
        assert case is not None
        return case

    def get_case(self, case_id: str) -> dict | None:
        """读取单个案件；options 字段自动从 JSON 反序列化为 dict。"""
        row = self._one("SELECT * FROM cases WHERE case_id=?", (case_id,))
        if row:
            row["options"] = _uj(row["options"], {})
        return row

    def update_case(self, case_id: str, **fields: Any) -> None:
        """按字段白名单更新案件（status / active_batch / options 等）。

        只允许更新业务字段，禁止外部改 case_id、created_time 这类关键列；
        options 落库前统一序列化为 JSON。
        """
        allowed = {"title", "question", "scope_time", "scope_area", "status", "options", "active_batch"}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue  # 白名单之外的字段直接忽略，防止注入或误改
            sets.append(f"{key}=?")
            params.append(_j(value) if key == "options" else value)
        sets.append("updated_time=?")  # 任何更新都刷新 updated_time，列表排序依赖它
        params.append(now_iso())
        params.append(case_id)
        self._exec(f"UPDATE cases SET {', '.join(sets)} WHERE case_id=?", tuple(params))

    def list_cases(self, limit: int = 50, q: str = "") -> list[dict]:
        """列出案件摘要（不含 options），支持按标题/问题模糊搜索。

        输入：limit 条数上限，q 关键字（空则不过滤）。
        输出：按创建时间倒序的摘要列表。
        """
        if q:
            like = f"%{q}%"
            return self._all(
                """SELECT case_id, title, question, status, created_time, updated_time
                   FROM cases WHERE title LIKE ? OR question LIKE ?
                   ORDER BY created_time DESC LIMIT ?""",
                (like, like, limit),
            )
        return self._all(
            """SELECT case_id, title, question, status, created_time, updated_time
               FROM cases ORDER BY created_time DESC LIMIT ?""",
            (limit,),
        )

    def case_stats(self, case_id: str) -> dict:
        """统计一个案件各类数据的条数（列表页/详情页角标用）。

        输出：materials / snapshots / claims / evidence / relations / distortions /
              tool_calls / batches 的计数。
        说明：逐个 COUNT 换来"一次请求拿全统计"，在本地 SQLite 规模下完全够用。
        """
        def count(sql: str) -> int:
            row = self._one(sql, (case_id,))
            return int(row["n"]) if row else 0
        return {
            "materials": count("SELECT COUNT(*) n FROM materials WHERE case_id=?"),
            "snapshots": count("SELECT COUNT(*) n FROM snapshots WHERE case_id=?"),
            "claims": count("SELECT COUNT(*) n FROM claims WHERE case_id=?"),
            "evidence": count("SELECT COUNT(*) n FROM evidence WHERE case_id=?"),
            "relations": count("SELECT COUNT(*) n FROM relations WHERE case_id=?"),
            "distortions": count("SELECT COUNT(*) n FROM distortions WHERE case_id=?"),
            "tool_calls": count("SELECT COUNT(*) n FROM tool_calls WHERE case_id=?"),
            "batches": count("SELECT COUNT(*) n FROM batches WHERE case_id=?"),
        }

    # ------------------------------------------------------------ 批次
    def create_batch(self, case_id: str, reason: str = "initial", note: str = "") -> dict:
        """为案件新建一个批次（结论版本）。

        输入：reason（initial / supplement / correction）、note 备注。
        输出：新建批次 dict（含自增的 seq）。
        副作用：写 batches 表。
        设计意图：补充与纠错都开新批次而不是改旧数据——历史结论必须可回看、可对比。
        """
        row = self._one("SELECT COALESCE(MAX(seq),0) s FROM batches WHERE case_id=?", (case_id,))
        seq = int(row["s"]) + 1 if row else 1  # seq 在案件内单调递增，保证版本顺序稳定
        batch_id = new_id("B")
        self._exec(
            """INSERT INTO batches (batch_id, case_id, seq, reason, note, status, created_time)
               VALUES (?,?,?,?,?,?,?)""",
            (batch_id, case_id, seq, reason, note, "open", now_iso()),  # 新批次初始为 open：材料写入中
        )
        batch = self.get_batch(batch_id)
        assert batch is not None
        return batch

    def get_batch(self, batch_id: str) -> dict | None:
        """读取单个批次；不存在返回 None。"""
        return self._one("SELECT * FROM batches WHERE batch_id=?", (batch_id,))

    def list_batches(self, case_id: str) -> list[dict]:
        """按 seq 升序列出案件的所有批次（旧 → 新），便于取"上一版"做对比。"""
        return self._all("SELECT * FROM batches WHERE case_id=? ORDER BY seq", (case_id,))

    def close_batch(self, batch_id: str, status: str = "closed") -> None:
        """关闭批次：表示该版本的材料与结论已定稿（批次内容其后不再改动）。"""
        self._exec("UPDATE batches SET status=? WHERE batch_id=?", (status, batch_id))

    # ------------------------------------------------------------ 材料
    def add_material(
        self,
        case_id: str,
        batch_id: str,
        kind: str,
        title: str = "",
        url: str = "",
        submitted_text: str = "",
        is_abstract: bool = False,
    ) -> dict:
        """登记一条材料（正文/链接/摘要线索），此时尚未生成快照。

        输入：kind（text / url / abstract）、title、url、用户提交文本、是否摘要。
        输出：新建材料 dict（snapshot_id 为空，抓取成功后再回填）。
        副作用：写 materials 表。
        说明：is_abstract=1 的材料只作线索，不能作为原始证据被引用。
        """
        material_id = new_id("M")
        self._exec(
            """INSERT INTO materials (material_id, case_id, batch_id, kind, title, url,
                                      submitted_text, is_abstract, submitted_time, snapshot_id)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (material_id, case_id, batch_id, kind, title, url, submitted_text,
             1 if is_abstract else 0, now_iso(), ""),  # SQLite 无布尔类型，统一存 0/1
        )
        material = self.get_material(material_id)
        assert material is not None
        return material

    def get_material(self, material_id: str) -> dict | None:
        """读取单条材料；不存在返回 None。"""
        return self._one("SELECT * FROM materials WHERE material_id=?", (material_id,))

    def list_materials(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """列出材料：指定 batch_id 时只看该批次，否则看全案件。

        批次过滤是"版本隔离"的基础：不同批次的材料互不混淆。
        """
        if batch_id:
            return self._all(
                "SELECT * FROM materials WHERE case_id=? AND batch_id=? ORDER BY submitted_time",
                (case_id, batch_id),
            )
        return self._all("SELECT * FROM materials WHERE case_id=? ORDER BY submitted_time", (case_id,))

    def link_material_snapshot(self, material_id: str, snapshot_id: str) -> None:
        """把材料与已生成的快照关联起来（一材料对应一快照）。"""
        self._exec("UPDATE materials SET snapshot_id=? WHERE material_id=?", (snapshot_id, material_id))

    # ------------------------------------------------------------ 快照
    def snapshot_path(self, case_id: str, snapshot_id: str) -> Path:
        """计算快照正文的落盘路径：<快照根>/<案件>/<快照>.txt。

        副作用：确保案件子目录存在。
        安全设计：正文只落在私有目录，不进数据库、也不由 Web 直接暴露；
        展示层只取必要摘录，防止整篇原文被随意转载。
        """
        folder = self.snapshots_dir / case_id
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{snapshot_id}.txt"

    def add_snapshot(
        self,
        case_id: str,
        material_id: str,
        batch_id: str,
        text: str,
        status: str = "ok",
        url: str = "",
        title: str = "",
        publisher: str = "",
        publish_time: str = "",
        error: str = "",
        note: str = "",
    ) -> dict:
        """保存快照：正文写入私有目录，元数据入库（快照不可变）。

        输入：来源文本与元数据（url/title/publisher/publish_time），
              以及抓取状态 status（ok / unreachable / http_error / empty / manual）。
        输出：新建快照 dict。
        副作用：写一个 .txt 文件 + 写 snapshots 表。
        说明：抓取失败也会落一条记录（正文为空、带 error），
        这样"试过但没拿到"本身也是可追溯的过程事实。
        """
        snapshot_id = new_id("SNAP")
        path = self.snapshot_path(case_id, snapshot_id)
        path.write_text(text or "", encoding="utf-8")  # 先落正文：即使后续入库失败，文件仍可追查
        self._exec(
            """INSERT INTO snapshots (snapshot_id, case_id, material_id, batch_id, url, title,
                                      publisher, publish_time, fetch_time, status, error,
                                      text_path, text_len, para_count, note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (snapshot_id, case_id, material_id, batch_id, url, title, publisher, publish_time,
             now_iso(), status, error, str(path), len(text or ""), 0, note),  # para_count 先置 0，切段后回填
        )
        snap = self.get_snapshot(snapshot_id)
        assert snap is not None
        return snap

    def get_snapshot(self, snapshot_id: str) -> dict | None:
        """读取单个快照的元数据（不含正文）；不存在返回 None。"""
        return self._one("SELECT * FROM snapshots WHERE snapshot_id=?", (snapshot_id,))

    def list_snapshots(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """列出快照元数据；指定 batch_id 时只看该批次。"""
        if batch_id:
            return self._all(
                "SELECT * FROM snapshots WHERE case_id=? AND batch_id=? ORDER BY fetch_time",
                (case_id, batch_id),
            )
        return self._all("SELECT * FROM snapshots WHERE case_id=? ORDER BY fetch_time", (case_id,))

    def load_snapshot_text(self, snapshot_id: str) -> str:
        """按 text_path 读取快照正文。

        输出：正文文本；快照不存在或文件丢失时返回空串（调用方按"无正文"处理），
        从而让"文件被清理"这种异常退化为止损而不是崩溃。
        """
        snap = self.get_snapshot(snapshot_id)
        if not snap:
            return ""
        path = Path(snap["text_path"])
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def set_para_count(self, snapshot_id: str, count: int) -> None:
        """回填快照的段落数（供列表快速展示，不必再查 paragraphs 表）。"""
        self._exec("UPDATE snapshots SET para_count=? WHERE snapshot_id=?", (count, snapshot_id))

    # ------------------------------------------------------------ 段落
    def add_paragraphs(self, snapshot_id: str, paragraphs: list[dict]) -> None:
        """批量写入一个快照的段落，并回填段落数。

        输入：paragraphs 列表，每项含 paragraph_id / idx / start / end / text。
        副作用：写 paragraphs 表 + 更新 snapshots.para_count。
        说明：start/end 是段落在原文中的字符偏移，证据定位完全依赖它们；
        INSERT OR REPLACE 让重复切段是幂等的（同一快照重切不会报主键冲突）。
        """
        with self._lock:
            conn = self._connect()
            conn.executemany(
                """INSERT OR REPLACE INTO paragraphs (snapshot_id, paragraph_id, idx, start, end, text)
                   VALUES (?,?,?,?,?,?)""",
                [
                    (snapshot_id, p["paragraph_id"], p["idx"], p["start"], p["end"], p["text"])
                    for p in paragraphs
                ],
            )
            conn.commit()
        self.set_para_count(snapshot_id, len(paragraphs))

    def list_paragraphs(self, snapshot_id: str) -> list[dict]:
        """按原文顺序列出某快照的全部段落（带 start/end 偏移）。"""
        return self._all(
            "SELECT * FROM paragraphs WHERE snapshot_id=? ORDER BY idx", (snapshot_id,)
        )

    def get_paragraph(self, snapshot_id: str, paragraph_id: str) -> dict | None:
        """读取指定段落；不存在返回 None。"""
        return self._one(
            "SELECT * FROM paragraphs WHERE snapshot_id=? AND paragraph_id=?",
            (snapshot_id, paragraph_id),
        )

    # ------------------------------------------------------------ 主张
    def add_claim(
        self,
        case_id: str,
        batch_id: str,
        text: str,
        subject: str = "",
        action: str = "",
        time_ref: str = "",
        place: str = "",
        quantity: str = "",
        scope: str = "",
        conditions: str = "",
        parent_id: str = "",
        seq: int | None = None,
    ) -> dict:
        """新增一条原子主张（可核查的最小说法单元）。

        输入：主张文本，以及主体/行为/时间/地点/数量/范围/条件七个维度，
              可选的 parent_id 表示它由哪条复合说法拆出，seq 为展示顺序。
        输出：新建主张 dict。
        副作用：写 claims 表。
        说明：拆成"主张 + 七个维度"是为了后续能精确判断"哪一部分被夸大/省略"，
        而不是笼统地说"这句话有问题"。
        """
        claim_id = new_id("C")
        if seq is None:
            row = self._one("SELECT COALESCE(MAX(seq),0) s FROM claims WHERE case_id=?", (case_id,))
            seq = int(row["s"]) + 1 if row else 1  # 未指定序号时按案件内最大值递增，保证展示顺序稳定
        self._exec(
            """INSERT INTO claims (claim_id, case_id, batch_id, seq, text, subject, action,
                                   time_ref, place, quantity, scope, conditions, parent_id, created_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (claim_id, case_id, batch_id, seq, text, subject, action, time_ref, place,
             quantity, scope, conditions, parent_id, now_iso()),
        )
        claim = self.get_claim(claim_id)
        assert claim is not None
        return claim

    def get_claim(self, claim_id: str) -> dict | None:
        """读取单条主张；不存在返回 None。"""
        return self._one("SELECT * FROM claims WHERE claim_id=?", (claim_id,))

    def list_claims(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """按 seq 列出主张；指定 batch_id 时只看该批次（批次是结论版本边界）。"""
        if batch_id:
            return self._all(
                "SELECT * FROM claims WHERE case_id=? AND batch_id=? ORDER BY seq", (case_id, batch_id)
            )
        return self._all("SELECT * FROM claims WHERE case_id=? ORDER BY seq", (case_id,))

    # ------------------------------------------------------------ 证据
    def add_evidence(
        self,
        claim_id: str,
        case_id: str,
        batch_id: str,
        snapshot_id: str = "",
        paragraph_id: str = "",
        start: int = -1,
        end: int = -1,
        quote: str = "",
        quote_ok: bool = False,
        verify_note: str = "",
        judgement: str = "absent",
        reason: str = "",
        independent_cluster: str = "",
        weight: float = 0.0,
    ) -> dict:
        """写一条证据：把主张绑定到"某快照某段的字符区间"。

        输入：claim_id 与所属案例/批次；snapshot_id + paragraph_id + start/end + quote 构成位置信息；
              quote_ok 为程序校验结果，judgement 为语义判断（support/refute/distort/absent/conflict）。
        输出：新建证据 dict。
        副作用：写 evidence 表。
        设计要点：quote_ok（机械可验证）与 judgement（语义判断）分开存储，
        避免用模型结论替代可核查事实；两者都缺省时 judgement 记为 absent（尚未核到）。
        """
        evidence_id = new_id("E")
        self._exec(
            """INSERT INTO evidence (evidence_id, claim_id, case_id, batch_id, snapshot_id,
                                     paragraph_id, start, end, quote, quote_ok, verify_note,
                                     judgement, reason, independent_cluster, weight, created_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (evidence_id, claim_id, case_id, batch_id, snapshot_id, paragraph_id, start, end,
             quote, 1 if quote_ok else 0, verify_note, judgement, reason,
             independent_cluster, weight, now_iso()),
        )
        ev = self.get_evidence(evidence_id)
        assert ev is not None
        return ev

    def get_evidence(self, evidence_id: str) -> dict | None:
        """读取单条证据；不存在返回 None。"""
        return self._one("SELECT * FROM evidence WHERE evidence_id=?", (evidence_id,))

    def list_evidence(self, case_id: str, claim_id: str | None = None) -> list[dict]:
        """列出证据；指定 claim_id 时只看该主张名下，按写入时间排序。"""
        if claim_id:
            return self._all(
                "SELECT * FROM evidence WHERE case_id=? AND claim_id=? ORDER BY created_time",
                (case_id, claim_id),
            )
        return self._all("SELECT * FROM evidence WHERE case_id=? ORDER BY created_time", (case_id,))

    def update_evidence(self, evidence_id: str, **fields: Any) -> None:
        """有限度地更新证据：只允许改判断类字段。

        白名单刻意不含 snapshot_id / paragraph_id / start / end / quote——
        证据一旦绑定原文位置就不可改写，否则"可回溯"就失效了。
        """
        allowed = {"judgement", "reason", "independent_cluster", "weight", "quote_ok", "verify_note"}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key}=?")
            params.append(1 if key == "quote_ok" and isinstance(value, bool) else value)  # 布尔转 0/1，匹配整数列
        if not sets:
            return
        params.append(evidence_id)
        self._exec(f"UPDATE evidence SET {', '.join(sets)} WHERE evidence_id=?", tuple(params))

    # ------------------------------------------------------------ 出处关系
    def add_relation(
        self,
        case_id: str,
        batch_id: str,
        from_snapshot: str,
        to_snapshot: str,
        kind: str,
        confidence: float,
        basis: str = "",
        note: str = "",
    ) -> dict:
        """记录一条出处关系（有向边 from → to）。

        输入：两端快照 id、kind（repost / quote / link / candidate_same_source）、
              confidence 置信度、basis 判定依据、note 备注。
        输出：新建关系 dict。
        副作用：写 relations 表。
        说明：candidate_same_source 只是"候选"，与确定关系分开存，
        这样关系图可以只画确定边，同时保留同源提示给人判断。
        """
        relation_id = new_id("R")
        self._exec(
            """INSERT INTO relations (relation_id, case_id, batch_id, from_snapshot, to_snapshot,
                                      kind, confidence, basis, note, created_time)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (relation_id, case_id, batch_id, from_snapshot, to_snapshot, kind,
             float(confidence), basis, note, now_iso()),
        )
        row = self._one("SELECT * FROM relations WHERE relation_id=?", (relation_id,))
        assert row is not None
        return row

    def list_relations(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """列出出处关系；指定 batch_id 时只看该批次产生的边。"""
        if batch_id:
            return self._all(
                "SELECT * FROM relations WHERE case_id=? AND batch_id=? ORDER BY created_time",
                (case_id, batch_id),
            )
        return self._all("SELECT * FROM relations WHERE case_id=? ORDER BY created_time", (case_id,))

    # ------------------------------------------------------------ 失真
    def add_distortion(
        self,
        case_id: str,
        batch_id: str,
        claim_id: str,
        category: str,
        detail: str,
        source_quote: str = "",
        claimed_text: str = "",
        severity: str = "medium",
        need_human: bool = True,
    ) -> dict:
        """记录一条失真（范围扩大 / 条件省略 / 累计口径 / 旧闻新炒 / 调查中当作已确认等）。

        输入：category 失真类别、detail 说明、原文引文、被核查的说法、
              severity 严重度、need_human 是否需要人工确认。
        输出：新建失真 dict。
        副作用：写 distortions 表。
        说明：need_human 默认 True——失真只是"提示可疑"，最终判断仍应由人来做。
        """
        distortion_id = new_id("D")
        self._exec(
            """INSERT INTO distortions (distortion_id, case_id, batch_id, claim_id, category,
                                        detail, source_quote, claimed_text, severity, need_human, created_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (distortion_id, case_id, batch_id, claim_id, category, detail, source_quote,
             claimed_text, severity, 1 if need_human else 0, now_iso()),
        )
        row = self._one("SELECT * FROM distortions WHERE distortion_id=?", (distortion_id,))
        assert row is not None
        return row

    def list_distortions(self, case_id: str, claim_id: str | None = None) -> list[dict]:
        """列出失真记录；指定 claim_id 时只看该主张。"""
        if claim_id:
            return self._all(
                "SELECT * FROM distortions WHERE case_id=? AND claim_id=?", (case_id, claim_id)
            )
        return self._all("SELECT * FROM distortions WHERE case_id=?", (case_id,))

    # ------------------------------------------------------------ 工具调用与协作日志
    def log_tool_call(
        self,
        case_id: str,
        batch_id: str,
        agent: str,
        tool: str,
        params: dict,
        ok: bool,
        result_summary: str = "",
        error: str = "",
        cost_units: float = 1.0,
    ) -> dict:
        """记录一次工具调用（参数、成败、结果摘要、花费）。

        输出：新建调用记录 dict。
        副作用：写 tool_calls 表。
        说明：这是"过程可审计"的核心表——智能体做了什么都留痕，
        越权或异常行为事后可以完整复盘。
        """
        call_id = new_id("T")
        self._exec(
            """INSERT INTO tool_calls (call_id, case_id, batch_id, agent, tool, params, ok,
                                       result_summary, error, cost_units, created_time)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (call_id, case_id, batch_id, agent, tool, _j(params), 1 if ok else 0,
             result_summary, error, float(cost_units), now_iso()),
        )
        row = self._one("SELECT * FROM tool_calls WHERE call_id=?", (call_id,))
        assert row is not None
        return row

    def list_tool_calls(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """列出工具调用记录（可按批次过滤），按时间顺序。"""
        if batch_id:
            return self._all(
                "SELECT * FROM tool_calls WHERE case_id=? AND batch_id=? ORDER BY created_time",
                (case_id, batch_id),
            )
        return self._all("SELECT * FROM tool_calls WHERE case_id=? ORDER BY created_time", (case_id,))

    def log_agent(
        self, case_id: str, batch_id: str, agent: str, action: str, detail: str = ""
    ) -> dict:
        """写一条协作日志（哪个智能体做了什么、结论一句话）。

        输出：新建日志 dict（含案件内递增的 seq）。
        副作用：写 agent_log 表。
        说明：seq 让前端能严格按发生顺序还原"调查是怎么一步步推进的"。
        """
        row = self._one("SELECT COALESCE(MAX(seq),0) s FROM agent_log WHERE case_id=?", (case_id,))
        seq = int(row["s"]) + 1 if row else 1
        log_id = new_id("L")
        self._exec(
            """INSERT INTO agent_log (log_id, case_id, batch_id, seq, agent, action, detail, created_time)
               VALUES (?,?,?,?,?,?,?,?)""",
            (log_id, case_id, batch_id, seq, agent, action, detail, now_iso()),
        )
        return {"log_id": log_id, "seq": seq, "agent": agent, "action": action, "detail": detail}

    def list_agent_log(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """按 seq 升序列出协作日志，供前端"过程时间线"展示。"""
        if batch_id:
            return self._all(
                "SELECT * FROM agent_log WHERE case_id=? AND batch_id=? ORDER BY seq",
                (case_id, batch_id),
            )
        return self._all("SELECT * FROM agent_log WHERE case_id=? ORDER BY seq", (case_id,))

    # ------------------------------------------------------------ 评审动作
    def add_review_action(
        self,
        case_id: str,
        batch_id: str,
        claim_id: str,
        reviewer: str,
        decision: str,
        reason: str = "",
    ) -> dict:
        """记录一次复核决定（approve / rework / human）及理由。

        输出：新建复核记录 dict。
        副作用：写 review_actions 表。
        说明：复核记录只追加不修改——人的判断同样需要可追溯，
        同一主张被反复复核时，历次理由都会保留。
        """
        action_id = new_id("RA")
        self._exec(
            """INSERT INTO review_actions (action_id, case_id, batch_id, claim_id, reviewer,
                                           decision, reason, created_time)
               VALUES (?,?,?,?,?,?,?,?)""",
            (action_id, case_id, batch_id, claim_id, reviewer, decision, reason, now_iso()),
        )
        row = self._one("SELECT * FROM review_actions WHERE action_id=?", (action_id,))
        assert row is not None
        return row

    def list_review_actions(self, case_id: str, batch_id: str | None = None) -> list[dict]:
        """列出复核动作（可按批次过滤），按时间顺序。"""
        if batch_id:
            return self._all(
                "SELECT * FROM review_actions WHERE case_id=? AND batch_id=? ORDER BY created_time",
                (case_id, batch_id),
            )
        return self._all(
            "SELECT * FROM review_actions WHERE case_id=? ORDER BY created_time", (case_id,)
        )
