"""配置：所有 MARGIN_ 开头的环境变量集中读进一个有类型的 Settings 对象。

取值优先级：真实环境变量 > .env 文件 > 这里写的默认值。
本机开发时值来自 .env；容器里由 compose 的 environment 传入（路径、主机名和本机不同）。

为什么用 pydantic-settings 而不是到处 os.environ[...]：
    - 缺了必填项，启动时就报错并指出是哪一项，而不是跑到一半才 KeyError；
    - 类型自动转换（字符串 -> Path / int），密钥用 SecretStr，打印时显示成 **********。
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Literal

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_prefix：字段 llm_model 对应环境变量 MARGIN_LLM_MODEL（不区分大小写）。
    # extra="ignore"：.env 里还有只给 compose 用的变量（如 MARGIN_PG_PASSWORD），这里用不到。
    # hide_input_in_errors：配置校验失败时，报错信息里不带输入值，密钥不会出现在日志里。
    model_config = SettingsConfigDict(
        env_prefix="MARGIN_", env_file=".env", env_file_encoding="utf-8", extra="ignore",
        hide_input_in_errors=True,
    )

    # ---- 模型（OpenAI 兼容接口）----
    llm_base_url: str
    llm_model: str = "DeepSeek"  # 默认模型（模型网关主用）；脚本可用 --model 临时换
    llm_api_key: SecretStr = SecretStr("")
    # 上面这个接口的模型思考多深，所有步骤共用。不传时 DeepSeek 默认是 high；自训模型不看这一项
    llm_reasoning_effort: Literal["low", "high", "max"] = "low"
    # 自己部署的模型（GPU 服务器上的 llama.cpp 或 vLLM）：模型名 -> 地址列表，一个副本一个地址。
    # 不在表里的模型走上面的网关。
    # 环境变量写 JSON，例如 MARGIN_LOCAL_MODELS={"C2": ["http://127.0.0.1:18080/v1", "http://127.0.0.1:18081/v1"]}
    local_models: dict[str, list[str]] = {}
    # 上面这些里，哪些是自己训练的：按训练时的提示词和采样参数调用，一轮只用一个工具
    trained_models: list[str] = ["C2", "C3"]
    # 深度调研的子 Agent 用哪个模型查资料，要在上面的 local_models 里，例如 "Qwen4-35B"。
    # 空 = 用主模型；配了但连不上时也会临时改用主模型
    research_sub_model: str | None = None
    # 审核初稿用哪个模型；空 = 用主模型，另开一次对话
    research_review_model: str | None = None
    # Harness 协议版本（M5-6 协议对齐 A/B 对照）：
    # - "rc6c"（默认）：原版提示词 + 仅笔记文本压缩，与 C2/C3 训练和默认线上行为完全一致；
    # - "rc6c_v2"：紧凑四段式笔记提示词 + 压缩后附只读已读 block / cite 状态，对齐 G4 专项 RL。
    harness_version: Literal["rc6c", "rc6c_v2"] = "rc6c"

    # ---- 语料 ----
    # 段落原文和向量在数据库里（scripts/import_corpus.py 导入），别名表还是文件
    alias_path: Path
    cache_dir: Path = Path(".cache")  # BM25 索引缓存放在 cache_dir/bm25
    # 公共文档的 PDF（只读）和用户上传的文件。documents.file_path 是相对这两个目录的路径
    public_files_dir: Path = Path("files/public")
    upload_dir: Path = Path("files/uploads")

    # ---- 基础服务 ----
    database_url: str
    # Celery 的任务队列（RabbitMQ，D19）。地址末尾的 // 表示默认的虚拟主机 "/"
    # （RabbitMQ 用虚拟主机隔离不同应用的队列，地址里的 "/" 要写成 %2F 或 //）
    broker_url: str = "amqp://margin:margin_dev@127.0.0.1:5672//"
    redis_url: str = "redis://127.0.0.1:6379/0"
    # 每个 worker 容器的子进程数（= 最多同时执行几道题）。compose 里 worker 的 --concurrency
    # 和 dispatcher 读的都是这一个变量：dispatcher 按“消费者数 × 它”算有几个空位（M1.6，有空位才发）
    worker_concurrency: int = 8
    embedding_base_url: str = ""  # 留空 = 不开向量检索，只用 BM25 + 别名两路
    mineru_base_url: str = ""  # 解析上传文件的 MinerU 服务；留空 = 不开放上传
    embedding_model: str = "rc6-local-qwen3emb06b-q8_0-v2"

    # ---- 登录与网关（M3a / M6）----
    # 改数据的请求只接受这些来源（Origin 头，api.check_origin）：网页从哪个地址打开就填哪个。
    # 默认同时放行 Compose Nginx 网关（8080）与本地 Vite 开发服务（5173）；
    # 上线换域名时写 JSON，例如 MARGIN_ALLOWED_ORIGINS=["https://margin.example.com"]
    allowed_origins: list[str] = ["http://localhost:8080", "http://localhost:5173"]
    # session cookie 只走 HTTPS（Secure 属性）。开发是 http，打开了浏览器就不发 cookie；
    # M6 上 HTTPS 后设 true
    cookie_secure: bool = False
    # 防暴力猜密码：同一个“用户名 + IP”在任意 login_window_seconds 秒内
    # 最多尝试 login_max_attempts 次
    login_max_attempts: int = 10
    # 同一个 IP 不管换多少个用户名，合计最多尝试几次（防拿一个常见密码挨个试账号）。
    # 公司、学校常常很多人共用一个出口 IP，所以比上面宽得多
    login_ip_max_attempts: int = 60
    login_window_seconds: int = 600

    # ---- 资源治理（M3b）----
    # 同一个模型在所有 worker 合计最多同时发起几个调用。
    # 某个模型要单独设上限时写 JSON，例如 MARGIN_MODEL_CONCURRENCY_OVERRIDES={"C2": 6}
    model_max_concurrency: PositiveInt = 20
    model_concurrency_overrides: dict[str, PositiveInt] = {}
    # 每个用户任意滑动 1 小时内最多新建几次执行（提交新题和点“重新生成”都算，幂等重放不算）
    hourly_submission_limit: PositiveInt = 20
    # 每个用户每天最多用多少 token（北京时间 0 点重新算），所有问答和深度调研合计
    daily_token_limit: PositiveInt = 10_000_000
    # 每个用户最多同时有几道题在执行或已派发在途（超出部分留在 outbox 排队，不拒绝提交）
    user_max_active_runs: PositiveInt = 3

    def allowed_models(self) -> set[str]:
        """允许在 POST /runs 选用的模型白名单（默认主模型 + 已配置的自训模型）。"""
        return {self.llm_model, *self.local_models}


@cache
def get_settings() -> Settings:
    """整个进程只读一次配置。"""
    return Settings()
