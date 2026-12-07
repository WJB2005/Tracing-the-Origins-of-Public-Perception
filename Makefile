PY ?= python
PORT ?= 8000

.PHONY: help install dev test lint eval run demo docker clean

help:
	@echo "make install  - 安装运行时依赖"
	@echo "make dev      - 安装运行时 + 开发依赖"
	@echo "make test     - 运行全部测试"
	@echo "make lint     - 运行 ruff 静态检查"
	@echo "make eval     - 跑黄金集评估门槛"
	@echo "make run      - 启动 Web 服务（http://127.0.0.1:$(PORT)）"
	@echo "make demo     - 离线跑完所有演示案例"
	@echo "make docker   - 构建并启动容器"

install:
	$(PY) -m pip install -r requirements.txt

dev:
	$(PY) -m pip install -r requirements-dev.txt

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .

eval:
	$(PY) -m gongshitu.eval

run:
	$(PY) run_api.py --port $(PORT)

demo:
	$(PY) -m gongshitu.cli demo

docker:
	docker compose -f deploy/compose.yaml up --build

clean:
	rm -rf .pytest_cache .ruff_cache .coverage htmlcov build dist
