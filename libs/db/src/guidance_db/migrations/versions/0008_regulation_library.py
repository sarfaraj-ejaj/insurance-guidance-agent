"""regulatory library: versions, two-person review, published regulation_passage

Revision ID: 0008
Revises: 0007

Rule of this migration: **no application role can write any library table.** Every change goes
through a ``SECURITY DEFINER`` ``library_*`` function, which checks the acting staff account, the
version state and the two-person rule, and writes the audit row. ``regulation_passage`` is filled
only by ``library_publish``, from reviewed staged passages.

Limit of the guarantee: the functions take ``staff_id`` from the caller. The database proves that
the approver is a different, active approver account that never touched the version; it cannot prove
who is at the keyboard. That is the library app's authentication.

The only direct writes of ``guidance_library`` are login bookkeeping (column grants on
``staff_user``, sessions in ``staff_session``). Staff accounts are created by the owner only.

All new tables use ENABLE + FORCE row level security. Policies for the migration role let the
definer functions work when the owner is not a superuser.

Errors raised by the functions use SQLSTATE ``P9001`` and a fixed code as the whole message; no
message or detail ever contains document text.

Downgrade drops published text and checklist items that cite it, so it is refused while any exist
unless ``GUIDANCE_FORCE_LIBRARY_DOWNGRADE=1``.
"""

import os

from alembic import op
from sqlalchemy import text

revision = "0008"
down_revision = "0007"

_ROLE = "guidance_library"
_ALL_ROLES = (
    "guidance_app",
    "guidance_public",
    "guidance_worker",
    "guidance_auth",
    "guidance_library",
    "PUBLIC",
)
# Referenced tables first: downgrade drops them in reverse.
_STAFF_TABLES = (
    "staff_user",
    "staff_session",
    "library_document",
    "library_version",
    "library_passage",
    "library_editor",
    "library_job",
    "library_audit",
)
_TABLES = (*_STAFF_TABLES, "regulation_passage")
_FORCE_ENV = "GUIDANCE_FORCE_LIBRARY_DOWNGRADE"

_CREATE_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'guidance_library') THEN
        CREATE ROLE guidance_library LOGIN PASSWORD 'guidance_library'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
    END IF;
END
$$
"""

_CONNECT = """
DO $$
BEGIN
    EXECUTE format('{verb} CONNECT ON DATABASE %I {way} guidance_library', current_database());
