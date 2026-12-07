"""启动共识图 Web 服务（默认 mock 离线模式）。

职责：把 gongshitu.api.app:app 交给 uvicorn 启动，是面向 Web 仪表盘的进程入口。
      它本身不处理任何业务逻辑，只负责选地址、打印配置摘要、然后把控制权交给 FastAPI。
被谁调用：开发者/演示者直接执行 python run_api.py；
          与 gongshitu/cli.py 的 `server` 子命令等价（两者最终都加载同一个 app 对象）。
与其他模块的关系：
  * gongshitu.config.get_settings —— 读取 .env 中的 HOST/PORT/LLM_PROVIDER/DB 路径；
  * gongshitu.api.app —— uvicorn 以字符串 "gongshitu.api.app:app" 延迟导入该应用，
    这样模块内部的路由、静态目录挂载在启动时才完成初始化。

用法：
    python run_api.py                 # 读取 .env（HOST/PORT）
    python run_api.py --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
import sys

# 把脚本所在目录（项目根）加入模块搜索路径：直接 `python run_api.py` 时
# 解释器默认只收录脚本目录，这里显式插入可保证 `import gongshitu` 一定能找到包。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    # 仅在作为脚本运行时解析参数：被 import 时（例如测试）不会执行任何启动副作用。
    import argparse

    import uvicorn

    from gongshitu.config import get_settings

    # 命令行参数优先于 .env：默认 None 表示“未指定，回退到配置”。
    p = argparse.ArgumentParser(description="共识图｜公共事件叙事可视化 Agent")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    args = p.parse_args()

    # 读取统一配置（HOST/PORT/provider/DB），启动信息仅用于人工排障，不含密钥。
    settings = get_settings()
    host = args.host or settings.host
    port = args.port or settings.port
    print(f"共识图 API：http://{host}:{port}")
    print(f"  明鉴清源：http://{host}:{port}/mingjian")
    print(f"  LLM provider = {settings.llm_provider}（model={settings.llm_model}）")
    print(f"  DB = {settings.resolved_db_path()}")
    if settings.llm_provider == "mock":
        # 离线演示模式提示：mock provider 时不需要任何外部大模型即可跑通全链路。
        print("  当前为离线演示模式：./.env 中填入 LLM_API_KEY 并设置 LLM_PROVIDER=deepseek 可接入真实模型。")
    # 以导入字符串方式启动：uvicorn 会自行 import gongshitu.api.app:app（工厂在模块级已执行）。
    uvicorn.run("gongshitu.api.app:app", host=host, port=port, reload=False)
