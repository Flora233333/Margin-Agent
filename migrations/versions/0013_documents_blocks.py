"""文档表 documents 和段落表 blocks：段落原文从 JSONL 文件搬进数据库

Revision ID: 0013
Revises: 0012

为什么要搬：
  以前段落原文在 blocks.jsonl 里，只有向量在库里（block_vectors）。接下来文档会有新旧两版、
  用户还会自己上传，文件里记不了“这份归谁、是第几版、解析到哪一步”，删除时也没法和向量一起删。

为什么新建表，不在 block_vectors 上加列：
  旧表原样留着，新版有问题可以直接退回去用。稳定之后再单独删（迁移 0016）。

数据不在这里导入：migrate 容器里没有语料文件，集成测试也是从空库执行全部迁移的。
导入用 scripts/import_corpus.py。
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("owner_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("doc_key", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("file_path", sa.Text),
        sa.Column("pages", sa.Integer),
        sa.Column("parsed_pages", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text),
        sa.Column("lease_owner", sa.Text),
        sa.Column("lease_epoch", sa.Integer, nullable=False, server_default="0"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("scope IN ('public', 'library', 'temp')", name="ck_documents_scope"),
        sa.CheckConstraint(
            "status IN ('pending', 'parsing', 'embedding', 'ready', 'failed', 'deleting')",
            name="ck_documents_status"),
        # 公共文档没有主人，用户的文档必须有主人
        sa.CheckConstraint("(scope = 'public') = (owner_id IS NULL)", name="ck_documents_owner"),
        # 只有临时文件会到期
        sa.CheckConstraint("(scope = 'temp') = (expires_at IS NOT NULL)",
                           name="ck_documents_expires"),
    )
    op.create_index("ux_documents_public_version", "documents", ["doc_key", "version"],
                    unique=True, postgresql_where=sa.text("owner_id IS NULL"))
    op.create_index("ux_documents_public_active", "documents", ["doc_key"],
                    unique=True, postgresql_where=sa.text("owner_id IS NULL AND is_active"))
    op.create_index("ix_documents_owner", "documents", ["owner_id"],
                    postgresql_where=sa.text("owner_id IS NOT NULL"))
    op.create_index(
        "ix_documents_todo", "documents", ["id"],
        postgresql_where=sa.text("status IN ('pending', 'parsing', 'embedding', 'deleting')"))
    op.create_index("ix_documents_expires", "documents", ["expires_at"],
                    postgresql_where=sa.text("expires_at IS NOT NULL"))

    op.create_table(
        "blocks",
        sa.Column("document_id", sa.BigInteger,
                  sa.ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("block_id", sa.Text, primary_key=True),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("section_id", sa.Text),
        sa.Column("section_path", JSONB),
        sa.Column("has_table", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("regions", JSONB),
        sa.Column("from_scan", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("embedding", Vector(1024)),
    )


def downgrade() -> None:
    op.drop_table("blocks")
    op.drop_table("documents")