END
$$
"""

_SCHEMA = [
    """
    CREATE TABLE staff_user (
        id text PRIMARY KEY,
        username text NOT NULL UNIQUE,
        display_name text NOT NULL,
        role text NOT NULL CHECK (role IN ('preparer', 'approver', 'admin')),
        password_hash text NOT NULL,
        totp_secret text NOT NULL,
        totp_last_step bigint,
        failed_attempts integer NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
        locked_until timestamptz,
        disabled_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE staff_session (
        id text PRIMARY KEY,
        staff_id text NOT NULL REFERENCES staff_user (id),
        token_hash text NOT NULL UNIQUE,
        created_at timestamptz NOT NULL DEFAULT now(),
        last_seen_at timestamptz NOT NULL DEFAULT now(),
        idle_expires_at timestamptz NOT NULL,
        absolute_expires_at timestamptz NOT NULL,
        revoked_at timestamptz
    )
    """,
    """
    CREATE TABLE library_document (
        id text PRIMARY KEY,
        title text NOT NULL,
        publisher text NOT NULL,
        kind text NOT NULL
            CHECK (kind IN ('regulations', 'rules', 'master_circular', 'circular')),
        temporal_basis text NOT NULL CHECK (temporal_basis IN ('event_date', 'current')),
        line_of_business text
            CHECK (line_of_business IN ('health', 'motor', 'life', 'general')),
        created_by text NOT NULL REFERENCES staff_user (id),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # effective_to is computed (library_recompute); declared_effective_to is what a person typed.
    """
    CREATE TABLE library_version (
        id text PRIMARY KEY,
        document_id text NOT NULL REFERENCES library_document (id),
        reference_no text,
        issued_on date,
        effective_from date,
        declared_effective_to date,
        effective_to date,
        commencement_quote text,
        commencement_page integer CHECK (commencement_page >= 1),
        language text NOT NULL DEFAULT 'en',
        source_url text,
        licence_basis text,
        file_sha256 text,
        blob_key text,
        state text NOT NULL DEFAULT 'draft' CHECK (state IN (
            'draft', 'processing', 'in_preparation', 'submitted', 'returned', 'approved',
            'superseded', 'withdrawn')),
        revision integer NOT NULL DEFAULT 0,
        content_hash text,
        prepared_by text NOT NULL REFERENCES staff_user (id),
        approved_by text REFERENCES staff_user (id),
        restore_pending boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        submitted_at timestamptz,
        approved_at timestamptz,
        withdrawn_at timestamptz,
        review_due date,
        supersedes_version_id text REFERENCES library_version (id),
        CONSTRAINT library_version_two_person_check CHECK (approved_by <> prepared_by),
        CONSTRAINT library_version_interval_check CHECK (effective_to > effective_from),
        CONSTRAINT library_version_declared_check
            CHECK (declared_effective_to > effective_from),
        CONSTRAINT library_version_quote_check
            CHECK (effective_from IS NULL
                   OR (commencement_quote IS NOT NULL AND commencement_page IS NOT NULL)),
        CONSTRAINT library_version_published_check
            CHECK (state NOT IN ('approved', 'superseded')
                   OR (approved_by IS NOT NULL AND effective_from IS NOT NULL)),
        -- Deferred: publishing closes the previous interval in the same transaction.
        CONSTRAINT library_version_no_overlap EXCLUDE USING gist (
            document_id WITH =, daterange(effective_from, effective_to) WITH &&
        ) WHERE (state IN ('approved', 'superseded')) DEFERRABLE INITIALLY DEFERRED
    )
    """,
    "CREATE INDEX library_version_document_idx ON library_version (document_id)",
    """
    CREATE TABLE library_passage (
        id text PRIMARY KEY,
        version_id text NOT NULL REFERENCES library_version (id),
        position integer NOT NULL,
        clause_ref text,
        page integer CHECK (page >= 1),
        heading text,
        text text NOT NULL,
        reading_text text NOT NULL,
        text_source text NOT NULL CHECK (text_source IN ('text_layer', 'ocr')),
        quality text NOT NULL CHECK (quality IN ('good', 'poor', 'unreadable')),
        included boolean NOT NULL,
        amendment_pending boolean NOT NULL,
        effective_from date,
        embedding vector(1024),
        edited_by text REFERENCES staff_user (id),
        checked_by text REFERENCES staff_user (id)
    )
    """,
    "CREATE INDEX library_passage_version_idx ON library_passage (version_id, position)",
    """
    CREATE TABLE library_editor (
        version_id text NOT NULL REFERENCES library_version (id),
        staff_id text NOT NULL REFERENCES staff_user (id),
        at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (version_id, staff_id)
    )
    """,
    """
    CREATE TABLE library_job (
        id text PRIMARY KEY,
        version_id text NOT NULL REFERENCES library_version (id),
        state text NOT NULL DEFAULT 'queued'
            CHECK (state IN ('queued', 'running', 'done', 'failed')),
        attempts integer NOT NULL DEFAULT 0,
        run_after timestamptz NOT NULL DEFAULT now(),
        error_code text CHECK (error_code ~ '^[a-z0-9_]{1,40}$'),
        locked_by text,
        locked_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE UNIQUE INDEX library_job_open_key ON library_job (version_id) "
    "WHERE state IN ('queued', 'running')",
    # Append-only. reason_code is a short code so no free or document text can land here.
    """
    CREATE TABLE library_audit (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        at timestamptz NOT NULL DEFAULT now(),
        staff_id text,
        action text NOT NULL,
        document_id text,
        version_id text,
        content_hash text,
        reason_code text CHECK (reason_code ~ '^[a-z0-9_]{1,40}$')
    )
    """,
    "CREATE INDEX library_audit_document_idx ON library_audit (document_id, id)",
    # Copies, not references: what was shown stays as it was shown.
    """
    CREATE TABLE regulation_passage (
        row_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        passage_id text NOT NULL,
        document_id text NOT NULL,
        version_id text NOT NULL,
        title text NOT NULL,
        publisher text NOT NULL,
        kind text NOT NULL,
        temporal_basis text NOT NULL CHECK (temporal_basis IN ('event_date', 'current')),
        line_of_business text,
        reference_no text,
        issued_on date,
        effective_from date NOT NULL,
        effective_to date,
        language text NOT NULL,
        source_url text,
        clause_ref text,
        page integer,
        heading text,
        text text NOT NULL,
        text_source text NOT NULL,
        quality text NOT NULL,
        embedding vector(1024),
        tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
        published_at timestamptz NOT NULL DEFAULT now(),
        withdrawn_at timestamptz
    )
    """,
    "CREATE UNIQUE INDEX regulation_passage_live_key ON regulation_passage (passage_id) "
    "WHERE withdrawn_at IS NULL",
    "CREATE INDEX regulation_passage_version_idx ON regulation_passage (version_id)",
    "CREATE INDEX regulation_passage_tsv_idx ON regulation_passage USING gin (tsv)",
    "CREATE INDEX regulation_passage_embedding_idx ON regulation_passage "
    "USING hnsw (embedding vector_cosine_ops)",
]

# ---- functions --------------------------------------------------------------------------------
# name(argument types) -> (roles that may execute it, returns, body)

_AUDIT_UNCHANGEABLE = """
CREATE FUNCTION library_audit_is_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = 'P9001', MESSAGE = 'not_allowed';
END
$$
"""

_FUNCTIONS: list[tuple[str, tuple[str, ...], str, str]] = [
    # ---- internal helpers (no grants: only the definer functions call them) ------------------
    (
        "library_fail(p_code text)",
        (),
        "void",
        "BEGIN RAISE EXCEPTION USING ERRCODE = 'P9001', MESSAGE = p_code; END",
    ),
    (
        "library_require(p_staff text, p_role text)",
        (),
        "void",
        """
        BEGIN
            PERFORM 1 FROM staff_user
             WHERE id = p_staff AND role = p_role AND disabled_at IS NULL FOR SHARE;
            IF NOT FOUND THEN PERFORM library_fail('not_allowed'); END IF;
        END
        """,
    ),
    (
        "library_log(p_staff text, p_action text, p_document text, p_version text, "
        "p_hash text, p_reason text)",
        (),
        "void",
        """
        BEGIN
            INSERT INTO library_audit
                (staff_id, action, document_id, version_id, content_hash, reason_code)
            VALUES (p_staff, p_action, p_document, p_version, p_hash, p_reason);
        END
        """,
    ),
    (
        "library_lock_version(p_version text)",
        (),
        "library_version",
        """
        DECLARE v library_version;
        BEGIN
            SELECT * INTO v FROM library_version WHERE id = p_version FOR UPDATE;
            IF NOT FOUND THEN PERFORM library_fail('not_found'); END IF;
            RETURN v;
        END
        """,
    ),
    # A person changes content: refuse if it was ever published, void any submission, remember who.
    (
        "library_touch(p_staff text, p_version text)",
        (),
        "library_version",
        """
        DECLARE v library_version;
        BEGIN
            PERFORM library_require(p_staff, 'preparer');
            v := library_lock_version(p_version);
            IF v.approved_at IS NOT NULL THEN PERFORM library_fail('wrong_state'); END IF;
            UPDATE library_version
               SET state = CASE WHEN state IN ('submitted', 'returned')
                                THEN 'in_preparation' ELSE state END,
                   revision = revision + 1, content_hash = NULL, submitted_at = NULL
             WHERE id = p_version RETURNING * INTO v;
            UPDATE library_passage SET checked_by = NULL WHERE version_id = p_version;
            INSERT INTO library_editor (version_id, staff_id) VALUES (p_version, p_staff)
                ON CONFLICT DO NOTHING;
            RETURN v;
        END
        """,
    ),
    (
        "library_is_author(p_staff text, p_version text)",
        (),
        "boolean",
        """
        BEGIN
            RETURN EXISTS (
                SELECT 1 FROM library_version v JOIN library_document d ON d.id = v.document_id
                 WHERE v.id = p_version AND p_staff IN (v.prepared_by, d.created_by))
                OR EXISTS (SELECT 1 FROM library_editor
                            WHERE version_id = p_version AND staff_id = p_staff);
        END
        """,
    ),
    (
        "library_insert_passages(p_version text, p_rows jsonb)",
        (),
        "void",
        """
        BEGIN
            INSERT INTO library_passage (
                id, version_id, position, clause_ref, page, heading, text, reading_text,
                text_source, quality, included, amendment_pending, effective_from, embedding)
            SELECT r.value->>'id', p_version,
                   (SELECT COALESCE(max(position), 0) FROM library_passage
                     WHERE version_id = p_version) + r.n,
                   r.value->>'clause_ref', (r.value->>'page')::integer, r.value->>'heading',
                   r.value->>'text', r.value->>'text',
                   COALESCE(r.value->>'text_source', 'text_layer'),
                   COALESCE(r.value->>'quality', 'good'),
                   COALESCE((r.value->>'included')::boolean, true),
                   COALESCE((r.value->>'amendment_pending')::boolean, false),
                   (r.value->>'effective_from')::date,
                   (r.value->>'embedding')::vector
              FROM jsonb_array_elements(p_rows) WITH ORDINALITY AS r(value, n);
        END
        """,
    ),
    # The one place that sets published intervals: each ends at the earliest of its declared end,
    # the next version of the same document, and a published version that supersedes it.
    (
        "library_recompute(p_document text)",
        (),
        "void",
        """
        DECLARE v record; v_next date; v_replaced date; v_to date;
        BEGIN
            FOR v IN SELECT id, effective_from, declared_effective_to FROM library_version
                      WHERE document_id = p_document AND state IN ('approved', 'superseded')
            LOOP
                SELECT min(effective_from) INTO v_next FROM library_version
                 WHERE document_id = p_document AND state IN ('approved', 'superseded')
                   AND effective_from > v.effective_from;
                SELECT min(effective_from) INTO v_replaced FROM library_version
                 WHERE supersedes_version_id = v.id AND state IN ('approved', 'superseded');
                v_to := LEAST(v.declared_effective_to, v_next, v_replaced);
                IF v_to <= v.effective_from THEN PERFORM library_fail('overlap'); END IF;
                UPDATE library_version
                   SET effective_to = v_to,
                       state = CASE WHEN v_next IS NULL AND v_replaced IS NULL
                                    THEN 'approved' ELSE 'superseded' END
                 WHERE id = v.id;
                UPDATE regulation_passage SET effective_to = v_to
                 WHERE version_id = v.id AND withdrawn_at IS NULL;
            END LOOP;
        END
        """,
    ),
    (
        "library_recompute_around(p_version text)",
        (),
        "void",
        """
        DECLARE d text;
        BEGIN
            FOR d IN
                SELECT document_id FROM library_version WHERE id = p_version
                UNION
                SELECT t.document_id FROM library_version v
                  JOIN library_version t ON t.id = v.supersedes_version_id
                 WHERE v.id = p_version
            LOOP
                PERFORM library_recompute(d);
            END LOOP;
        END
        """,
    ),
    # ---- preparer ----------------------------------------------------------------------------
    (
        "library_create_document(p_staff text, p_id text, p jsonb)",
        (_ROLE,),
        "void",
        """
        BEGIN
            PERFORM library_require(p_staff, 'preparer');
            INSERT INTO library_document (
                id, title, publisher, kind, temporal_basis, line_of_business, created_by)
            VALUES (p_id, p->>'title', p->>'publisher', p->>'kind', p->>'temporal_basis',
                    p->>'line_of_business', p_staff);
            PERFORM library_log(p_staff, 'document_created', p_id, NULL, NULL, NULL);
        END
        """,
    ),
    (
        "library_create_version(p_staff text, p_document text, p_id text, p jsonb)",
        (_ROLE,),
        "void",
        """
        BEGIN
            PERFORM library_require(p_staff, 'preparer');
            PERFORM 1 FROM library_document WHERE id = p_document;
            IF NOT FOUND THEN PERFORM library_fail('not_found'); END IF;
            INSERT INTO library_version (
                id, document_id, reference_no, issued_on, language, source_url, licence_basis,
                supersedes_version_id, prepared_by)
            VALUES (p_id, p_document, p->>'reference_no', (p->>'issued_on')::date,
                    COALESCE(p->>'language', 'en'), p->>'source_url', p->>'licence_basis',
                    p->>'supersedes_version_id', p_staff);
            IF EXISTS (SELECT 1 FROM library_version
                        WHERE id = p->>'supersedes_version_id' AND document_id = p_document) THEN
                PERFORM library_fail('invalid');
            END IF;
            INSERT INTO library_editor (version_id, staff_id) VALUES (p_id, p_staff);
            PERFORM library_log(p_staff, 'version_created', p_document, p_id, NULL, NULL);
        END
        """,
    ),
    (
        "library_update_version(p_staff text, p_version text, p jsonb)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_touch(p_staff, p_version);
            UPDATE library_version SET
                reference_no = CASE WHEN p ? 'reference_no'
                                    THEN p->>'reference_no' ELSE reference_no END,
                issued_on = CASE WHEN p ? 'issued_on'
                                 THEN (p->>'issued_on')::date ELSE issued_on END,
                language = CASE WHEN p ? 'language' THEN p->>'language' ELSE language END,
                source_url = CASE WHEN p ? 'source_url'
                                  THEN p->>'source_url' ELSE source_url END,
                licence_basis = CASE WHEN p ? 'licence_basis'
                                     THEN p->>'licence_basis' ELSE licence_basis END,
                supersedes_version_id = CASE WHEN p ? 'supersedes_version_id'
                    THEN p->>'supersedes_version_id' ELSE supersedes_version_id END
             WHERE id = p_version;
            IF EXISTS (SELECT 1 FROM library_version
                        WHERE id = p->>'supersedes_version_id'
                          AND document_id = v.document_id) THEN
                PERFORM library_fail('invalid');
            END IF;
            PERFORM library_log(
                p_staff, 'version_updated', v.document_id, p_version, NULL, NULL);
        END
        """,
    ),
    (
        "library_set_dates(p_staff text, p_version text, p_from date, p_to date, p_quote text, "
        "p_page integer)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_touch(p_staff, p_version);
            UPDATE library_version
               SET effective_from = p_from, declared_effective_to = p_to, effective_to = p_to,
                   commencement_quote = p_quote, commencement_page = p_page
             WHERE id = p_version;
            PERFORM library_log(p_staff, 'dates_set', v.document_id, p_version, NULL, NULL);
        END
        """,
    ),
    # A new file replaces the staged passages and queues a job.
    (
        "library_set_file(p_staff text, p_version text, p_sha256 text, p_blob_key text, "
        "p_job text)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_touch(p_staff, p_version);
            IF v.state NOT IN ('draft', 'in_preparation')
               OR p_sha256 IS NULL OR p_blob_key IS NULL THEN
                PERFORM library_fail('wrong_state');
            END IF;
            DELETE FROM library_passage WHERE version_id = p_version;
            UPDATE library_version
               SET file_sha256 = p_sha256, blob_key = p_blob_key, state = 'processing'
             WHERE id = p_version;
            INSERT INTO library_job (id, version_id) VALUES (p_job, p_version);
            PERFORM library_log(p_staff, 'file_set', v.document_id, p_version, NULL, NULL);
        END
        """,
    ),
    (
        "library_add_passages(p_staff text, p_version text, p_rows jsonb)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_touch(p_staff, p_version);
            IF v.state <> 'in_preparation' THEN PERFORM library_fail('wrong_state'); END IF;
            PERFORM library_insert_passages(p_version, p_rows);
            PERFORM library_log(
                p_staff, 'passages_added', v.document_id, p_version, NULL, NULL);
        END
        """,
    ),
    (
        "library_edit_passage(p_staff text, p_version text, p_passage text, p jsonb)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_touch(p_staff, p_version);
            IF v.state <> 'in_preparation' THEN PERFORM library_fail('wrong_state'); END IF;
            -- reading_text is never written again: it stays the original reading.
            UPDATE library_passage SET
                clause_ref = CASE WHEN p ? 'clause_ref'
                                  THEN p->>'clause_ref' ELSE clause_ref END,
                page = CASE WHEN p ? 'page' THEN (p->>'page')::integer ELSE page END,
                heading = CASE WHEN p ? 'heading' THEN p->>'heading' ELSE heading END,
                text = CASE WHEN p ? 'text' THEN p->>'text' ELSE text END,
                included = CASE WHEN p ? 'included'
                                THEN (p->>'included')::boolean ELSE included END,
                amendment_pending = CASE WHEN p ? 'amendment_pending'
                    THEN (p->>'amendment_pending')::boolean ELSE amendment_pending END,
                effective_from = CASE WHEN p ? 'effective_from'
                    THEN (p->>'effective_from')::date ELSE effective_from END,
                -- changed text without a new embedding must not keep the old vector
                embedding = CASE WHEN p ? 'embedding' THEN (p->>'embedding')::vector
                                 WHEN p ? 'text' THEN NULL ELSE embedding END,
                edited_by = p_staff
             WHERE id = p_passage AND version_id = p_version;
            IF NOT FOUND THEN PERFORM library_fail('not_found'); END IF;
            PERFORM library_log(
                p_staff, 'passage_edited', v.document_id, p_version, NULL, NULL);
        END
        """,
    ),
    (
        "library_submit(p_staff text, p_version text, p_hash text, p_revision integer)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            PERFORM library_require(p_staff, 'preparer');
            v := library_lock_version(p_version);
            IF v.approved_at IS NOT NULL OR v.state NOT IN ('in_preparation', 'returned') THEN
                PERFORM library_fail('wrong_state');
            END IF;
            IF v.revision <> p_revision OR COALESCE(p_hash, '') = '' THEN
                PERFORM library_fail('stale_content');
            END IF;
            PERFORM 1 FROM library_passage WHERE version_id = p_version;
            IF NOT FOUND THEN PERFORM library_fail('no_passages'); END IF;
            UPDATE library_version
               SET state = 'submitted', content_hash = p_hash, submitted_at = now()
             WHERE id = p_version;
            UPDATE library_passage SET checked_by = NULL WHERE version_id = p_version;
            INSERT INTO library_editor (version_id, staff_id) VALUES (p_version, p_staff)
                ON CONFLICT DO NOTHING;
            PERFORM library_log(p_staff, 'submitted', v.document_id, p_version, p_hash, NULL);
        END
        """,
    ),
    # Restoring is a request by a preparer for the unchanged content; an approver must tick every
    # passage again and publish it.
    (
        "library_restore(p_staff text, p_version text)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            PERFORM library_require(p_staff, 'preparer');
            v := library_lock_version(p_version);
            IF v.state <> 'withdrawn' THEN PERFORM library_fail('wrong_state'); END IF;
            UPDATE library_version
               SET state = 'submitted', restore_pending = true, submitted_at = now()
             WHERE id = p_version;
            UPDATE library_passage SET checked_by = NULL WHERE version_id = p_version;
            INSERT INTO library_editor (version_id, staff_id) VALUES (p_version, p_staff)
                ON CONFLICT DO NOTHING;
            PERFORM library_log(
                p_staff, 'restore_requested', v.document_id, p_version, v.content_hash, NULL);
        END
        """,
    ),
    # ---- approver ----------------------------------------------------------------------------
    (
        "library_mark_checked(p_staff text, p_version text, p_passages text[], p_checked boolean)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version; n integer;
        BEGIN
            PERFORM library_require(p_staff, 'approver');
            v := library_lock_version(p_version);
            IF v.state <> 'submitted' THEN PERFORM library_fail('wrong_state'); END IF;
            IF library_is_author(p_staff, p_version) THEN
                PERFORM library_fail('same_person');
            END IF;
            UPDATE library_passage SET checked_by = CASE WHEN p_checked THEN p_staff END
             WHERE version_id = p_version AND id = ANY(p_passages);
            GET DIAGNOSTICS n = ROW_COUNT;
            IF n <> (SELECT count(DISTINCT x) FROM unnest(p_passages) x) THEN
                PERFORM library_fail('not_found');
            END IF;
            PERFORM library_log(
                p_staff, 'checked', v.document_id, p_version, v.content_hash, NULL);
        END
        """,
    ),
    (
        "library_return_version(p_staff text, p_version text, p_reason text)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            PERFORM library_require(p_staff, 'approver');
            v := library_lock_version(p_version);
            IF v.state <> 'submitted' THEN PERFORM library_fail('wrong_state'); END IF;
            IF p_reason IS NULL THEN PERFORM library_fail('invalid'); END IF;
            UPDATE library_version
               SET state = CASE WHEN restore_pending THEN 'withdrawn' ELSE 'returned' END,
                   restore_pending = false
             WHERE id = p_version;
            UPDATE library_passage SET checked_by = NULL WHERE version_id = p_version;
            PERFORM library_log(
                p_staff, 'returned', v.document_id, p_version, v.content_hash, p_reason);
        END
        """,
    ),
    (
        "library_publish(p_staff text, p_version text, p_hash text)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version; d library_document;
        BEGIN
            -- One publish/withdraw at a time: intervals are computed from committed versions.
            PERFORM pg_advisory_xact_lock(hashtext('library_publish'));
            PERFORM library_require(p_staff, 'approver');
            v := library_lock_version(p_version);
            IF v.state <> 'submitted' THEN PERFORM library_fail('wrong_state'); END IF;
            IF library_is_author(p_staff, p_version) THEN
                PERFORM library_fail('same_person');
            END IF;
            IF v.content_hash IS DISTINCT FROM p_hash THEN
                PERFORM library_fail('stale_content');
            END IF;
            IF EXISTS (SELECT 1 FROM library_passage
                        WHERE version_id = p_version AND (included OR amendment_pending)
                          AND checked_by IS DISTINCT FROM p_staff) THEN
                PERFORM library_fail('unchecked_pages');
            END IF;
            IF v.effective_from IS NULL THEN
                PERFORM library_fail('missing_effective_date');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM library_passage
                            WHERE version_id = p_version AND included
                              AND NOT amendment_pending) THEN
                PERFORM library_fail('no_passages');
            END IF;
            IF EXISTS (SELECT 1 FROM library_version
                        WHERE document_id = v.document_id AND id <> p_version
                          AND state IN ('approved', 'superseded')
                          AND (effective_from = v.effective_from
                               OR (effective_from > v.effective_from
                                   AND v.declared_effective_to > effective_from)))
               OR EXISTS (SELECT 1 FROM library_passage
                           WHERE version_id = p_version AND effective_from < v.effective_from) THEN
                PERFORM library_fail('overlap');
            END IF;

            UPDATE library_version
               SET state = 'approved', approved_by = p_staff, approved_at = now(),
                   withdrawn_at = NULL, restore_pending = false,
                   review_due = (now() AT TIME ZONE 'Asia/Kolkata')::date + 180
             WHERE id = p_version;
            SELECT * INTO d FROM library_document WHERE id = v.document_id;
            INSERT INTO regulation_passage (
                passage_id, document_id, version_id, title, publisher, kind, temporal_basis,
                line_of_business, reference_no, issued_on, effective_from, language, source_url,
                clause_ref, page, heading, text, text_source, quality, embedding)
            SELECT p.id, d.id, v.id, d.title, d.publisher, d.kind, d.temporal_basis,
                   d.line_of_business, v.reference_no, v.issued_on,
                   COALESCE(p.effective_from, v.effective_from), v.language, v.source_url,
                   p.clause_ref, p.page, p.heading, p.text, p.text_source, p.quality, p.embedding
              FROM library_passage p
             WHERE p.version_id = p_version AND p.included AND NOT p.amendment_pending
             ORDER BY p.position;
            PERFORM library_recompute_around(p_version);
            PERFORM library_log(
                p_staff, 'published', v.document_id, p_version, v.content_hash, NULL);
        END
        """,
    ),
    # One approver is enough: removing text is the safe direction.
    (
        "library_withdraw(p_staff text, p_version text, p_reason text)",
        (_ROLE,),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtext('library_publish'));
            PERFORM library_require(p_staff, 'approver');
            v := library_lock_version(p_version);
            IF v.state NOT IN ('approved', 'superseded') THEN
                PERFORM library_fail('wrong_state');
            END IF;
            IF p_reason IS NULL THEN PERFORM library_fail('invalid'); END IF;
            UPDATE library_version SET state = 'withdrawn', withdrawn_at = now()
             WHERE id = p_version;
            UPDATE regulation_passage SET withdrawn_at = now()
             WHERE version_id = p_version AND withdrawn_at IS NULL;
            PERFORM library_recompute_around(p_version);
            PERFORM library_log(
                p_staff, 'withdrawn', v.document_id, p_version, v.content_hash, p_reason);
        END
        """,
    ),
    # ---- worker ------------------------------------------------------------------------------
    (
        "library_claim_job(p_worker text)",
        ("guidance_worker",),
        "TABLE (id text, version_id text, attempts integer, blob_key text, file_sha256 text)",
        """
        #variable_conflict use_column
        BEGIN
            -- 90 minutes: above the 60 minute limit of one library job.
            RETURN QUERY
            WITH picked AS (
                SELECT j.id FROM library_job j
                 WHERE (j.state = 'queued' AND j.run_after <= now())
                    OR (j.state = 'running' AND j.locked_at < now() - interval '90 minutes')
                 ORDER BY j.run_after, j.created_at, j.id LIMIT 1 FOR UPDATE SKIP LOCKED
            ), claimed AS (
                UPDATE library_job j
                   SET state = 'running', attempts = j.attempts + 1, locked_by = p_worker,
                       locked_at = now()
                  FROM picked WHERE j.id = picked.id
                RETURNING j.id, j.version_id, j.attempts
            )
            SELECT c.id, c.version_id, c.attempts, v.blob_key, v.file_sha256
              FROM claimed c JOIN library_version v ON v.id = c.version_id;
        END
        """,
    ),
    (
        "library_held_job(p_job text, p_worker text)",
        (),
        "library_version",
        """
        DECLARE v library_version; vid text;
        BEGIN
            SELECT version_id INTO vid FROM library_job
             WHERE id = p_job AND state = 'running' AND locked_by = p_worker FOR UPDATE;
            IF NOT FOUND THEN PERFORM library_fail('wrong_state'); END IF;
            v := library_lock_version(vid);
            IF v.state <> 'processing' THEN PERFORM library_fail('wrong_state'); END IF;
            RETURN v;
        END
        """,
    ),
    (
        "library_job_add_passages(p_job text, p_worker text, p_rows jsonb)",
        ("guidance_worker",),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_held_job(p_job, p_worker);
            DELETE FROM library_passage WHERE version_id = v.id;
            PERFORM library_insert_passages(v.id, p_rows);
            UPDATE library_version SET revision = revision + 1 WHERE id = v.id;
        END
        """,
    ),
    (
        "library_job_complete(p_job text, p_worker text)",
        ("guidance_worker",),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_held_job(p_job, p_worker);
            UPDATE library_job SET state = 'done', error_code = NULL, locked_by = NULL,
                   locked_at = NULL WHERE id = p_job;
            UPDATE library_version SET state = 'in_preparation' WHERE id = v.id;
            PERFORM library_log(NULL, 'job_done', v.document_id, v.id, NULL, NULL);
        END
        """,
    ),
    (
        "library_job_fail(p_job text, p_worker text, p_error text, p_retry_at timestamptz)",
        ("guidance_worker",),
        "void",
        """
        DECLARE v library_version;
        BEGIN
            v := library_held_job(p_job, p_worker);
            UPDATE library_job
               SET state = CASE WHEN p_retry_at IS NULL THEN 'failed' ELSE 'queued' END,
                   error_code = p_error, run_after = COALESCE(p_retry_at, run_after),
                   locked_by = NULL, locked_at = NULL
             WHERE id = p_job;
            IF p_retry_at IS NULL THEN
                UPDATE library_version SET state = 'draft' WHERE id = v.id;
            END IF;
            PERFORM library_log(NULL, 'job_failed', v.document_id, v.id, NULL, p_error);
        END
        """,
    ),
    # ---- login audit and end-user read -------------------------------------------------------
    (
        "library_record_login(p_staff text, p_outcome text)",
        (_ROLE,),
        "void",
        """
        BEGIN
            IF p_outcome IS NULL
               OR p_outcome NOT IN ('login_ok', 'login_failed', 'login_locked', 'logout') THEN
                PERFORM library_fail('invalid');
            END IF;
            PERFORM library_log(p_staff, p_outcome, NULL, NULL, NULL, NULL);
        END
        """,
    ),
    # Ids only, so end-user roles can say "withdrawn" without being able to read the text.
    (
        "library_withdrawn_versions(p_versions text[])",
        ("guidance_app", "guidance_public", _ROLE),
        "SETOF text",
        """
        BEGIN
            RETURN QUERY
            SELECT DISTINCT r.version_id FROM regulation_passage r
             WHERE r.version_id = ANY(p_versions)
               AND NOT EXISTS (SELECT 1 FROM regulation_passage l
                                WHERE l.version_id = r.version_id AND l.withdrawn_at IS NULL);
        END
        """,
    ),
]

