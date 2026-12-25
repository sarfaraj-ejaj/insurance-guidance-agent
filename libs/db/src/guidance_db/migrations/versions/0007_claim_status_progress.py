"""claim generation status and progress on claim_case

Revision ID: 0007
Revises: 0006

Claim plans are generated in the background (202 plus polling), so the case row records whether
generation is ``generating``, ``ready`` or ``failed`` and how far it is. Existing rows default to
``ready`` with no progress, so they stay valid.

Grants and row level security are unchanged: ``claim_case`` is still ENABLE + FORCE RLS with the
owner policy, and only ``guidance_app`` has any privilege on it (table-level SELECT, INSERT,
UPDATE, DELETE from 0005, which covers new columns). So the API role creates the case as
``generating`` and the same role, under the same user context, updates status and progress. No
other role (worker, public, auth) can read or write these columns. A stale ``generating`` row is
reported as ``failed`` by the store on read; nothing here needs a background job.
"""

from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE claim_case
            ADD COLUMN status text NOT NULL DEFAULT 'ready'
                CONSTRAINT claim_case_status_check
                CHECK (status IN ('generating', 'ready', 'failed')),
            ADD COLUMN progress_done integer,
            ADD COLUMN progress_total integer,
            ADD CONSTRAINT claim_case_progress_check
                CHECK ((progress_done IS NULL) = (progress_total IS NULL)
                       AND (progress_done IS NULL
                            OR (progress_done >= 0 AND progress_done <= progress_total)))
        """
    )


def downgrade() -> None:
    # Dropping the columns drops their constraints; rows and grants are untouched.
    op.execute(
        "ALTER TABLE claim_case DROP COLUMN status, DROP COLUMN progress_done, "
        "DROP COLUMN progress_total"
    )
