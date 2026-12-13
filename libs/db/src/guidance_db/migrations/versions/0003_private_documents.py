"""private documents: document, document_field, private_passage, ingest_job, guidance_worker role

Revision ID: 0003
Revises: 0002

Every table has ``owner_user_id`` and ENABLE + FORCE row level security with the fail-closed
owner policy. Child tables reference ``document (id, owner_user_id)`` so a child can never
point at a document of another owner (foreign key checks bypass RLS; this closes that gap).

DELIBERATE EXCEPTION: ``guidance_worker`` (the background worker's login role) may SELECT and
claim ALL rows of ``ingest_job`` because it cannot act as a user before it has claimed a job.
On every other private table it has only the normal owner policy, so it sees nothing until it
sets ``app.current_user_id`` to the job's owner. Its UPDATE on ``ingest_job`` is limited by column
grants to the queue-bookkeeping columns, so it cannot reassign ``owner_user_id``.
"""

from alembic import op

revision = "0003"
down_revision = "0002"

_CREATE_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'guidance_worker') THEN
        CREATE ROLE guidance_worker LOGIN PASSWORD 'guidance_worker'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
    END IF;
END
$$
"""

_GRANT_CONNECT = """
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO guidance_worker', current_database());
END
$$
"""

_REVOKE_CONNECT = """
DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM guidance_worker', current_database());
END
$$
"""

_OWNER_EXPR = "owner_user_id = nullif(current_setting('app.current_user_id', true), '')"
_TABLES = ("document", "document_field", "private_passage", "ingest_job")


def _owner_policy(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_owner ON {table} FOR ALL TO PUBLIC "
        f"USING ({_OWNER_EXPR}) WITH CHECK ({_OWNER_EXPR})"
    )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE document (
            id text PRIMARY KEY,
            owner_user_id text NOT NULL,
            kind text NOT NULL
                CHECK (kind IN ('policy', 'claim_form', 'bill', 'other')),
            content_type text NOT NULL,
            size_bytes integer NOT NULL CHECK (size_bytes >= 0),
            page_count integer,
            sha256 text NOT NULL,
            blob_key text NOT NULL,
            status text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'processing', 'ready', 'needs_review', 'failed')),
            error_code text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (id, owner_user_id)
        )
        """
    )
    op.execute("CREATE INDEX document_owner_idx ON document (owner_user_id, created_at)")

    op.execute(
        """
        CREATE TABLE document_field (
            document_id text NOT NULL,
            owner_user_id text NOT NULL,
            name text NOT NULL,
            value text,
            page integer,
            quote text,
            PRIMARY KEY (document_id, name),
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX document_field_owner_idx ON document_field (owner_user_id)")

    op.execute(
        """
        CREATE TABLE private_passage (
            id text PRIMARY KEY,
            document_id text NOT NULL,
            owner_user_id text NOT NULL,
            page integer,
            heading text,
            text text NOT NULL,
            embedding vector(1024),
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX private_passage_document_idx ON private_passage (document_id)")
    op.execute("CREATE INDEX private_passage_owner_idx ON private_passage (owner_user_id)")
    op.execute("CREATE INDEX private_passage_tsv_idx ON private_passage USING gin (tsv)")
    op.execute(
        "CREATE INDEX private_passage_embedding_idx ON private_passage "
        "USING hnsw (embedding vector_cosine_ops)"
    )

    op.execute(
        """
        CREATE TABLE ingest_job (
            id text PRIMARY KEY,
            document_id text NOT NULL,
            owner_user_id text NOT NULL,
            state text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'running', 'done', 'failed')),
            attempts integer NOT NULL DEFAULT 0,
            run_after timestamptz NOT NULL DEFAULT now(),
            error_code text,
            locked_by text,
            locked_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX ingest_job_document_idx ON ingest_job (document_id)")
    op.execute("CREATE INDEX ingest_job_owner_idx ON ingest_job (owner_user_id)")
    op.execute(
        "CREATE INDEX ingest_job_queue_idx ON ingest_job (run_after, created_at) "
        "WHERE state = 'queued'"
    )

    op.execute(_CREATE_ROLE)
    op.execute(_GRANT_CONNECT)
    op.execute("GRANT USAGE ON SCHEMA public TO guidance_worker")
    # Start from nothing for the roles that must not see private data by default.
    for role in ("guidance_public", "guidance_worker"):
        op.execute(f"REVOKE ALL ON {', '.join(_TABLES)} FROM {role}")

    for table in _TABLES:
        _owner_policy(table)
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO guidance_app")

    # guidance_worker: owner policy + user context everywhere, except the ingest_job exception.
    op.execute(
        "GRANT SELECT, UPDATE (status, error_code, page_count, updated_at) ON document "
        "TO guidance_worker"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON document_field, private_passage TO guidance_worker"
    )
    op.execute(
        "GRANT SELECT, UPDATE (state, attempts, run_after, error_code, locked_by, locked_at) "
        "ON ingest_job TO guidance_worker"
    )
    op.execute(
        "CREATE POLICY ingest_job_worker_select ON ingest_job FOR SELECT TO guidance_worker "
        "USING (true)"
    )
    op.execute(
        "CREATE POLICY ingest_job_worker_update ON ingest_job FOR UPDATE TO guidance_worker "
        "USING (true) WITH CHECK (true)"
    )


def downgrade() -> None:
    # Dropping the tables drops their policies, grants and indexes.
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("REVOKE USAGE ON SCHEMA public FROM guidance_worker")
    op.execute(_REVOKE_CONNECT)
    # The role is cluster-wide and may serve other databases; it is not dropped.
