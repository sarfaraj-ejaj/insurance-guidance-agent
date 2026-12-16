"""claim guidance: claim_case and claim_item (private tables)

Revision ID: 0005
Revises: 0004

Both tables carry ``owner_user_id`` and use ENABLE + FORCE row level security with the same
fail-closed owner policy as 0003. Foreign keys are composite ``(id, owner_user_id)`` so a row can
never point at a document or case of another owner (foreign key checks bypass RLS).

Migration 0001 default privileges already hand ``guidance_app`` SELECT/INSERT/UPDATE/DELETE on
every new table. That happens to be the intended grant, but this migration still REVOKEs ALL from
every other role (``guidance_public``, ``guidance_worker``, ``guidance_auth``, PUBLIC) and GRANTs
to ``guidance_app`` explicitly, so the intent is written down and a later change to default
privileges cannot silently widen or remove it. There is no worker exception for claims.

Every CHECK is named so tests can prove each one fires. Whether a quote is verbatim cannot be a
constraint; that stays in code and in the eval.
"""

from alembic import op

revision = "0005"
down_revision = "0004"

_OWNER_EXPR = "owner_user_id = nullif(current_setting('app.current_user_id', true), '')"
_TABLES = ("claim_case", "claim_item")
_OTHERS = ("guidance_public", "guidance_worker", "guidance_auth", "PUBLIC")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE claim_case (
            id text PRIMARY KEY,
            owner_user_id text NOT NULL,
            claim_type text NOT NULL
                CONSTRAINT claim_case_claim_type_check
                CHECK (claim_type IN ('cashless', 'reimbursement', 'pre_authorisation')),
            policy_document_id text NOT NULL,
            admission_date date,
            discharge_date date,
            event_date date,
            generator_version text NOT NULL,
            catalogue_version text NOT NULL,
            generated_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (id, owner_user_id),
            FOREIGN KEY (policy_document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX claim_case_owner_idx ON claim_case (owner_user_id, created_at)")
    op.execute("CREATE INDEX claim_case_document_idx ON claim_case (policy_document_id)")

    op.execute(
        """
        CREATE TABLE claim_item (
            id text PRIMARY KEY,
            case_id text NOT NULL,
            owner_user_id text NOT NULL,
            position integer NOT NULL
                CONSTRAINT claim_item_position_check CHECK (position >= 0),
            item_code text NOT NULL,
            category text NOT NULL
                CONSTRAINT claim_item_category_check
                CHECK (category IN ('deadline', 'document', 'step', 'escalation', 'general')),
            found boolean NOT NULL,
            label_code text NOT NULL,
            basis text
                CONSTRAINT claim_item_basis_check
                CHECK (basis IN ('policy_says', 'general_information')),
            document_id text,
            page integer,
            quote text,
            document_sha256 text,
            knowledge_passage_id text,
            knowledge_version text,
            rule jsonb,
            due_date date,
            conflict boolean NOT NULL DEFAULT false,
            state text NOT NULL DEFAULT 'todo'
                CONSTRAINT claim_item_state_check
                CHECK (state IN ('todo', 'done', 'not_applicable')),
            done_at timestamptz,
            CONSTRAINT claim_item_case_code_key UNIQUE (case_id, item_code),
            FOREIGN KEY (case_id, owner_user_id)
                REFERENCES claim_case (id, owner_user_id) ON DELETE CASCADE,
            FOREIGN KEY (document_id, owner_user_id)
                REFERENCES document (id, owner_user_id) ON DELETE CASCADE,
            CONSTRAINT claim_item_basis_needs_found
                CHECK (basis IS NULL OR found),
            CONSTRAINT claim_item_found_iff_basis
                CHECK (found = (basis IS NOT NULL)),
            CONSTRAINT claim_item_policy_needs_quote
                CHECK (basis <> 'policy_says' OR (quote IS NOT NULL AND document_id IS NOT NULL)),
            CONSTRAINT claim_item_general_needs_knowledge
                CHECK (basis <> 'general_information'
                       OR (knowledge_passage_id IS NOT NULL AND knowledge_version IS NOT NULL)),
            CONSTRAINT claim_item_due_date_needs_policy
                CHECK (due_date IS NULL OR basis = 'policy_says'),
            CONSTRAINT claim_item_general_category_basis
                CHECK (category <> 'general' OR basis = 'general_information'),
            CONSTRAINT claim_item_not_found_has_no_evidence
                CHECK (found OR (quote IS NULL AND document_id IS NULL AND page IS NULL
                                 AND document_sha256 IS NULL AND knowledge_passage_id IS NULL
                                 AND knowledge_version IS NULL AND rule IS NULL
                                 AND due_date IS NULL AND NOT conflict))
        )
        """
    )
    op.execute("CREATE INDEX claim_item_case_idx ON claim_item (case_id, position)")
    op.execute("CREATE INDEX claim_item_owner_idx ON claim_item (owner_user_id)")
    op.execute("CREATE INDEX claim_item_document_idx ON claim_item (document_id)")

    # Default privileges (0001) just handed guidance_app everything; take it from the others.
    for role in _OTHERS:
        op.execute(f"REVOKE ALL ON {', '.join(_TABLES)} FROM {role}")

    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_owner ON {table} FOR ALL TO PUBLIC "
            f"USING ({_OWNER_EXPR}) WITH CHECK ({_OWNER_EXPR})"
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO guidance_app")


def downgrade() -> None:
    # Dropping the tables drops their policies, grants and indexes.
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
