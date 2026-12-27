"""删掉不再读写的旧表和旧列

Revision ID: 0016
Revises: 0015

block_vectors         旧的向量表，内容在迁移 0013 之后已经搬进 blocks.embedding
attempts.checkpoint   以前自己写的断点，改由 LangGraph 存以后（迁移 0014）不再读写
attempts.last_step    同上

数据删了不能恢复：回退只会建回空的表和列，里面的内容要用升级前的备份找回来。升级前先备份数据库；
还有向量没搬进 blocks 时会停下，不删。
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    missing = op.get_bind().scalar(sa.text(
        "SELECT count(*) FROM block_vectors v WHERE NOT EXISTS ("
        " SELECT 1 FROM blocks b JOIN documents d ON d.id = b.document_id"
        " WHERE d.owner_id IS NULL AND d.version = 1 AND b.block_id = v.block_id"
        "   AND b.embedding IS NOT NULL)"))
    if missing:
        raise RuntimeError(f"还有 {missing} 条向量没有搬进 blocks，"
                           "先用旧版本的 scripts/import_corpus.py 导入一次再升级")
    op.drop_table("block_vectors")
    op.drop_column("attempts", "checkpoint")
    op.drop_column("attempts", "last_step")


def downgrade() -> None:
    op.add_column("attempts", sa.Column("last_step", sa.Integer))
    op.add_column("attempts", sa.Column("checkpoint", JSONB))
    op.create_table(
        "block_vectors",
        sa.Column("block_id", sa.Text, primary_key=True),
        sa.Column("doc_id", sa.Text, nullable=False),
        sa.Column("embedding", Vector(1024), nullable=False),
    )
