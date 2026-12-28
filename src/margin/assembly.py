"""组件组装：按配置把语料、检索器、模型客户端拼起来。

脚本（scripts/run_episode.py）和后台 worker 用的是同一套组件，组装代码只写这一份，
两边不会因为各自拼装而出现“脚本里能答对、服务里答错”的差异。
"""

from __future__ import annotations

from .db import get_engine
from .harness.prompt import HarnessVersion
from .llm import OpenAICompatibleClient
from .retrieval import Corpus, HybridRetriever
from .retrieval.alias import AliasCatalog
from .retrieval.dense import DenseSearcher, EmbeddingClient
from .settings import Settings


def build_retriever(settings: Settings) -> tuple[Corpus, HybridRetriever]:
    """加载语料和三路检索。文档换过版本后要重建 BM25 索引（几分钟），之后从缓存加载。"""
    corpus = Corpus.load(get_engine())
    aliases = AliasCatalog.load(settings.alias_path)
    dense = None
    if settings.embedding_base_url:  # 配了 embedding 服务才开向量检索
        embedder = EmbeddingClient(settings.embedding_base_url, settings.embedding_model)
        dense = DenseSearcher(get_engine(), embedder, corpus.document_ids)
    retriever = HybridRetriever.create(
        corpus, cache_dir=settings.cache_dir / "bm25" / corpus.fingerprint,
        aliases=aliases, dense=dense,
    )
    return corpus, retriever


# 自训模型按训练时的采样参数调用（和 RC6-C 评测同一组），否则测到的不是训练出来的那个行为：
# 温度 0.6、开思考、单次最多 5000 token。max_tokens 放在这里会覆盖调用方传的值
# （Harness 默认 8192、理解题目 2000、撰写回答 4000），三处都按训练时的 5000
LOCAL_SAMPLING = {"temperature": 0.6, "max_tokens": 5000,
                  "chat_template_kwargs": {"enable_thinking": True}}
# 自己部署的通用模型（Qwen4）：长度按各步骤传的来，思考强度在启动服务时定
DEPLOYED_SAMPLING = {"temperature": 0.6, "chat_template_kwargs": {"enable_thinking": True}}


def build_llm(settings: Settings, model: str, replica: int = 0) -> OpenAICompatibleClient:
    """replica：自训模型有几个副本（一张卡一个）时用哪一个，按序号取余；网关的模型不用它。"""
    urls = settings.local_models.get(model)
    if urls:
        trained = model in settings.trained_models
        return OpenAICompatibleClient(urls[replica % len(urls)], model, parallel_tools=not trained,
                                      extra_body=LOCAL_SAMPLING if trained else DEPLOYED_SAMPLING)
    return OpenAICompatibleClient(
        settings.llm_base_url, model, settings.llm_api_key.get_secret_value(), parallel_tools=True,
        extra_body={"reasoning_effort": settings.llm_reasoning_effort},
    )


def harness_version_of(settings: Settings, model: str) -> HarnessVersion:
    """自训模型用训练时的提示词（一轮一个工具）；通用大模型一轮可以调用多个工具。"""
    return settings.harness_version if model in settings.trained_models else "multi_tool"
