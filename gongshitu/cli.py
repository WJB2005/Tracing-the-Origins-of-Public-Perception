"""共识图命令行入口：python -m gongshitu.cli <子命令>

职责：把命令行参数翻译成统一的请求字典（event_request / audiences / platforms /
      source_materials / demo_case / enable_search ...），再交给 Agent 图执行。
      这里是理解“一条请求如何进入 LangGraph 图”的最短路径：
      参数解析 → 组装 req → pipeline.execute（同步）或 pipeline.iter_run（流式）。

被谁调用：开发者与演示者（README 中的演示命令），以及自动化脚本。
与其他模块的关系：
  * gongshitu.pipeline.execute / iter_run —— 真正的图执行入口，负责节点调度与落库；
  * gongshitu.demo_cases.DEMO_TASKS —— 提供可复现的离线演示任务（含内置资料）；
  * gongshitu.config —— 输出目录、数据库路径、host/port 等运行时配置；
  * gongshitu.api.app —— server 子命令用 uvicorn 拉起同一个 FastAPI 应用。

子命令：
  run [--task campus_full|rain_full|...] [--text "..."...] [--case campus_food]
      [--out outputs/xxx.json] [--markdown]     离线/在线执行一条任务
  demo                                                   跑通全部演示任务
  events [--limit 10]                                    列出已保存事件
  server [--host --port]                                 启动 FastAPI 服务
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__
from .config import get_settings
from .demo_cases import DEMO_TASKS
from .pipeline import RequestError, execute, iter_run


def _run_one(args: argparse.Namespace, req: dict) -> dict:
    """执行一条请求，并按需打印进度。

    参数:
        args: argparse 解析结果，这里只用到流式开关 args.stream。
        req: 已组装好的请求字典（pipeline 所需字段），由 cmd_run / cmd_demo 构造。
    返回:
        dict: 最终事件结果（含 status、event_id 以及各工作流产物）。
    副作用:
        向 stdout/stderr 打印任务标题与节点进度；不做任何持久化（落库在 pipeline 内）。
    """
    text = req["event_request"]
    # 任务标题只截取前 80 字符，避免超长需求刷屏。
    print(f">> 任务: {text[:80]}{'…' if len(text) > 80 else ''}")
    # 流式模式：逐条消费 iter_run 产出的事件（与 Web 端 SSE 同源），适合观察图执行顺序。
    if args.stream:
        result: dict = {}
        for ev in iter_run(req):
            t = ev.get("type")
            if t == "start":
                # 图开始执行：拿到本次事件的 id 与使用的模型 provider。
                print(f"  开始 event_id={ev['event_id']} provider={ev['provider']}")
            elif t == "node":
                # 每完成一个工作流节点打印一次，用缩进体现进度层级。
                print(f"  + {ev.get('label')}")
            elif t == "log":
                print(f"    {ev.get('message')}")
            elif t == "result":
                # 最终完整结果只在 result 事件里出现一次。
                result = ev["event"]
            elif t == "error":
                # 执行失败也尽量带回已生成的部分结果，便于排查。
                print(f"  ! 执行失败：{ev.get('message')}", file=sys.stderr)
                result = ev.get("event", {})
        return result
    # 非流式模式：阻塞等待整张图跑完，只打印总耗时与状态。
    started = time.time()
    result = execute(req)
    print(f"  完成（{time.time() - started:.1f}s）：{result.get('status')} event_id={result.get('event_id')}")
    return result


def cmd_run(args: argparse.Namespace) -> int:
    """run 子命令：执行一条演示任务或自定义需求。

    参数:
        args: run 子解析器参数（task/text/case/materials/no_search/out/markdown/pretty/stream）。
    返回:
        int: 进程退出码。0=成功；2=参数错误或 pipeline 抛出 RequestError。
    副作用:
        调用 _run_one 执行 Agent 图；可能向 outputs/ 写出 JSON / Markdown 文件。
    """
    task = None
    # 优先按 --task 找到预置演示任务；找不到说明拼写错误，直接返回参数错误。
    if args.task:
        task = next((t for t in DEMO_TASKS if t["id"] == args.task), None)
        if not task:
            print(f"未知任务：{args.task}", file=sys.stderr)
            return 2
    # 需求文本优先级：--text 自定义 > 演示任务自带的 request。
    text = args.text or (task["request"] if task else "")
    if not text:
        print("需要 --text 或 --task", file=sys.stderr)
        return 2
    # 只有走演示任务（未传 --text）时才继承任务预设的受众与平台，避免覆盖用户自定义意图。
    audiences = (task["audiences"] if task else []) if not args.text else []
    platforms = (task["platforms"] if task else []) if not args.text else []
    materials: list = []
    # 用户显式给出资料文件：逐行读取非空行作为来源条目（支持 [官方通报] 这类标签）。
    if args.materials:
        mp = Path(args.materials)
        if not mp.is_absolute():
            mp = Path.cwd() / mp
        if not mp.exists():
            print(f"资料文件不存在：{mp}", file=sys.stderr)
            return 2
        materials = [ln.strip() for ln in mp.read_text(encoding="utf-8").splitlines() if ln.strip()]
    elif task and not args.text:
        # 演示任务自动携带案例资料（真实模型模式下同样可一键跑通）
        materials = list(task.get("materials") or [])
    # 组装成 pipeline 统一请求结构；字段名与 API 的 EventRunIn 保持一致。
    req: dict = {
        "event_request": text,
        "audiences": audiences,
        "platforms": platforms,
        "source_materials": materials,
        "demo_case": args.case or (task["case_key"] if task else ""),
        # None=跟随配置，False=本次禁用联网检索（资料为空时转为向用户追问）。
        "enable_search": False if args.no_search else None,
        # no_materials 任务用于演示“资料为空 → 自动检索”，需显式关闭案例内置资料。
        "use_case_materials": False if (task and task.get("no_materials")) else True,
    }
    try:
        result = _run_one(args, req)
    except RequestError as exc:
        # 请求不合法（如需求过短）：属于用户输入问题，用退出码 2 区分于系统异常。
        print(f"请求错误：{exc}", file=sys.stderr)
        return 2

    # 输出：--out 写文件（相对路径落到配置的输出目录），否则按需打印到终端。
    out = args.out
    if out:
        path = Path(out)
        if not path.is_absolute():
            path = get_settings().resolved_output_dir() / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已保存：{path}")
        if args.markdown:
            # Markdown 与 JSON 同名不同后缀，便于人工阅读与归档。
            from .render_markdown import render_event_markdown
            md_path = path.with_suffix(".md")
            md_path.write_text(render_event_markdown(result), encoding="utf-8")
            print(f"已保存 Markdown：{md_path}")
    elif args.markdown:
        # 未指定 --out 时只打印 Markdown，不落盘。
        from .render_markdown import render_event_markdown
        print("\n" + render_event_markdown(result))
    if args.pretty and not args.markdown:
        # --pretty 打印完整 JSON（与 Markdown 输出互斥，避免信息重复）。
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """demo 子命令：按顺序跑完全部演示任务。

    参数:
        args: 仅需 args.stream（是否流式打印进度）。
    返回:
        int: 恒为 0；单个任务失败只打印错误，不中断后续任务。
    副作用:
        逐任务调用 _run_one 执行 Agent 图并打印分隔标题。
    """
    # demo 复用 _run_one 的输出逻辑；demo 子解析器只有 --stream 之外的少量参数，
    # 这里补齐 run 子命令才有的可选项默认值，避免 AttributeError。
    args.stream = getattr(args, "stream", False)
    args.out = None
    args.markdown = False
    args.pretty = False
    for task in DEMO_TASKS:
        print(f"\n{'=' * 70}\n演示任务：{task['label']}\n{'=' * 70}")
        # 与 cmd_run 相同的请求结构，但强制使用演示任务自身的受众/平台/资料。
        req = {
            "event_request": task["request"],
            "audiences": task["audiences"],
            "platforms": task["platforms"],
            "source_materials": list(task.get("materials") or []),
            "demo_case": task["case_key"],
        }
        try:
            _run_one(args, req)
        except RequestError as exc:
            # 单个演示任务失败不阻塞其余任务，便于一次暴露多个问题。
            print(f"请求错误：{exc}", file=sys.stderr)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    """直接调用联网检索工具，验证渠道与密钥是否可用。

    参数:
        args: query（检索词）、max（返回条数）、fetch（是否抓取网页正文）。
    返回:
        int: 0=正常；2=检索功能被配置关闭。
    副作用:
        发起真实网络请求并向终端打印结果与失败原因，不写入数据库。
    """
    # 延迟导入：只有执行 search 子命令时才需要检索相关依赖。
    from .config import get_settings as _gs
    from .search import build_search_tool

    tool = build_search_tool(_gs())
    if tool is None:
        print("联网检索已关闭（.env 中 SEARCH_ENABLED=false）", file=sys.stderr)
        return 2
    print(f"渠道：{tool.name}｜端点：{_gs().search_endpoint_or_default or '-'}｜查询：{args.query}")
    results = tool.search_many([args.query], per_query=args.max)
    if args.fetch:
        # enrich 会继续抓取网页正文，耗时更长但能验证正文解析是否可用。
        results = tool.enrich(results)
    # 逐条展示：标题、等级先验、来源、发布时间、URL 与摘要，便于判断检索质量。
    for i, r in enumerate(results, 1):
        print(f"\n[{i}] {r.get('title')}")
        print(f"    等级先验：{r.get('level_hint')} ｜ 来源：{r.get('source_name')} ｜ {r.get('published_time') or '-'}")
        print(f"    URL：{r.get('url')}")
        if r.get("snippet"):
            print(f"    摘要：{r['snippet'][:160]}")
        if r.get("content"):
            print(f"    正文：{r['content'][:200]}……")
    print(f"\n共 {len(results)} 条")
    if tool.last_errors:
        # 渠道部分失败时仍会返回可用结果，这里集中展示错误便于排查密钥/网络问题。
        print("\n失败原因：")
        for e in tool.last_errors:
            print("  - " + e)
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    """events 子命令：列出数据库中已保存事件的摘要行。

    参数:
        args: args.limit 限制返回条数。
    返回:
        int: 恒为 0。
    副作用:
        只读 SQLite（通过 gongshitu.db），不修改任何数据。
    """
    from . import db
    rows = db.list_events(get_settings().resolved_db_path(), limit=args.limit)
    # 每行输出：事件 id、状态、事件名、创建时间。
    for r in rows:
        print(f"{r['event_id']} | {r['status']} | {r['event_name']} | {r['created_time']}")
    print(f"共 {len(rows)} 条")
    return 0


def cmd_server(args: argparse.Namespace) -> int:
    """server 子命令：用 uvicorn 启动 FastAPI 应用。

    参数:
        args: 可选 host/port，缺省时读取配置。
    返回:
        int: uvicorn 进程退出后返回 0。
    副作用:
        占用网络端口并阻塞运行；加载 gongshitu.api.app:app。
    """
    import uvicorn
    host = args.host or get_settings().host
    port = args.port or get_settings().port
    print(f"共识图 API 启动：http://{host}:{port}  （provider={get_settings().llm_provider}）")
    # 与 run_api.py 等价：同样以导入字符串方式加载应用，保证工厂在启动时执行。
    uvicorn.run("gongshitu.api.app:app", host=host, port=port, reload=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    """解析命令行并分发到对应子命令处理函数。

    参数:
        argv: 参数列表；为 None 时使用 sys.argv[1:]（便于测试时注入）。
    返回:
        int: 由具体子命令返回的进程退出码。
    副作用:
        重配置 stdout/stderr 编码、注册 argparse 子命令并执行。
    """
    # 兼容 GBK 等旧终端：避免因特殊符号编码崩溃
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    # 顶层解析器：所有子命令共享 --version 与统一的 prog 名称。
    p = argparse.ArgumentParser(prog="gongshitu", description="共识图｜公共事件叙事可视化 Agent")
    p.add_argument("--version", action="version", version=f"gongshitu {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # run：执行一条任务（演示任务或自定义 text）。
    r = sub.add_parser("run", help="执行一条演示/自定义任务")
    # run 的可选参数：任务 id / 自定义需求 / 演示案例 / 资料文件 / 检索开关 / 输出格式。
    r.add_argument("--task", choices=[t["id"] for t in DEMO_TASKS], help="演示任务 id")
    r.add_argument("--text", help="自定义用户需求")
    r.add_argument("--case", dest="case", help="演示案例 key（campus_food / rainstorm_flood）")
    r.add_argument("--materials", help="事件资料文件：每行一条来源（官方通报/媒体/网传等），可带 [官方通报] 标签")
    r.add_argument("--no-search", action="store_true", help="禁用本次联网检索（资料为空时直接追问）")
    r.add_argument("--out", help="结果 JSON 输出文件名（保存到 outputs/ 或绝对路径）")
    r.add_argument("--markdown", action="store_true", help="同时输出 Markdown 版")
    r.add_argument("--pretty", action="store_true", help="打印完整 JSON")
    r.add_argument("--stream", action="store_true", help="流式显示节点进度")
    # set_defaults 把“子命令 → 处理函数”的映射记在 args.func 上，末尾统一调用。
    r.set_defaults(func=cmd_run)

    # demo：无额外参数，顺序跑完 DEMO_TASKS。
    d = sub.add_parser("demo", help="顺序跑完所有演示任务")
    d.set_defaults(func=cmd_demo)

    # events：只读列出数据库事件。
    e = sub.add_parser("events", help="列出数据库中已保存的事件")
    e.add_argument("--limit", type=int, default=10)
    e.set_defaults(func=cmd_events)

    # search：独立验证检索渠道，注意 query 是位置参数（必填）。
    q = sub.add_parser("search", help="直接调用联网检索工具（验证检索渠道/密钥）")
    q.add_argument("query", help="检索关键词")
    q.add_argument("--max", type=int, default=6, help="返回条数")
    q.add_argument("--fetch", action="store_true", help="抓取网页正文")
    q.set_defaults(func=cmd_search)

    # server：启动 Web 服务，host/port 缺省时回落到配置。
    s = sub.add_parser("server", help="启动 Web 服务")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_server)

    # 解析后按 func 分发；返回值即进程退出码。
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
