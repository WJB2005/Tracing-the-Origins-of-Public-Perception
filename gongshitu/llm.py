"""大模型接入层（Agent 的“大脑适配器”）。

职责：
  * 把 7 个工作流里“调模型”这件事实习成统一接口 `BaseLLM.chat / chat_json`，
    上层节点只关心输入输出，不关心背后是真接口还是离线 Mock。
  * 屏蔽各家 OpenAI 兼容接口的差异（DeepSeek / OpenAI / 自建网关）。
  * 统一处理 JSON 解析容错与一次“格式修复重试”。

上下游调用者：
  * 上游：`gongshitu/nodes/*`（各工作流节点）通过 `build_llm(settings)` 获得实例。
  * 下游：`config.Settings`（读取 provider/密钥/超时）、`json_utils.extract_json`。

关键概念：
  * OpenAI 兼容协议：POST /chat/completions，返回 choices[0].message.content。
  * 确定性 Mock：无密钥也能完整跑通 7 个工作流，且每次输出一致，
    这样演示、截图与自动化测试都有可复现的基线。

* RealLLM   : OpenAI 兼容 HTTP 调用（默认 DeepSeek），密钥来自 config，
              绝不写日志/数据库/响应。
* MockLLM   : 确定性离线实现，用于无密钥演示与自动化测试。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

from .config import Settings
from .json_utils import extract_json

# 模块级 logger：记录请求/耗时，但绝不记录密钥与完整 prompt（可能含用户隐私）
logger = logging.getLogger("gongshitu.llm")


class LLMError(RuntimeError):
    """LLM 层统一异常：把 HTTP/网络/响应结构问题收敛成一种类型，

    便于上游节点统一捕获并决定“重试 / 降级 / 让用户人工确认”。
    """
    pass


class BaseLLM:
    """LLM 抽象基类：定义所有实现必须遵守的最小契约。

    只约定两个方法：
      * chat      —— 返回模型原始文本（可能是夹杂 Markdown 的半结构化内容）。
      * chat_json —— 在 chat 基础上保证返回 Python 对象（dict/list）。
    """

    provider = "base"

    def chat(self, system: str, user: str, hint: str = "") -> str:
        """发送一次对话请求并返回文本。

        参数：
          system —— 系统提示词，约束模型角色与输出规则；
          user   —— 用户/任务内容（通常由节点拼装上下文与知识库片段）；
          hint   —— 调用标记（如 "wf01_plan"），MockLLM 靠它选择演示数据，
                    真实模型下仅用于日志定位。
        子类必须实现；基类抛 NotImplementedError 防止误用。
        """
        raise NotImplementedError

    def chat_json(self, system: str, user: str, hint: str = "") -> Any:
        """调用 chat 并稳健解析 JSON；解析失败时给模型一次自我修复机会。

        为什么需要修复重试：模型偶尔会输出 ```json 围栏或前后带解释文字，
        `extract_json` 已能处理大部分情况；若仍失败，说明格式问题较严重，
        用一条“只输出 JSON”的纠正 prompt 重跑一次，比直接向上抛错更友好。
        """
        raw = self.chat(system, user, hint=hint)
        try:
            return extract_json(raw)
        except ValueError:
            if hint:
                # 一次修复重试：要求模型只输出 JSON
                # 注意把原始 user 任务附在后面，否则模型只看到“你格式错了”而无从重做
                repair = (
                    "你上一条输出不是合法 JSON。请只输出一个合法的 JSON 对象/数组，"
                    "不要包含任何解释文字或 Markdown 代码块。\n\n重新执行任务：\n" + user
                )
                # hint 后缀 ":repair" 仅用于日志区分；MockLLM 会按 ":" 截断仍取主键
                raw2 = self.chat(system, repair, hint=hint + ":repair")
                return extract_json(raw2)
            raise


class RealLLM(BaseLLM):
    """OpenAI 兼容端点调用（默认 DeepSeek）。"""

    provider = "deepseek"

    def __init__(self, settings: Settings):
        """保存配置并预计算请求地址。

        早失败原则：没有密钥就直接抛 LLMError，而不是等到第一次请求才报错，
        这样启动阶段就能暴露配置问题。
        """
        if not settings.llm_api_key:
            raise LLMError("缺少 LLM_API_KEY：请检查 .env 或系统环境变量")
        self._settings = settings
        base = settings.llm_base_url.rstrip("/")
        # 兼容用户把 base_url 填成完整的 .../chat/completions：
        # 已带端点就不再重复拼接，避免出现 /chat/completions/chat/completions
        if base.endswith("/chat/completions"):
            self._url = base
        else:
            self._url = base + "/chat/completions"
        self.model = settings.llm_model
        # 最近一次调用的 usage（OpenAI 兼容接口返回）；供 telemetry 统计 token/成本
        self.last_usage: dict = {}
        # 最多 3 次尝试：覆盖“瞬时 429/5xx/网络抖动”，又不至于长时间挂起
        self.max_attempts = 3

    def _post(self, payload: dict) -> tuple[str, dict]:
        """发一次同步 HTTP 请求，返回 (content, usage)，内置退避重试。"""
        # 先序列化一次，重试时复用同一个 body（避免重复编码）
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                # 密钥只放在请求头里，不进日志、不进异常信息
                "Authorization": "Bearer " + self._settings.llm_api_key,
            },
        )
        last_err: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                # urlopen 作为上下文管理器可确保连接释放；超时来自配置
                with urllib.request.urlopen(req, timeout=self._settings.llm_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                try:
                    # OpenAI 兼容协议的固定取值路径
                    return data["choices"][0]["message"]["content"], (data.get("usage") or {})
                except (KeyError, IndexError, TypeError) as exc:  # pragma: no cover
                    # 结构不符合预期（例如网关返回错误 JSON），带上截断内容便于排查
                    raise LLMError(f"模型响应结构异常: {str(data)[:300]}") from exc
            except urllib.error.HTTPError as exc:
                last_err = exc
                # 429（限流）与 5xx 属于可重试错误；线性退避 1.5s、3s
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                # 4xx（鉴权/参数）重试无意义，直接失败并保留服务端错误片段
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                raise LLMError(f"LLM HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                # 网络层错误统一重试；最后一次仍失败则抛出
                if attempt < self.max_attempts - 1:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise LLMError(f"LLM 连接失败: {exc}") from exc
        # 理论上循环内已处理完，这里兜底（例如重试次数用尽）
        raise LLMError(f"LLM 调用失败: {last_err}")

    def chat(self, system: str, user: str, hint: str = "") -> str:
        """组装 OpenAI 兼容请求体并调用 `_post`。

        参数与 BaseLLM.chat 一致；hint 只用于日志，不影响请求内容。
        """
        settings = self._settings
        payload = {
            "model": self.model,
            # system 固定角色/规则，user 承载本次任务上下文；分开放便于模型稳定遵循约束
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": settings.llm_temperature,
            "max_tokens": settings.llm_max_tokens,
            # 本项目按“整段返回再解析 JSON”工作，不需要流式
            "stream": False,
        }
        # 日志只记录 provider/model/hint，不记录 prompt 内容（可能含用户资料）
        logger.info("LLM 请求 provider=%s model=%s hint=%s", self.provider, self.model, hint or "-")
        start = time.time()
        content, usage = self._post(payload)
        self.last_usage = usage or {}
        # 记录字符数、token 与耗时，便于观察 token 成本与慢请求
        logger.info(
            "LLM 响应 hint=%s chars=%d prompt_tokens=%s completion_tokens=%s cost=%.1fs",
            hint or "-",
            len(content),
            (usage or {}).get("prompt_tokens", "-"),
            (usage or {}).get("completion_tokens", "-"),
            time.time() - start,
        )
        return content


class MockLLM(BaseLLM):
    """离线确定性模型：按 hint 从演示案例中返回结构化结果。

    未命中任何演示案例时，wf01 返回“资料不足→最小必要追问”的计划，
    与方案中“资料不足任务”的行为一致（先做能做的结构化工作，不编造）。

    设计意图：
      * 确定性——相同 hint 永远返回相同数据，让测试断言与演示截图可复现；
      * 零网络——无密钥环境（课堂/CI）也能跑通全部 7 个工作流；
      * 不编造——wf01 兜底是“追问用户”，演示了 Agent 在信息不足时的正确姿态。
    """

    provider = "mock"

    def __init__(self, case: dict | None = None, event_request: str = ""):
        # case: gongshitu/demo_cases.py 中的演示案例数据（含各工作流期望输出）
        # event_request: 用户输入原话，供 wf01 兜底计划裁剪出事件名/目标
        self._case = case or {}
        self._request = event_request

    def _generic_plan(self) -> dict:
        """生成“资料不足”场景的通用计划（wf01 兜底）。

        故意把 sufficient_material 置 False、need_human_review 置 True，
        并给出最小必要追问，演示 Agent 宁可不产出也不臆造内容。
        """
        req = self._request.strip()
        return {
            # 用用户原话截断充当事件名/目标，保证输出与输入有关联而非纯占位
            "event_name": req[:30] or "（待用户补充的公共事件）",
            "event_type": "公共事件",
            "user_goal": req[:150] or "把事件讲清楚并提供传播建议",
            "target_audiences": [],
            "platforms": [],
            "deliverables": ["事件说明"],
            "known_information": [],
            "missing_information": ["事件名称/经过", "可靠来源材料", "目标受众与交付物"],
            "risk_points": ["信息未经核实，暂不能直接生成内容"],
            "execution_steps": [],
            "need_human_review": True,
            "sufficient_material": False,
            "minimal_questions": [
                "具体是哪一事件？请提供事件名称、链接或资料。",
                "内容主要面向哪类受众（如学生、家长、记者、普通公众）？",
                "需要什么交付物与时长（时间线/信息图/短视频 30s/60s/3min）？",
            ],
        }

    def chat(self, system: str, user: str, hint: str = "") -> str:
        """按 hint 返回预置 JSON 文本（序列化后返回，模拟真实模型的文本输出）。"""
        # 只取第一个冒号前的主键：兼容 "wf01_plan:repair" 这类重试后缀
        key = (hint or "").split(":")[0]
        data = self._case.get(key)
        if data is None and key == "wf01_plan":
            data = self._generic_plan()
        # 未配置的环节返回提示结构而不是抛错，让整图可以继续跑（用于演示“部分能力缺失”）
        if data is None:
            data = {"note": "mock 未找到对应演示数据", "hint": key}
        # 用真实 JSON 文本返回，走与 RealLLM 相同的解析链路，保证代码路径一致
        return json.dumps(data, ensure_ascii=False, indent=2)

    def chat_json(self, system: str, user: str, hint: str = "") -> Any:
        """直接返回深拷贝的演示数据（跳过文本解析，但仍保持对象语义）。"""
        key = (hint or "").split(":")[0]
        data = self._case.get(key)
        if data is None and key == "wf01_plan":
            data = self._generic_plan()
        # 与 chat() 不同：这里找不到数据直接报错，因为调用方明确要求结构化对象
        if data is None:
            raise LLMError(f"mock 数据缺少工作流片段: {key}")
        return json.loads(json.dumps(data))  # 深拷贝，防止被后续节点改动


def build_llm(settings: Settings, mock_case: dict | None = None) -> BaseLLM:
    """LLM 工厂：按配置选择实现，是节点获取模型实例的唯一入口。

    输入：settings（决定 provider）、mock_case（离线演示数据，可选）。
    输出：MockLLM 或 RealLLM 实例。
    设计意图：把“选型”集中在工厂里，节点代码永远面向 BaseLLM 编写，
    将来新增厂商只需在这里加分支，不必改 7 个工作流。
    """
    provider = settings.llm_provider
    if provider == "mock":
        return MockLLM(mock_case)
    return RealLLM(settings)

