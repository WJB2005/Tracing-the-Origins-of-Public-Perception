"""从大模型自由文本中稳健地解析 JSON。

职责：
  * 模型输出常混有 Markdown 代码围栏、寒暄解释、尾随备注，
    本模块用“多级降级策略”尽可能把其中的 JSON 结构抠出来。
  * 提供 `ensure_list` / `pick` 两个容错小工具，供工作流节点安全取值。

上下游调用者：
  * 上游：`llm.BaseLLM.chat_json` 在每次结构化调用后使用；
    部分工作流节点也会直接调用本模块做二次清洗。
  * 下游：仅标准库 json / re，无第三方依赖。

关键概念：
  * 代码围栏（fence）：```json ... ``` 包裹块。
  * 平衡花括号扫描：按括号深度 + 字符串状态机定位完整对象，
    这样即使 JSON 前后有解释文字也能精确截取。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 匹配 Markdown 代码围栏；`(?:json)?` 兼容有语言标注/无语言标注两种情况，
# DOTALL 让 `.` 跨行（模型输出的 JSON 通常多行），IGNORECASE 兼容 ```JSON。
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
# 最后的兜底：贪心截取首个 { 到末个 }，用于已放弃精确平衡、只求“能试就试”的场景
_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def extract_json(text: str) -> Any:
    """尽力从模型输出中提取 JSON 对象/数组。

    策略：1) 直接解析；2) 去掉 ```json 代码围栏后解析；
    3) 截取首个平衡的花括号块后解析；4) 退化为截取首个 { ... }。
    全部失败则抛出 ValueError。

    输入：模型返回的原始字符串。
    输出：解析后的 dict / list（形态取决于模型实际输出）。
    在 Agent 流程中的作用：7 个工作流全部依赖结构化输出，
    这里决定“一次模型调用是否可用”，是整条链路的稳定器。
    """
    # 空内容属于不可恢复错误，直接给出明确原因（便于日志定位到具体节点）
    if not text:
        raise ValueError("模型返回空内容，无法解析 JSON")
    # 候选文本按“可信度从高到低”排队：原文优先，围栏内容次之
    candidates: list[str] = [text.strip()]
    m = _FENCE_RE.search(text)
    if m:
        candidates.append(m.group(1).strip())
    # 第一轮：直接尝试 JSON 解析（覆盖最理想情况：模型只输出 JSON）
    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            pass
    # 平衡花括号扫描
    # 第二轮：处理“JSON 前后夹带解释文字”，用状态机精确截取对象
    for cand in candidates:
        try:
            return _parse_balanced(cand)
        except ValueError:
            continue
    # 全部策略失败：截断原文写入异常，避免超长 prompt 污染日志
    raise ValueError("无法从模型输出中解析 JSON: " + text[:200])


def _parse_balanced(text: str) -> Any:
    """从文本中定位第一个配对完整的 {...} 并解析。

    私有辅助：用“括号深度 + 是否在字符串内 + 是否转义”三态扫描，
    避免把字符串里的 "}" 误判为结构结束（例如文案里出现 "他说}"）。
    """
    start = text.find("{")
    if start == -1:
        raise ValueError("no object")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        # 字符串内部：只关心转义与结束引号，其余字符（含 { }）都跳过
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        # 字符串外部：只有进入引号或增减括号深度才影响结构
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            # 深度归零即第一个完整对象结束，只解析这一段，忽略后面的噪声文字
            if depth == 0:
                return json.loads(text[start : i + 1])
    # 扫描到末尾仍未配平：说明模型输出被截断（如 max_tokens 用尽）
    raise ValueError("unbalanced braces")


def ensure_list(value: Any) -> list:
    """把“可能是 None / 单值 / 列表”的字段统一成列表。

    节点里模型可能把数组字段返回成单个字符串或直接缺失，
    统一规范成 list 可避免下游 for 循环崩溃。
    """
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def pick(d: dict | None, *keys: str, default: Any = None) -> Any:
    """按优先级依次尝试多个键名，返回第一个存在且非 None 的值。

    典型用途：兼容模型不同版本的字段命名（如 "title" / "headline"），
    以及容忍字段缺失，避免 KeyError 打断工作流。
    """
    if not d:
        return default
    for k in keys:
        # 特意排除 None：字段存在但为 null 仍视为“没取到”，继续尝试下一个键
        if k in d and d[k] is not None:
            return d[k]
    return default

