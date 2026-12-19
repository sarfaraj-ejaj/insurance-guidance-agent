"""scanned documents: document_page, field confirmations, text source and quality columns

Revision ID: 0006
Revises: 0005

``document_page`` is written by the worker and read by the app. ``document_field_confirmation`` is
the user's own append-only record: the app may SELECT and INSERT only and the worker has no
privilege at all, so reprocessing cannot undo what a user said. Rows disappear only when the
document is deleted (the cascade runs as the table owner, so no DELETE grant is needed).

Both new tables use ENABLE + FORCE row level security with the fail-closed owner policy and a
composite ``(document_id, owner_user_id)`` foreign key. Migration 0001 default privileges hand
``guidance_app`` all four verbs on every new table, so everything is revoked before granting.
Columns added to existing tables are covered by their existing table-level grants.
"""

from alembic import op

revision = "0006"
down_revision = "0005"

_OWNER_EXPR = "owner_user_id = nullif(current_setting('app.current_user_id', true), '')"
_TABLES = ("document_page", "document_field_confirmation")
_ROLES = ("guidance_app", "guidance_public", "guidance_worker", "guidance_auth", "PUBLIC")
_TEXT_SOURCES = "('text_layer', 'ocr')"
_QUALITIES = "('good', 'poor', 'unreadable')"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE document_page (
            document_id text NOT NULL,
            owner_user_id text NOT NULL,
            page integer NOT NULL CONSTRAINT document_page_page_check CHECK (page >= 1),
            text_source text NOT NULL
                CONSTRAINT document_page_text_source_check CHECK (text_source IN {_TEXT_SOURCES}),
            quality text NOT NULL
                CONSTRAINT document_page_quality_check CHECK (quality IN {_QUALITIES}),
            confidence real
                CONSTRAINT document_page_confidence_check CHECK (confidence BETWEEN 0 AND 100),
            reasons text[] NOT NULL DEFAULT '{{}}',
            engine text,
            PRIMARY KEY (document_id, page),
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX document_page_owner_idx ON document_page (owner_user_id)")

    op.execute(
        """
        CREATE TABLE document_field_confirmation (
            id text PRIMARY KEY,
            document_id text NOT NULL,
            owner_user_id text NOT NULL,
            name text NOT NULL
                CONSTRAINT document_field_confirmation_name_check
                CHECK (name IN ('sum_insured', 'policy_start_date', 'policy_end_date',
                                'insured_name', 'policy_number', 'product_name')),
            version integer NOT NULL
                CONSTRAINT document_field_confirmation_version_check CHECK (version >= 1),
            action text NOT NULL
                CONSTRAINT document_field_confirmation_action_check
                CHECK (action IN ('confirmed', 'corrected', 'rejected')),
            value text,
            read_value text,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT document_field_confirmation_version_key UNIQUE (document_id, name, version),
            CONSTRAINT document_field_confirmation_value_check
                CHECK ((action = 'rejected') = (value IS NULL)),
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        "CREATE INDEX document_field_confirmation_owner_idx "
        "ON document_field_confirmation (owner_user_id)"
    )

    op.execute(
        f"""
        ALTER TABLE document_field
            ADD COLUMN text_source text NOT NULL DEFAULT 'text_layer'
                CONSTRAINT document_field_text_source_check CHECK (text_source IN {_TEXT_SOURCES}),
            ADD COLUMN confidence real
                CONSTRAINT document_field_confidence_check CHECK (confidence BETWEEN 0 AND 100),
            ADD COLUMN bbox real[]
                CONSTRAINT document_field_bbox_check CHECK (cardinality(bbox) = 4)
        """  # noqa: S608 (fixed fragments only)
    )
    op.execute(
        f"""
        ALTER TABLE private_passage
            ADD COLUMN text_source text NOT NULL DEFAULT 'text_layer'
                CONSTRAINT private_passage_text_source_check CHECK (text_source IN {_TEXT_SOURCES}),
            ADD COLUMN quality text NOT NULL DEFAULT 'good'
                CONSTRAINT private_passage_quality_check CHECK (quality IN {_QUALITIES})
        """  # noqa: S608
    )
    op.execute(
        "ALTER TABLE claim_item ADD COLUMN text_source text "
        f"CONSTRAINT claim_item_text_source_check CHECK (text_source IN {_TEXT_SOURCES})"
    )

    # One open job per document. The owner column keeps a foreign user's insert failing on the
    # foreign key instead of revealing that the document has an open job.
    op.execute(
        "CREATE UNIQUE INDEX ingest_job_open_document_key ON ingest_job "
        "(document_id, owner_user_id) WHERE state IN ('queued', 'running')"
    )

    for role in _ROLES:
        op.execute(f"REVOKE ALL ON {', '.join(_TABLES)} FROM {role}")
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_owner ON {table} FOR ALL TO PUBLIC "
            f"USING ({_OWNER_EXPR}) WITH CHECK ({_OWNER_EXPR})"
        )
    op.execute("GRANT SELECT ON document_page TO guidance_app")
    op.execute("GRANT SELECT, INSERT, DELETE ON document_page TO guidance_worker")
    op.execute("GRANT SELECT, INSERT ON document_field_confirmation TO guidance_app")


def downgrade() -> None:
    # Dropping tables and columns drops their policies, grants and constraints.
    op.execute("DROP INDEX ingest_job_open_document_key")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("ALTER TABLE claim_item DROP COLUMN text_source")
    op.execute("ALTER TABLE private_passage DROP COLUMN text_source, DROP COLUMN quality")
    op.execute(
        "ALTER TABLE document_field DROP COLUMN text_source, DROP COLUMN confidence, "
        "DROP COLUMN bbox"
    )
