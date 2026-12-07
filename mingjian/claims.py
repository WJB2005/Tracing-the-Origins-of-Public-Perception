"""明鉴清源 · 原子主张拆解。

对应设计文档功能「原子主张拆解」：按 主体 / 行为 / 时间 / 地点 / 数量 / 范围
拆分复合说法，并保留复合说法的父子关系。

职责：
* 把一条（可能是复合的）“待核实说法”拆成若干只含一个可核查判断的原子主张；
* 为每条主张抽取六要素（subject/action/time_ref/place/quantity/scope）与
  conditions（前提条件），供检索、证据核对和失真检测复用。

实现策略：确定性规则始终可用（离线/无模型也能工作），大模型只做增强。
    规则先给出“基线主张”，模型若能调用成功则覆盖/补充要素；模型失败时静默
    退回规则结果。这就是本项目“规则校验 + 模型判断”配合方式的最小例子：
    模型可以帮忙分句，但不能凭空添加原文没有的事实。

在调查流程中的位置：
    intake.validate_intake → [claims.decompose_claims] → claims.save_claims
    → ingest 存材料 → provenance 追踪出处 → evidence 核对 → distortion 查失真

与其他模块的关系：
* 下游 evidence.py / distortion.py / report.py 都读取本模块产出的字段；
* claim_query() 供信源搜集员生成检索词，missing_dimensions() 供报告标注未知项。
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("mingjian.claims")

# 六要素 + 条件，顺序固定：save_claims 与报告都按这个集合遍历
DIMENSIONS = ("subject", "action", "time_ref", "place", "quantity", "scope", "conditions")

# 复合说法切分：分号、句号，以及并列连接词；逗号仅在后续出现并列副词时切分
_SPLIT_RE = re.compile(r"[；;。]|而且|并且|同时|另外|此外|还有|以及|，(?=(?:也|都|还|均|全部))")
# 纯疑问/请求片断（不构成事实主张）
_INTERROGATIVE_RE = re.compile(
    r"^(请|请问|帮我|帮忙|麻烦|是否属实|是真的吗|对吗|对不对|如何|为什么|为什么说|什么|怎么|怎样|吗|呢|？|\?|。|，|\s)+$"
)
# 疑问尾巴：一条说法后面的追问不属于事实主张，需要截掉
_INTERROGATIVE_TAIL_RE = re.compile(
    r"[，,、]?\s*(?:是否属实|是否真实|是真的吗|真的吗|属实吗|对不对|对吗|是否为真|有无此事|"
    r"如何解释|为什么|请核实|求核实).*$"
)

# 中文数字映射：数量抽取时需要把“三起”之类换算成可比较的数字
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
           "八": 8, "九": 9, "十": 10, "百": 100, "千": 1000, "万": 10000}

# 数量词：需支持复合单位（如「3个批次」「5名人员」），并优先匹配长单位
_QTY_UNIT = (
    r"(?:(?:个|批|起)?(?:批次|人员|学生|名|人|例|所|家|次|台|辆|件|宗|笔)"
    r"|(?:个|批)(?:月|年|周)"          # 3个月 / 2年（避免把日期「2026年10月」误判为数量）
    r"|平方米|平方公里|万元|亿元|小时|分钟|公斤|吨"
    r"|个|批|起|名|人|例|所|家|次|台|辆|元|天|%|％|㎡)"
)
# 数量整体匹配：阿拉伯数字 + 单位，或中文数字 + 常见单位
_QUANTITY_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*" + _QTY_UNIT
    + r"|[一二两三四五六七八九十百千万]+\s*(?:个|批|起|名|人|例|所|家|次|元|天))"
)
# 时间表达：按“由精确到模糊”的顺序尝试，命中第一条即停止
_TIME_RES = [
    re.compile(r"20\d{2}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*日"),
    re.compile(r"(?:本|上|下|这|那)(?:周|星期)[一二三四五六日天]"),   # 本周六
    re.compile(r"(?:本周|上周|下周|这周|那周|今天|昨天|明天|当日|次日|日前|近日|近期|今年|去年|本月|上月)"),
    re.compile(r"\d{1,2}:\d{2}"),
]
# 地点：依赖“市/区/县/学校/食堂”等后缀词收口，避免把普通名词当地点
_PLACE_RE = re.compile(
    r"(?:(?:在|于|位于)\s*)?"
    r"([\u4e00-\u9fff]{2,14}?(?:市|区|县|镇|街道|社区|校区|大学|学院|学校|中学|小学|医院|食堂|车站|广场|小区))"
)
# 前提条件：这些短语常常决定主张是否成立，漏掉就会变成“范围扩大”
_CONDITION_RE = re.compile(
    r"(仅限[^，。；]{0,20}|仅面向[^，。；]{0,20}|只面向[^，。；]{0,20}|不包括[^，。；]{0,20}"
    r"|除[^，。；]{0,12}外|在[^，。；]{0,14}情况下|前提是[^，。；]{0,24}|若[^，。；]{0,20}"
    r"|如果[^，。；]{0,20}|已选课[^，。；]{0,10})"
)
# 范围词表：归一化成 全部/部分/限定 三类，便于与原文比较是否被扩大
_SCOPE_WORDS = {
    "全部": ("全部", "所有", "全体", "一律", "普遍", "均", "都", "全部学生", "全校"),
    "部分": ("部分", "个别", "少数", "一些", "某些", "少数人"),
    "限定": ("仅", "只", "限于", "只有"),
}
# 行为动词：既是要素抽取依据，也用于判断逗号后的片段是否构成新的“主体+行为”
_ACTION_RE = re.compile(
    r"(参加|补课|安排|发布|宣布|通报|发生|导致|造成|确诊|感染|中毒|受伤|死亡|停课|停运|涨价|降价|"
    r"调整|取消|恢复|清理|查处|回应|辟谣|承认|否认|决定|要求|禁止|允许|提供|发放|转移|安置)"
)
# 引导语：网传/据称等是转述标记，不属于事实内容，主体抽取前先剥掉
_LEAD_RE = re.compile(r"^(?:网传|据传|有人说|听说|有消息称|据称|据报道|报道称|消息称|疑似|传言|传闻)[:：，,]?")


def split_compound(text: str) -> list[str]:
    """把复合说法拆成原子说法（去掉纯疑问片断与疑问尾巴）。

    先按分号/句号与并列连接词切分；对仍含两个"主体+行为"分句的片段，
    再按逗号切分（例如「全校学生都要参加，新生也必须参加」）。

    输入：用户提交的原始说法（可能带追问）。
    输出：去重后的原子说法文本列表；不修改入参，不产生副作用。
    流程位置：decompose_claims 的第一步，决定“要核查几件事”。
    """
    # 先按分号/句号/并列连接词粗切，并剥掉包裹的引号与标点
    parts = [p.strip(" ，,、\"“”'‘’") for p in _SPLIT_RE.split(text or "")]

    expanded: list[str] = []
    for part in parts:
        # 二次切分：用逗号试探性分段，只有当后段也像“主体+行为”时才真正断开
        buffer = ""
        for chunk in re.split(r"[，,]", part):
            chunk = chunk.strip()
            if not chunk:
                continue
            # buffer 与新片段都足够长且新片段含行为动词，才认为这是两个独立主张
            if buffer and len(buffer) >= 6 and len(chunk) >= 6 and _ACTION_RE.search(chunk):
                expanded.append(buffer)
                buffer = chunk
            else:
                # 否则把逗号片段拼回去，避免把一句话硬拆成碎片
                buffer = f"{buffer}，{chunk}" if buffer else chunk
        if buffer:
            expanded.append(buffer)

    out: list[str] = []
    for part in expanded:
        # 截掉“是否属实/为什么”之类的追问尾巴——追问不是事实主张
        part = _INTERROGATIVE_TAIL_RE.sub("", part).strip(" ，,、\"“”'‘’？！?!")
        if not part or _INTERROGATIVE_RE.match(part):
            continue
        if len(part) < 3:      # 过短片断通常是语气词
            continue
        if part not in out:
            out.append(part)
    return out


def extract_elements(text: str) -> dict[str, str]:
    """规则抽取六要素 + 前提条件。

    输入：单条主张文本。
    输出：{subject, action, time_ref, place, quantity, scope, conditions}，
    抽不到的字段返回空字符串（空值本身是信息：说明该维度未知）。
    副作用：无。纯函数，可在无模型环境下运行。

    设计意图：模型给出的要素可能漏项，因此 decompose_claims 会用这里的
    结果兜底；而“空字符串”会被 missing_dimensions 标为未知项，写进报告。
    """
    raw = text or ""
    # 去掉“网传/据称”等引导语和包裹引号，避免它们被误当主体
    body = _LEAD_RE.sub("", raw).strip().strip("“”\"'‘’ ，,")

    # 数量：取第一个匹配（复合数量主张会在 split_compound 阶段被拆开）
    quantity = ""
    m = _QUANTITY_RE.search(body)
    if m:
        quantity = m.group(1).replace(" ", "")

    # 时间：按精确度顺序尝试，命中即停
    time_ref = ""
    for pattern in _TIME_RES:
        m = pattern.search(body)
        if m:
            time_ref = m.group(0).replace(" ", "")
            break

    # 地点
    place = ""
    m = _PLACE_RE.search(body)
    if m:
        place = m.group(1)

    # 前提条件（如“仅面向已选课学生”）
    conditions = ""
    m = _CONDITION_RE.search(body)
    if m:
        conditions = m.group(1).strip()

    # 范围：命中第一类即停止（“全部”优先级最高）
    scope = ""
    for label, words in _SCOPE_WORDS.items():
        if any(word in body for word in words):
            scope = label
            break

    # 行为：取第一个命中的动词
    action = ""
    m = _ACTION_RE.search(body)
    if m:
        action = m.group(1)

    # 主体：去掉引导语与并列副词后的首个名词短语
    subject = ""
    head = re.split(r"(?:也|都|将|要|已经|已|被|正在|将会|应当|应该|可以)", body, maxsplit=1)[0]
    head = re.sub(r"[，,。；;].*$", "", head).strip().strip("“”\"'‘’ ，,")
    head = re.sub(r"^(?:关于|针对|对于)", "", head).strip()
    # 长度与词性做粗筛：太短（代词）或整段都是动词时不当作主体
    if 1 < len(head) <= 16 and not _ACTION_RE.fullmatch(head):
        subject = head

    return {
        "subject": subject,
        "action": action,
        "time_ref": time_ref,
        "place": place,
        "quantity": quantity,
        "scope": scope,
        "conditions": conditions,
    }


# 提示词是“模型增强”分支的输入；它是纯文本常量，不参与规则判定
CLAIM_SYSTEM = """【工作流标记: mj_claims】
你是公共事件证据核查中的主张拆解员。

