"""knowledge_passage (public shared content) and the read-only guidance_public role

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"

_CREATE_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'guidance_public') THEN
        CREATE ROLE guidance_public LOGIN PASSWORD 'guidance_public'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
    END IF;
END
$$
"""

_GRANT_CONNECT = """
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO guidance_public', current_database());
END
$$
"""

_REVOKE_CONNECT = """
DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM guidance_public', current_database());
END
$$
"""


def upgrade() -> None:
    # Shared, PUBLIC content only: no owner column and no row level security on purpose.
    # Never store anything user specific here.
    op.execute(
        """
        CREATE TABLE knowledge_passage (
            id text PRIMARY KEY,
            parent_id text NOT NULL,
            source_id text NOT NULL,
            title text NOT NULL,
            section text,
            version text,
            language text NOT NULL DEFAULT 'en',
            line_of_business text,
            source_type text NOT NULL,
            text text NOT NULL,
            parent_text text NOT NULL,
            content_hash text NOT NULL,
            embedding vector(1024),
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            status text NOT NULL DEFAULT 'synthetic',
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX knowledge_passage_tsv_idx ON knowledge_passage USING gin (tsv)")
    op.execute(
        "CREATE INDEX knowledge_passage_embedding_idx ON knowledge_passage "
        "USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute("CREATE INDEX knowledge_passage_source_idx ON knowledge_passage (source_id)")

    op.execute(_CREATE_ROLE)
    op.execute(_GRANT_CONNECT)
    op.execute("GRANT USAGE ON SCHEMA public TO guidance_public")
    # Whatever 0001's default privileges or PUBLIC might have given: start from nothing.
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM guidance_public")
    op.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM guidance_public")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM guidance_public"
    )
    op.execute("GRANT SELECT ON knowledge_passage TO guidance_public")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON knowledge_passage TO guidance_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS knowledge_passage")
    op.execute("REVOKE USAGE ON SCHEMA public FROM guidance_public")
    op.execute(_REVOKE_CONNECT)
    # The role is cluster-wide and may serve other databases; it is not dropped.