_CLAIM_BASIS_NEW = "('policy_says', 'general_information', 'regulation_says')"
_CLAIM_BASIS_OLD = "('policy_says', 'general_information')"
_NOT_FOUND = (
    "found OR (quote IS NULL AND document_id IS NULL AND page IS NULL "
    "AND document_sha256 IS NULL AND knowledge_passage_id IS NULL "
    "AND knowledge_version IS NULL AND rule IS NULL AND due_date IS NULL AND NOT conflict{extra})"
)


def _claim_constraints(basis: str, not_found_extra: str) -> None:
    op.execute(
        "ALTER TABLE claim_item DROP CONSTRAINT claim_item_basis_check, "
        "DROP CONSTRAINT claim_item_not_found_has_no_evidence, "
        f"ADD CONSTRAINT claim_item_basis_check CHECK (basis IN {basis}), "
        "ADD CONSTRAINT claim_item_not_found_has_no_evidence "
        f"CHECK ({_NOT_FOUND.format(extra=not_found_extra)})"
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")  # text equality in the exclusion
    op.execute(_CREATE_ROLE)
    op.execute(_CONNECT.format(verb="GRANT", way="TO"))
    op.execute(f"GRANT USAGE ON SCHEMA public TO {_ROLE}")

    for statement in _SCHEMA:
        op.execute(statement)

    # 0001 default privileges just gave guidance_app everything: start from nothing.
    for role in _ALL_ROLES:
        op.execute(f"REVOKE ALL ON {', '.join(_TABLES)} FROM {role}")
        op.execute(
            "REVOKE ALL ON SEQUENCE library_audit_id_seq, regulation_passage_row_id_seq "
            f"FROM {role}"
        )
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_owner ON {table} FOR ALL TO CURRENT_USER "
            "USING (true) WITH CHECK (true)"
        )
    for table in _STAFF_TABLES:
        op.execute(f"CREATE POLICY {table}_library ON {table} FOR SELECT TO {_ROLE} USING (true)")
        op.execute(f"GRANT SELECT ON {table} TO {_ROLE}")

    # Login bookkeeping: the only direct writes of any application role.
    op.execute(
        f"CREATE POLICY staff_user_login ON staff_user FOR UPDATE TO {_ROLE} "
        "USING (true) WITH CHECK (true)"
    )
    op.execute(
        f"GRANT UPDATE (failed_attempts, locked_until, totp_last_step) ON staff_user TO {_ROLE}"
    )
    op.execute(
        f"CREATE POLICY staff_session_insert ON staff_session FOR INSERT TO {_ROLE} "
        "WITH CHECK (true)"
    )
    op.execute(
        f"CREATE POLICY staff_session_update ON staff_session FOR UPDATE TO {_ROLE} "
        "USING (true) WITH CHECK (true)"
    )
    op.execute(f"GRANT INSERT ON staff_session TO {_ROLE}")
    op.execute(
        f"GRANT UPDATE (last_seen_at, idle_expires_at, revoked_at) ON staff_session TO {_ROLE}"
    )

    # End users: live (not withdrawn) published text only, enforced by the database.
    op.execute(
        "CREATE POLICY regulation_passage_live ON regulation_passage FOR SELECT "
        "TO guidance_app, guidance_public USING (withdrawn_at IS NULL)"
    )
    op.execute(
        f"CREATE POLICY regulation_passage_library ON regulation_passage FOR SELECT TO {_ROLE} "
        "USING (true)"
    )
    op.execute(f"GRANT SELECT ON regulation_passage TO guidance_app, guidance_public, {_ROLE}")

    op.execute(_AUDIT_UNCHANGEABLE)
    op.execute("REVOKE ALL ON FUNCTION library_audit_is_append_only() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER library_audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE "
        "ON library_audit FOR EACH STATEMENT EXECUTE FUNCTION library_audit_is_append_only()"
    )

    for signature, roles, returns, body in _FUNCTIONS:
        # exec_driver_sql: bodies contain ':=' and '%', which text() would treat as parameters.
        op.get_bind().exec_driver_sql(
            f"CREATE FUNCTION {signature} RETURNS {returns} LANGUAGE plpgsql SECURITY DEFINER "
            f"SET search_path = pg_catalog, public, pg_temp AS $fn${body}$fn$"
        )
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        if roles:
            op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {', '.join(roles)}")

    op.execute("ALTER TABLE claim_item ADD COLUMN regulation_version_id text")
    _claim_constraints(_CLAIM_BASIS_NEW, " AND regulation_version_id IS NULL")
    op.execute(
        "ALTER TABLE claim_item ADD CONSTRAINT claim_item_regulation_evidence CHECK ("
        "CASE WHEN basis = 'regulation_says' THEN quote IS NOT NULL "
        "AND knowledge_passage_id IS NOT NULL AND regulation_version_id IS NOT NULL "
        "AND document_id IS NULL ELSE regulation_version_id IS NULL END)"
    )


def downgrade() -> None:
    bind = op.get_bind()
    published = bind.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM regulation_passage) "
            "OR EXISTS (SELECT 1 FROM claim_item WHERE basis = 'regulation_says')"
        )
    ).scalar_one()
    if published and os.environ.get(_FORCE_ENV) != "1":
        raise RuntimeError(
            f"refusing to drop published library text; set {_FORCE_ENV}=1 to force it"
        )
    op.execute("DELETE FROM claim_item WHERE basis = 'regulation_says'")
    op.execute("ALTER TABLE claim_item DROP CONSTRAINT claim_item_regulation_evidence")
    _claim_constraints(_CLAIM_BASIS_OLD, "")
    op.execute("ALTER TABLE claim_item DROP COLUMN regulation_version_id")

    # Functions first: some return the library_version row type.
    for signature, _, _, _ in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {signature}")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION library_audit_is_append_only()")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {_ROLE}")
    op.execute(_CONNECT.format(verb="REVOKE", way="FROM"))
    # The role and btree_gist may serve other databases; they are not dropped.