把用户提交的待核实说法拆解为**原子主张**：每条只包含一个可独立核查的判断，
并按六个要素标注：主体(subject)、行为(action)、时间(time_ref)、地点(place)、
数量(quantity)、范围(scope)；若有前提条件（如“仅限已选课学生”）写入 conditions。
不要把不同主体、不同时间或不同数量的事实混在同一条主张里；不要补写原文没有的信息。

请仅输出 JSON 数组：
[{"text": "原子主张原文", "subject": "", "action": "", "time_ref": "", "place": "",
  "quantity": "", "scope": "", "conditions": "", "parent_index": -1}]
parent_index 指向同一次拆解中它所属的复合说法下标（没有则 -1）。"""


def _parent_index(value: Any) -> int:
    """解析 parent_index：注意 0 是合法下标，不能写成 `value or -1`。

    输入：模型或库中取出的任意值。
    输出：整数下标；无法解析时返回 -1（表示“没有父主张”）。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def decompose_claims(
    question: str,
    llm: Any | None = None,
    material_hint: str = "",
    max_claims: int = 8,
) -> list[dict[str, Any]]:
    """拆解原子主张：规则拆解为基础，模型结果作为增强。

    输入：
        question —— 待核实说法（可复合）；
        llm —— 可选模型客户端，需提供 chat_json(system, user, hint=...)；
        material_hint —— 材料要点，仅作提示，禁止据此补写事实；
        max_claims —— 主张条数上限（控制后续检索与核对成本）。
    输出：主张字典列表，每条含 text/六要素/parent_index。
    副作用：可能触发一次模型调用；失败只记 warning，不影响主流程。
    流程位置：调查流程第二步，决定后续要核查哪些主张。

    设计意图：先跑规则得到 base，再让模型细化；两者都不可用时，至少保留
    整句作为一条主张——宁可能力弱一点，也不能因为模型故障而丢掉用户输入。
    """
    parts = split_compound(question)
    # 规则基线：每条文本独立抽要素，父子关系暂置 -1
    base = [{"text": p, **extract_elements(p), "parent_index": -1} for p in parts]

    llm_claims: list[dict[str, Any]] = []
    # 仅在配置了非 mock 模型时才调用，避免演示环境产生额外请求
    if llm is not None and getattr(llm, "provider", "") != "mock":
        try:
            user = f"待核实说法：{question}\n"
            # 材料要点截断到 1500 字：给上下文，又明确“不得据此补写事实”
            if material_hint:
                user += f"材料要点（仅供参考，不得据此补写事实）：{material_hint[:1500]}\n"
            data = llm.chat_json(CLAIM_SYSTEM, user, hint="mj_claims")
            # 只接受结构正确的条目，模型输出不可全信
            if isinstance(data, list):
                llm_claims = [d for d in data if isinstance(d, dict) and str(d.get("text") or "").strip()]
        except Exception:  # noqa: BLE001
            logger.warning("模型主张拆解失败，改用规则拆解", exc_info=True)

    if llm_claims:
        # 模型结果逐字段清洗：字段为空时回落到规则抽取，避免出现空要素
        merged: list[dict[str, Any]] = []
        for item in llm_claims:
            text = str(item["text"]).strip()
            rule = extract_elements(text)
            row = {"text": text, "parent_index": _parent_index(item.get("parent_index", -1))}
            for dim in DIMENSIONS:
                row[dim] = str(item.get(dim) or "").strip() or rule[dim]
            merged.append(row)
        claims = merged
    else:
        claims = base

    # 兜底：拆分结果为空但确有说法时，整句就是唯一主张
    if not claims and question.strip():
        claims = [{"text": question.strip(), **extract_elements(question), "parent_index": -1}]

    # 去重、截断、补齐字段（去重按去掉空白后的文本比较，避免只差空格的重复项）
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in claims:
        key = re.sub(r"\s+", "", row["text"])
        if not key or key in seen:
            continue
        seen.add(key)
        for dim in DIMENSIONS:
            row.setdefault(dim, "")
        out.append(row)
        if len(out) >= max_claims:
            break
    return out


