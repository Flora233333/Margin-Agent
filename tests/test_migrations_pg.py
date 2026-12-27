"""数据迁移的集成测试（真实 PostgreSQL）：已有数据在升级后仍然正确。

表结构迁移由 conftest 的 engine 夹具覆盖（每次测试会话从空库执行全部迁移）；
但空库测不到“改已有行”的数据迁移，这里先写入旧格式的数据，再退回、重新升级。
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from margin import runs
from margin.models import LLMCall

pytestmark = pytest.mark.integration

OWNER = 1


def old_step(attempt_id, step_no, tool_name, data=None, ok=True):
    """M2.5-1 之前的 step 事件：没有 citation_no。"""
    return {"attempt_id": attempt_id, "step_no": step_no, "tool_name": tool_name,
            "arguments": "{}", "result": {"ok": ok, "data": data or {}}, "reasoning": None}


def grounded(text):
    return {"doc_id": "jia_2023", "block_id": "jia_2023_b0001", "matched_text": text,
            "grounded": True}


def alembic_config(db):
    config = Config(Path(__file__).parents[1] / "alembic.ini")
    config.attributes["database_url"] = db.url.render_as_string(hide_password=False)
    return config


def test_upgrade_numbers_citations_in_existing_step_events(db):
    """升级前写下的题：迁移 0003 给旧的 step 事件补上引用编号，打开旧题时来源卡片不会消失。

    每次执行（attempt）单独编号；第二次执行（重新生成）从 1 重新开始。
    """
    run_id, _ = runs.create_run(db, OWNER, "k1", "甲公司2023年营业收入是多少亿元？", None, "num",
                                "DeepSeek")
    with Session(db) as session, session.begin():
        for payload in [
            old_step(1, 0, "search_docs"),
            old_step(1, 1, "cite", grounded("营业收入120.5亿元")),
            old_step(1, 2, "cite", grounded("营业收入120.5亿元")),
            old_step(1, 3, "cite", grounded("同比增长12.4%")),
            old_step(2, 0, "cite", grounded("同比增长12.4%")),
        ]:
            runs.add_event(session, run_id, "step", payload)

    config = alembic_config(db)
    command.downgrade(config, "0002")
    command.upgrade(config, "head")

    events, _ = runs.events_after(db, OWNER, run_id, 0)
    numbers = [(e.payload["attempt_id"], e.payload["citation_no"])
               for e in events if e.type == "step"]
    assert numbers == [(1, None), (1, 1), (1, None), (1, 2), (2, 1)]


def test_upgrade_moves_guessed_format_out_of_answer_format(db):
    """迁移 0006：0004 之后页面上提交的题（有标题），answer_format 是理解题目猜的，
    挪到 guessed_format；之前在页面上手选格式的旧题（没有标题）保持不变。
    否则重新生成时，猜的格式会被当成给定的格式严格校验。"""
    config = alembic_config(db)
    command.downgrade(config, "0005")
    with db.begin() as conn:
        conn.execute(text(
            "INSERT INTO runs (owner_id, idempotency_key, question, answer_format, title, model) "
            "VALUES (1, 'old', '甲公司营业收入？', 'num', NULL, 'DeepSeek'), "
            "(1, 'new', '有什么时间要求？', 'date', '时间要求', 'DeepSeek')"))
    command.upgrade(config, "head")

    with db.connect() as conn:
        rows = conn.execute(text(
            "SELECT idempotency_key, answer_format, guessed_format FROM runs ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [("old", "num", None), ("new", None, "date")]


def test_upgrade_0014_keeps_old_steps_readable_and_allows_two_items(db):
    """迁移 0014：旧步骤的轮次等于步骤号；同一个步骤号可以出现在不同的项里，同一项里仍不能重复。"""
    config = alembic_config(db)
    command.downgrade(config, "0013")
    with db.begin() as conn:
        run_id = conn.execute(text(
            "INSERT INTO runs (owner_id, idempotency_key, question, model) "
            "VALUES (1, 'pre-0014', '甲公司营业收入？', 'DeepSeek') RETURNING id")).scalar_one()
        attempt_id = conn.execute(text(
            "INSERT INTO attempts (run_id, attempt_no, trigger, model) "
            "VALUES (:run_id, 1, 'submit', 'DeepSeek') RETURNING id"),
            {"run_id": run_id}).scalar_one()
        conn.execute(text(
            "INSERT INTO steps (attempt_id, step_no, tool_name, arguments, result, llm_ms,"
            " prompt_tokens, completion_tokens) VALUES (:a, 2, 'cite', '{}', '{}', 0, 0, 0)"),
            {"a": attempt_id})

    command.upgrade(config, "head")
    command.check(config)  # ORM 模型和数据库结构一致

    with db.begin() as conn:
        assert conn.execute(text("SELECT item_no, step_no, turn FROM steps")).one() == (0, 2, 2)
        again = "INSERT INTO steps (attempt_id, item_no, step_no, turn, tool_name, arguments,"\
            " result, llm_ms, prompt_tokens, completion_tokens)"\
            " VALUES (:a, :item, 2, 0, 'cite', '{}', '{}', 0, 0, 0)"
        conn.execute(text(again), {"a": attempt_id, "item": 1})
        with pytest.raises(IntegrityError):
            conn.execute(text(again), {"a": attempt_id, "item": 1})


def test_upgrade_0015_counts_old_takeovers_and_sets_deadline_of_running_attempts(db):
    """迁移 0015：接管次数以前靠事件推算，升级时按事件数回填；正在跑的执行补上截止时间，
    否则巡检拿空的截止时间比较，永远判不了超时。"""
    config = alembic_config(db)
    command.downgrade(config, "0014")
    with db.begin() as conn:
        conn.execute(text(
            "INSERT INTO runs (owner_id, idempotency_key, question, model)"
            " VALUES (1, 'pre-0015', '甲公司营业收入？', 'DeepSeek')"))
        conn.execute(text(
            "INSERT INTO attempts (run_id, attempt_no, trigger, model, status, started_at)"
            " SELECT id, 1, 'submit', 'DeepSeek', 'running', now() FROM runs"))
        conn.execute(text(
            "INSERT INTO events (run_id, seq, type, payload)"
            " SELECT run_id, n, 'attempt_started', jsonb_build_object('attempt_id', id)"
            " FROM attempts, generate_series(1, 3) n"))

    command.upgrade(config, "head")
    command.check(config)
    with db.connect() as conn:
        assert conn.execute(text(
            "SELECT takeovers, deadline_at = started_at + interval '20 minutes' FROM attempts"
        )).one() == (2, True)


def test_upgrade_0011_creates_llm_calls_table_and_passes_alembic_check(db):
    """迁移 0011：新建 llm_calls 调用账本表，ORM 定义与数据库结构通过 alembic check，
    且半截失败调用的 NULL Token 与 0ms 首字延迟都能原样落库。"""
    from datetime import UTC, datetime

    config = alembic_config(db)
    command.downgrade(config, "0010")
    with db.begin() as conn:
        run_id = conn.execute(
            text(
                "INSERT INTO runs (owner_id, idempotency_key, question, model) "
                "VALUES (1, 'pre-0011', '甲公司营业收入？', 'DeepSeek') RETURNING id"
            )
        ).scalar_one()
        attempt_id = conn.execute(
            text(
                "INSERT INTO attempts (run_id, attempt_no, trigger, model) "
                "VALUES (:run_id, 1, 'submit', 'DeepSeek') RETURNING id"
            ),
            {"run_id": run_id},
        ).scalar_one()

    command.upgrade(config, "head")
    command.check(config)

    t0 = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    with Session(db) as session, session.begin():
        failed_call = LLMCall(
            attempt_id=attempt_id,
            lease_epoch=1,
            purpose="harness",
            step_no=0,
            model="DeepSeek",
            started_at=t0,
            wait_ms=12,
            first_token_ms=0,
            duration_ms=450,
            prompt_tokens=None,
            completion_tokens=None,
            status="LLMIncompleteStream",
        )
        session.add(failed_call)

    with Session(db) as session:
        saved = session.query(LLMCall).filter_by(attempt_id=attempt_id).one()
        assert saved.turn_retry == 0
        assert saved.http_retry == 0
        assert saved.first_token_ms == 0
        assert saved.prompt_tokens is None
        assert saved.completion_tokens is None
        assert saved.created_at is not None


def test_upgrade_0012_adds_sliding_window_metrics_indexes_and_passes_alembic_check(db):
    """迁移 0012：补齐 5 分钟滑窗监控索引，alembic check 零差异且查询计划可命中索引。"""
    config = alembic_config(db)
    command.downgrade(config, "0011")
    command.upgrade(config, "head")
    command.check(config)

    expected = {
        "ix_attempts_finished_at",
        "ix_steps_created_at",
        "ix_llm_calls_created_at",
        "ix_events_created_at",
    }
    with db.begin() as conn:
        present = {
            row[0]
            for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
            ).all()
        }
        assert expected.issubset(present)

        # 关闭顺序扫描以验证优化器对 5m 滑窗谓词确实能选出这 4 个索引（小空表默认倾向 Seq Scan）
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        checks = [
            (
                "SELECT count(*) FROM attempts WHERE finished_at >= now() - interval '5 minutes'",
                "ix_attempts_finished_at",
            ),
            (
                "SELECT count(*) FROM llm_calls WHERE created_at >= now() - interval '5 minutes'",
                "ix_llm_calls_created_at",
            ),
            (
                "SELECT count(*) FROM events WHERE created_at >= now() - interval '5 minutes'",
                "ix_events_created_at",
            ),
            (
                "SELECT count(*) FROM steps WHERE created_at >= now() - interval '5 minutes'",
                "ix_steps_created_at",
            ),
        ]
        for sql, idx_name in checks:
            plan = "\n".join(r[0] for r in conn.execute(text(f"EXPLAIN {sql}")).all())
            assert idx_name in plan, plan


def test_upgrade_0016_refuses_to_drop_vectors_that_were_never_copied(db):
    """迁移 0016 会删掉旧的向量表：还有向量没搬进 blocks 时必须停下，删了就要重新算几十个小时。"""
    config = alembic_config(db)
    command.downgrade(config, "0015")
    with db.begin() as conn:
        conn.execute(text(
            "INSERT INTO block_vectors (block_id, doc_id, embedding)"
            " VALUES ('jia_b0001', 'jia', array_fill(1, ARRAY[1024])::vector)"))
    with pytest.raises(RuntimeError, match="还有 1 条向量没有搬进 blocks"):
        command.upgrade(config, "head")

    with db.begin() as conn:
        document_id = conn.scalar(text(
            "INSERT INTO documents (doc_key, title, scope, status, is_active)"
            " VALUES ('jia', '甲', 'public', 'ready', true) RETURNING id"))
        conn.execute(text(
            "INSERT INTO blocks (document_id, block_id, ordinal, text, embedding)"
            " SELECT :d, block_id, 0, '原文', embedding FROM block_vectors"), {"d": document_id})
    command.upgrade(config, "head")
    command.check(config)
