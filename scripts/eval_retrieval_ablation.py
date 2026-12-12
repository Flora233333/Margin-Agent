"""D4 / AB-4 检索四路消融与多轮 Agent 搜索跃迁评测脚本（M5-6）。

回答核心面试问题：
    “为什么不直接拿原问题做单路向量检索（标准 RAG），非要设计三路 RRF 混合检索 + 多轮 Agent 搜索？”

实验拆成两层单变量对照（仅使用 E80 中带离线 `given_docs` 真值标注的 40 道题做裁判）：
1. 离线单次检索四组消融（固定相同查询词，逐步叠加召回路）：
   - R1：仅 BM25（`block_bm25`）
   - R2：仅向量检索（`chroma_dense_block`，pgvector + Qwen3-Embedding-0.6B）
   - R3：BM25 + 向量两路 RRF 融合
   - R4：BM25 + 向量 + 实体别名（`exact_entity`）三路 RRF 融合（线上实际配置）
2. 真实回放轨迹中的首轮搜索 vs 多轮改写搜索对比：
   - 统计第 1 次 `search_docs` 召回集合 vs 整题多轮 `search_docs` 累计召回集合在 `given_docs`
     上的宏平均 Recall 与“目标文档全找齐率（All-Hit）”跃迁幅度。
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from margin.assembly import build_retriever
from margin.eval import load_e80_tasks, percentile, select_eval_attempts
from margin.retrieval.hybrid import ROUTE_LIMIT, HybridRetriever, rrf_fuse
from margin.settings import get_settings

DEFAULT_E1_PATH = Path("../finetune/eval/sets/h1.1.0-rc/E1.jsonl")
DEFAULT_REFS_PATH = Path(".cache/e80_20261004/scoring_references.jsonl")

MODE_LABELS: dict[str, str] = {
    "R1_bm25": "R1 · 仅 BM25 词面检索",
    "R2_dense": "R2 · 仅 Dense 向量检索",
    "R3_bm25_dense": "R3 · BM25 + Dense 两路 RRF",
    "R4_bm25_dense_alias": "R4 · BM25 + Dense + Alias 三路 RRF（线上全量）",
}


def filter_tasks_with_given_docs(tasks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """筛出带离线 `given_docs` 标注的题目（E80 中共 40 题）。"""
    selected: list[dict[str, Any]] = []
    for task in tasks:
        given = [str(d) for d in (task.get("given_docs") or []) if str(d).strip()]
        if given:
            selected.append({**dict(task), "given_docs": given})
    return selected


def run_single_mode_query(
    retriever: HybridRetriever,
    mode: str,
    query: str,
    *,
    top_k: int = 8,
) -> list[dict[str, Any]]:
    """按指定消融挡位执行一次检索并返回融合后的前 top_k 个文档。

    之所以显式按挡位调用单路函数而非从 `retriever.search_docs` 结果里事后挑路，
    是为了真实测量每一挡位独立的检索耗时（例如纯 BM25 不触发 HTTP 向量编码）。
    """
    if mode == "R1_bm25":
        routes = {"block_bm25": retriever._bm25_route(query)}
        return rrf_fuse(routes, top_k)
    if mode == "R2_dense":
        if retriever.dense is None:
            raise RuntimeError("R2_dense 需要配置 MARGIN_EMBEDDING_BASE_URL 连接向量服务")
        routes = {"chroma_dense_block": retriever._dense_route(query)}
        return rrf_fuse(routes, top_k)
    if mode == "R3_bm25_dense":
        if retriever.dense is None:
            raise RuntimeError("R3_bm25_dense 需要配置 MARGIN_EMBEDDING_BASE_URL 连接向量服务")
        routes = {
            "block_bm25": retriever._bm25_route(query),
            "chroma_dense_block": retriever._dense_route(query),
        }
        return rrf_fuse(routes, top_k)
    if mode == "R4_bm25_dense_alias":
        if retriever.dense is None or retriever.aliases is None:
            raise RuntimeError("R4_bm25_dense_alias 需要同时具备向量服务与实体别名表")
        routes = {
            "block_bm25": retriever._bm25_route(query),
            "exact_entity": retriever.aliases.search(query)[:ROUTE_LIMIT],
            "chroma_dense_block": retriever._dense_route(query),
        }
        return rrf_fuse(routes, top_k)
    raise ValueError(f"未知检索消融模式: {mode!r}")


def score_doc_hits(
    ranked_doc_ids: Sequence[str],
    given_docs: Sequence[str],
) -> dict[str, float | int | bool]:
    """计算单题检索结果相对于 `given_docs` 的召回率、全找齐标记与首个命中倒数排名（RR）。"""
    gold = list(dict.fromkeys(str(d) for d in given_docs if d))
    gold_set = set(gold)
    hit_set = set(ranked_doc_ids) & gold_set
    rr = 0.0
    for idx, doc_id in enumerate(ranked_doc_ids, 1):
        if doc_id in gold_set:
            rr = 1.0 / idx
            break
    return {
        "gold_count": len(gold_set),
        "hit_count": len(hit_set),
        "recall": len(hit_set) / len(gold_set) if gold_set else 0.0,
        "all_hit": gold_set <= hit_set if gold_set else False,
        "any_hit": bool(hit_set),
        "rr": rr,
    }


def _summarize_latency(latencies_ms: Sequence[float]) -> dict[str, float | None]:
    if not latencies_ms:
        return {"mean": None, "p50": None, "p95": None, "max": None}
    return {
        "mean": round(sum(latencies_ms) / len(latencies_ms), 2),
        "p50": percentile(latencies_ms, 0.50),
        "p95": percentile(latencies_ms, 0.95),
        "max": round(max(latencies_ms), 2),
    }


def evaluate_four_way_retrieval(
    tasks: Sequence[Mapping[str, Any]],
    retriever: HybridRetriever,
    *,
    top_k: int = 8,
    queries_by_task: Mapping[str, str] | None = None,
    modes: Sequence[str] = tuple(MODE_LABELS.keys()),
) -> dict[str, Any]:
    """在带 `given_docs` 的题集上运行四组检索消融。

    `queries_by_task` 为空时直接用原题目文本 `task["question"]` 查询（无 LLM 改写的纯检索基线）；
    也可传入 Agent 实际发出的首轮 `search_docs` 查询词做对比。
    """
    judged_tasks = filter_tasks_with_given_docs(tasks)
    if queries_by_task is not None:
        judged_tasks = [
            t for t in judged_tasks if str(queries_by_task.get(str(t["task_id"]), "")).strip()
        ]
    if not judged_tasks:
        raise ValueError("筛选后没有带有效查询词与 given_docs 的题目，无法执行检索消融")

    # 预热一次连接池与向量服务，避免首条查询把 TCP 建连耗时算进第 1 个样本
    if retriever.dense is not None and "R2_dense" in modes:
        run_single_mode_query(retriever, "R2_dense", "预热检索连接", top_k=1)

    results_by_mode: dict[str, Any] = {}
    for mode in modes:
        recalls: list[float] = []
        rrs: list[float] = []
        latencies_ms: list[float] = []
        total_gold = 0
        total_hit = 0
        all_hit_count = 0
        any_hit_count = 0
        per_task: list[dict[str, Any]] = []

        for task in judged_tasks:
            tid = str(task["task_id"])
            query = (
                str(queries_by_task[tid]).strip()
                if queries_by_task is not None
                else str(task["question"]).strip()
            )
            t0 = time.perf_counter()
            hits = run_single_mode_query(retriever, mode, query, top_k=top_k)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            ranked_ids = [str(row["doc_id"]) for row in hits[:top_k]]
            scored = score_doc_hits(ranked_ids, task["given_docs"])

            latencies_ms.append(elapsed_ms)
            recalls.append(float(scored["recall"]))
            rrs.append(float(scored["rr"]))
            total_gold += int(scored["gold_count"])
            total_hit += int(scored["hit_count"])
            all_hit_count += int(bool(scored["all_hit"]))
            any_hit_count += int(bool(scored["any_hit"]))
            per_task.append(
                {
                    "task_id": tid,
                    "query": query,
                    "given_docs": list(task["given_docs"]),
                    "top_docs": ranked_ids,
                    "recall": round(float(scored["recall"]), 4),
                    "all_hit": bool(scored["all_hit"]),
                    "latency_ms": round(elapsed_ms, 2),
                }
            )

        n = len(judged_tasks)
        results_by_mode[mode] = {
            "label": MODE_LABELS.get(mode, mode),
            "task_count": n,
            "top_k": top_k,
            "total_gold_docs": total_gold,
            "total_hit_docs": total_hit,
            "macro_recall": round(sum(recalls) / n, 4),
            "micro_recall": round(total_hit / total_gold, 4) if total_gold else 0.0,
            "all_hit_count": all_hit_count,
            "all_hit_rate": round(all_hit_count / n, 4),
            "any_hit_count": any_hit_count,
            "any_hit_rate": round(any_hit_count / n, 4),
            "mrr": round(sum(rrs) / n, 4),
            "latency_ms": _summarize_latency(latencies_ms),
            "per_task": per_task,
        }

    return {
        "task_count": len(judged_tasks),
        "top_k": top_k,
        "modes": results_by_mode,
    }


def load_replay_runs(replay_dir: Path) -> tuple[str, set[str], dict[str, dict[str, Any]]]:
    """从 eval_replay 输出目录读取目标模型名、实际参评题号集合与对应详情 JSON。"""
    summary_path = replay_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    target_model = str(summary["model"])
    evaluated_ids = {str(r["task_id"]) for r in (summary.get("per_task") or []) if r.get("task_id")}
    runs_dir = replay_dir / "runs"
    runs_by_task: dict[str, dict[str, Any]] = {}
    for run_file in sorted(runs_dir.glob("*.json")):
        if not evaluated_ids or run_file.stem in evaluated_ids:
            runs_by_task[run_file.stem] = json.loads(run_file.read_text(encoding="utf-8"))
    return target_model, evaluated_ids, runs_by_task


def extract_first_search_queries(
    tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    target_model: str,
) -> dict[str, str]:
    """提取每道题在标准自动容错 Attempt 中发出的第 1 条 `search_docs` 查询词。"""
    queries: dict[str, str] = {}
    for task in filter_tasks_with_given_docs(tasks):
        tid = str(task["task_id"])
        run = runs_by_task.get(tid)
        if not run:
            continue
        att = select_eval_attempts(run.get("attempts") or [], target_model)["auto"]
        if not att:
            continue
        for step in att.get("steps") or []:
            if step.get("tool_name") == "search_docs":
                res = step.get("result") or {}
                data = res.get("data") if res.get("ok") else None
                if isinstance(data, Mapping) and data.get("query"):
                    queries[tid] = str(data["query"])
                    break
    return queries


def analyze_trajectory_search_jump(
    tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    *,
    target_model: str,
    label: str = "",
    evaluated_ids: set[str] | None = None,
) -> dict[str, Any]:
    """统计真实轨迹中“第 1 次 search_docs”到“全程多轮 search_docs”的目标文档找齐率跃迁。"""
    scoped_tasks = (
        [t for t in tasks if str(t["task_id"]) in evaluated_ids]
        if evaluated_ids
        else list(tasks)
    )
    judged_tasks = filter_tasks_with_given_docs(scoped_tasks)
    if not judged_tasks:
        raise ValueError("参评范围内没有带 given_docs 的题目")

    n = len(judged_tasks)
    search_call_counts: list[int] = []
    first_recalls: list[float] = []
    multi_recalls: list[float] = []
    read_recalls: list[float] = []
    first_all_hits = 0
    multi_all_hits = 0
    read_all_hits = 0

    for task in judged_tasks:
        tid = str(task["task_id"])
        gold = list(task["given_docs"])
        run = runs_by_task.get(tid)
        att = (
            select_eval_attempts(run.get("attempts") or [], target_model)["auto"]
            if run is not None
            else None
        )
        steps = list((att or {}).get("steps") or [])

        first_docs: list[str] = []
        all_search_docs: list[str] = []
        read_docs: list[str] = []
        search_calls = 0

        for step in steps:
            res = step.get("result") or {}
            if not res.get("ok"):
                continue
            data = res.get("data") or {}
            tname = step.get("tool_name")
            if tname == "search_docs":
                search_calls += 1
                doc_ids = [
                    str(r["doc_id"])
                    for r in (data.get("results") or [])
                    if isinstance(r, Mapping) and r.get("doc_id")
                ]
                if search_calls == 1:
                    first_docs = doc_ids
                all_search_docs.extend(doc_ids)
            elif tname == "read_section" and data.get("doc_id"):
                read_docs.append(str(data["doc_id"]))
            elif (
                tname == "find_in_block"
                and data.get("doc_id")
                and int(data.get("matches_returned") or 0) > 0
            ):
                read_docs.append(str(data["doc_id"]))

        s_first = score_doc_hits(first_docs, gold)
        s_multi = score_doc_hits(all_search_docs, gold)
        s_read = score_doc_hits(read_docs, gold)

        search_call_counts.append(search_calls)
        first_recalls.append(float(s_first["recall"]))
        multi_recalls.append(float(s_multi["recall"]))
        read_recalls.append(float(s_read["recall"]))
        first_all_hits += int(bool(s_first["all_hit"]))
        multi_all_hits += int(bool(s_multi["all_hit"]))
        read_all_hits += int(bool(s_read["all_hit"]))

    first_macro = round(sum(first_recalls) / n, 4)
    multi_macro = round(sum(multi_recalls) / n, 4)
    first_all_rate = round(first_all_hits / n, 4)
    multi_all_rate = round(multi_all_hits / n, 4)
    return {
        "label": label or target_model,
        "model": target_model,
        "task_count": n,
        "mean_search_calls": round(sum(search_call_counts) / n, 2),
        "multi_search_tasks": sum(1 for c in search_call_counts if c >= 2),
        "first_search_macro_recall": first_macro,
        "first_search_all_hit_count": first_all_hits,
        "first_search_all_hit_rate": first_all_rate,
        "multi_turn_macro_recall": multi_macro,
        "multi_turn_all_hit_count": multi_all_hits,
        "multi_turn_all_hit_rate": multi_all_rate,
        "read_macro_recall": round(sum(read_recalls) / n, 4),
        "read_all_hit_count": read_all_hits,
        "read_all_hit_rate": round(read_all_hits / n, 4),
        "macro_recall_gain": round(multi_macro - first_macro, 4),
        "all_hit_rate_gain": round(multi_all_rate - first_all_rate, 4),
    }


def _pct(val: float) -> str:
    return f"{val * 100:.1f}%"


def _md_row(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def format_retrieval_ablation_markdown(report: Mapping[str, Any]) -> str:
    """将离线四路消融与在线多轮搜索跃迁渲染为清晰的 Markdown 报告。"""
    lines = [
        "# D4 / AB-4 检索四组消融与多轮搜索跃迁报告",
        "",
        (
            "> 裁判说明：仅以 E80 中带离线 `given_docs` 真值标注的题目作为客观评测集；"
            "线上运行时 `given_docs` 不传给模型。"
        ),
    ]

    sections = (
        (
            "question_query_ablation",
            "1. 原问题直查 · 四路检索消融（无 LLM 改写，单变量叠加召回路）",
        ),
        ("agent_first_query_ablation", "2. Agent 首轮改写查询词 · 四路检索消融"),
    )
    for section_key, title in sections:
        block = report.get(section_key)
        if not block:
            continue
        n = block["task_count"]
        k = block["top_k"]
        lines.extend(
            [
                "",
                f"## {title}（N=`{n}`，Top-`{k}`）",
                "",
                _md_row(
                    "检索配置",
                    f"宏平均 Recall@{k}",
                    f"微平均 Recall@{k}",
                    "目标文档全找齐率 (All-Hit)",
                    f"MRR@{k}",
                    "耗时均值 / P50 / P95",
                ),
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for mode_data in block["modes"].values():
            lat = mode_data["latency_ms"]
            all_hit_str = f"`{mode_data['all_hit_count']}/{n}` ({_pct(mode_data['all_hit_rate'])})"
            lat_str = f"`{lat['mean']}ms` / `{lat['p50']}ms` / `{lat['p95']}ms`"
            lines.append(
                _md_row(
                    mode_data["label"],
                    f"`{_pct(mode_data['macro_recall'])}`",
                    f"`{_pct(mode_data['micro_recall'])}`",
                    all_hit_str,
                    f"`{mode_data['mrr']:.3f}`",
                    lat_str,
                )
            )

    trajectories = report.get("trajectory_search_jumps") or []
    if trajectories:
        lines.extend(
            [
                "",
                "## 3. 在线轨迹：第 1 次 `search_docs` vs 多轮改写 `search_docs` 找齐率跃迁",
                "",
                _md_row(
                    "实验批次",
                    "题均搜索轮数",
                    "多轮搜索题数",
                    "首轮实际 Recall",
                    "多轮累计 Recall",
                    "首轮全找齐率",
                    "多轮全找齐率",
                    "全找齐跃迁",
                    "实际精读全覆盖",
                ),
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in trajectories:
            n = row["task_count"]
            first_hit = (
                f"`{row['first_search_all_hit_count']}/{n}`"
                f" ({_pct(row['first_search_all_hit_rate'])})"
            )
            multi_hit = (
                f"`{row['multi_turn_all_hit_count']}/{n}`"
                f" ({_pct(row['multi_turn_all_hit_rate'])})"
            )
            read_hit = f"`{row['read_all_hit_count']}/{n}` ({_pct(row['read_all_hit_rate'])})"
            lines.append(
                _md_row(
                    f"`{row['label']}`",
                    f"`{row['mean_search_calls']}`",
                    f"`{row['multi_search_tasks']}/{n}`",
                    f"`{_pct(row['first_search_macro_recall'])}`",
                    f"`{_pct(row['multi_turn_macro_recall'])}`",
                    first_hit,
                    multi_hit,
                    f"`+{row['all_hit_rate_gain'] * 100:.1f}pp`",
                    read_hit,
                )
            )

    lines.append("")
    return "\n".join(lines)


def _parse_labeled_dir(spec: str) -> tuple[str, Path]:
    if "=" in spec:
        label, raw = spec.split("=", 1)
        return label.strip(), Path(raw.strip())
    path = Path(spec.strip())
    return path.name, path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="D4 检索四组消融与多轮搜索跃迁分析")
    parser.add_argument("--e1-path", type=Path, default=DEFAULT_E1_PATH, help="E1.jsonl 路径")
    parser.add_argument(
        "--refs-path", type=Path, default=DEFAULT_REFS_PATH, help="scoring_references.jsonl 路径"
    )
    parser.add_argument("--top-k", type=int, default=8, help="每次检索取前 K 篇文档（默认 8）")
    parser.add_argument(
        "--skip-offline",
        action="store_true",
        help="跳过连接本地 PG/Embedding 的四路离线检索，仅分析已有回放轨迹",
    )
    parser.add_argument(
        "--first-query-replay",
        type=Path,
        default=None,
        help="可选：再用指定回放目录中 Agent 发出的第 1 条查询词跑一遍四路检索消融",
    )
    parser.add_argument(
        "--replay",
        action="append",
        default=[],
        metavar="LABEL=DIR",
        help="要分析多轮搜索跃迁的 eval_replay 输出目录（可传多次）",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("outputs/m5_eval/d4_retrieval_ablation.json"),
        help="JSON 输出路径",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=Path("outputs/m5_eval/d4_retrieval_ablation.md"),
        help="Markdown 报告输出路径",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    tasks = load_e80_tasks(args.e1_path, args.refs_path)
    report: dict[str, Any] = {}

    if not args.skip_offline:
        _, retriever = build_retriever(get_settings())
        report["question_query_ablation"] = evaluate_four_way_retrieval(
            tasks, retriever, top_k=args.top_k
        )
        if args.first_query_replay is not None:
            model_name, eval_ids, runs_map = load_replay_runs(args.first_query_replay)
            scoped = [t for t in tasks if not eval_ids or str(t["task_id"]) in eval_ids]
            first_queries = extract_first_search_queries(scoped, runs_map, model_name)
            report["agent_first_query_ablation"] = {
                "total_given_doc_tasks": len(filter_tasks_with_given_docs(scoped)),
                **evaluate_four_way_retrieval(
                    scoped, retriever, top_k=args.top_k, queries_by_task=first_queries
                ),
            }

    jumps: list[dict[str, Any]] = []
    for spec in args.replay:
        label, replay_dir = _parse_labeled_dir(spec)
        model_name, eval_ids, runs_map = load_replay_runs(replay_dir)
        jumps.append(
            analyze_trajectory_search_jump(
                tasks,
                runs_map,
                target_model=model_name,
                label=label,
                evaluated_ids=eval_ids,
            )
        )
    if jumps:
        report["trajectory_search_jumps"] = jumps

    md = format_retrieval_ablation_markdown(report)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    args.out_md.write_text(md, encoding="utf-8")
    print(f"[D4 完成] 已写入 {args.out_json} 与 {args.out_md}\n")
    print(md)


if __name__ == "__main__":
    main()