def save_claims(store, case_id: str, batch_id: str, claims: list[dict[str, Any]]) -> list[dict]:
    """落库（保留复合说法的父子关系），返回带 claim_id 的主张列表。

    输入：store 存储层、案件/批次编号、decompose_claims 的输出。
    输出：带 claim_id 的主张列表（顺序与输入一致）。
    副作用：写入 claims 表；同一批次重复调用会产生重复主张，由调用方控制。

    为什么按顺序写：parent_index 指向的是本次拆解的下标，只有前面的主张
    先落库拿到 claim_id，后面的子主张才能挂上 parent_id。
    """
    saved: list[dict] = []
    id_by_index: dict[int, str] = {}
    for idx, row in enumerate(claims):
        # 父主张必须先于子主张出现，这里用“下标 → claim_id”映射还原父子链
        parent_index = _parent_index(row.get("parent_index", -1))
        parent_id = id_by_index.get(parent_index, "")
        claim = store.add_claim(
            case_id, batch_id,
            text=row.get("text", ""),
            subject=row.get("subject", ""),
            action=row.get("action", ""),
            time_ref=row.get("time_ref", ""),
            place=row.get("place", ""),
            quantity=row.get("quantity", ""),
            scope=row.get("scope", ""),
            conditions=row.get("conditions", ""),
            parent_id=parent_id,
        )
        id_by_index[idx] = claim["claim_id"]
        saved.append(claim)
    return saved


def claim_query(claim: dict) -> str:
    """由主张生成检索查询词（供信源搜集员使用）。

    输入：一条主张（含六要素）。
    输出：检索字符串；要素齐全时拼“主体 行为 时间 + 官方通报”，
    不全时退化为主张前 24 个字。
    副作用：无。
    """
    pieces = [claim.get("subject", ""), claim.get("action", ""), claim.get("time_ref", "")]
    query = " ".join(p for p in pieces if p).strip()
    # 要素不足时用原文截断兜底，保证总能发出一次检索
    if not query:
        query = re.sub(r"\s+", "", claim.get("text", ""))[:24]
    return f"{query} 官方通报" if query else ""


def missing_dimensions(claim: dict) -> list[str]:
    """标出要素缺失的维度（用于提示补查重点与人工复核）。

    输入：一条主张。
    输出：缺失的维度名列表（不包含 place 与 conditions，二者允许缺省）。
    副作用：无。

    设计意图：缺失要素不会被静默忽略，report.py 会把它写成“未知项”，
    让读者看到结论的边界，而不是假装信息完整。
    """
    return [dim for dim in ("subject", "action", "time_ref", "quantity", "scope")
            if not str(claim.get(dim) or "").strip()]
