# CommerceAgent

CommerceAgent 是一个中文电商售后工作台。通过对话查询订单、库存、商品规格和售后政策，也可以发起模拟退换货。LangGraph 保存会话状态，MCP 提供业务工具，PostgreSQL 保存订单和审批记录。需要办理的操作会先生成确认卡，由用户确认后提交。

商品知识库支持 BM25 与 Qdrant 向量检索，并提供参考政策和公开历史交易的浏览页面。工作台还支持保存和清除演示账号的偏好与订单上下文。

## 快速体验

使用 Python 3.11–3.13 在项目根目录运行。此命令仅用临时 SQLite 即可体验缺货转退货、审批和重复提交保护。

```sh
python demo.py
```

## 启动工作台

准备 [uv](https://docs.astral.sh/uv/getting-started/installation/)、[Docker Compose](https://docs.docker.com/compose/install/) 和 [Ollama](https://ollama.com/)。Ollama 服务使用默认本机地址 127.0.0.1:11434。

1. 将 `.env.example` 复制为 `.env`。PowerShell 使用 `Copy-Item .env.example .env`，macOS 和 Linux 使用 `cp .env.example .env`。
2. 在项目根目录启动依赖和工作台。

```sh
uv sync --locked --no-dev
docker compose up -d --wait db
ollama pull qwen3:8b
ollama pull qwen3-embedding:0.6b
uv run --locked --no-dev --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8791
```

首次启动会初始化演示店铺和公开数据，等终端显示应用启动完成后打开 [售后工作台](http://127.0.0.1:8791/)。选择 U01，可以发送“订单 A701 付了多少钱？”或“A701 的白鞋没穿过，请帮我换成 42 码。”。确认卡可以提交模拟申请或取消。[数据与知识库](http://127.0.0.1:8791/data) 支持查看商品、参考政策和历史交易。

`MODEL_ID` 可设为已安装的 Ollama 对话模型。嵌入模型未安装时，商品和政策仍可通过 BM25 检索。也可使用本机现有 PostgreSQL，在 `.env` 中将 `DATABASE_URL` 指向一个新的演示数据库。

工作台面向本机演示。数据库和工作台默认绑定到 127.0.0.1。结束时按 Ctrl+C 停止工作台，再执行 `docker compose down` 停止数据库。

## 数据来源

发布包包含虚构店铺样例、τ-bench Retail 的模拟订单与商品，以及 UCI Online Retail 的只读交易档案。数据用途、加工说明和许可见 [数据来源](data/SOURCES.md)。
