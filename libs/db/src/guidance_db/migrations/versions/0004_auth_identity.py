"""identity layer: app_user, otp_challenge, auth_session, auth_audit_event, guidance_auth role

Revision ID: 0004
Revises: 0003

These tables are read BEFORE any user is known, so the per-user owner policy of the private
tables cannot apply. Instead they are reachable only by the dedicated ``guidance_auth`` role:

* Migration 0001 set default privileges that grant ``guidance_app`` SELECT/INSERT/UPDATE/DELETE
  on every future table. This migration therefore REVOKEs ALL on the four tables from
  ``guidance_app``, ``guidance_public``, ``guidance_worker`` and PUBLIC, AFTER creating them.
* ENABLE + FORCE row level security, with one permissive policy for ``guidance_auth`` only. The
  policy does not look at ``app.current_user_id``, so that setting cannot widen or narrow access.
* ``guidance_auth`` has no privilege on any other table.
"""

from alembic import op

revision = "0004"
down_revision = "0003"

_ROLE = "guidance_auth"
_TABLES = ("app_user", "otp_challenge", "auth_session", "auth_audit_event")
_OTHERS = ("guidance_app", "guidance_public", "guidance_worker", "PUBLIC")

_CREATE_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'guidance_auth') THEN
        CREATE ROLE guidance_auth LOGIN PASSWORD 'guidance_auth'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
    END IF;
END
$$
"""

_GRANT_CONNECT = """
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO guidance_auth', current_database());
END
$$
"""

_REVOKE_CONNECT = """
DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM guidance_auth', current_database());
END
$$
"""


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE app_user (
            id text PRIMARY KEY,
            phone_hash text NOT NULL UNIQUE,
            key_id text NOT NULL DEFAULT 'k1',
            consent_version text,
            consent_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz
        )
        """
    )
    op.execute(
        """
        CREATE TABLE otp_challenge (
            id text PRIMARY KEY,
            phone_hash text NOT NULL,
            salt bytea NOT NULL,
            code_hash text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
            consumed_at timestamptz,
            locked_at timestamptz,
            last_attempt_at timestamptz,
            request_ip_hash text
        )
        """
    )
    op.execute("CREATE INDEX otp_challenge_phone_idx ON otp_challenge (phone_hash, created_at)")
    op.execute("CREATE INDEX otp_challenge_ip_idx ON otp_challenge (request_ip_hash, created_at)")
    op.execute("CREATE INDEX otp_challenge_created_idx ON otp_challenge (created_at)")
    op.execute(
        """
        CREATE TABLE auth_session (
            id text PRIMARY KEY,
            user_id text NOT NULL REFERENCES app_user (id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE,
            created_at timestamptz NOT NULL DEFAULT now(),
            verified_at timestamptz,
            last_seen_at timestamptz NOT NULL DEFAULT now(),
            idle_expires_at timestamptz NOT NULL,
            absolute_expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            ip_hash text,
            user_agent_hash text
        )
        """
    )
    op.execute("CREATE INDEX auth_session_user_idx ON auth_session (user_id)")
    # No foreign key on user_id: the audit row must outlive the erased user.
    op.execute(
        """
        CREATE TABLE auth_audit_event (
            id text PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT now(),
            event text NOT NULL CHECK (event IN (
                'otp_requested', 'otp_verified', 'otp_failed', 'otp_locked',
                'session_revoked', 'account_deleted', 'rate_limited')),
            user_id text,
            ip_hash text,
            outcome text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX auth_audit_ip_idx ON auth_audit_event (ip_hash, at)")

    op.execute(_CREATE_ROLE)
    op.execute(_GRANT_CONNECT)
    op.execute("GRANT USAGE ON SCHEMA public TO guidance_auth")

    # Default privileges (0001) just handed guidance_app everything: take it all back.
    for role in _OTHERS:
        op.execute(f"REVOKE ALL ON {', '.join(_TABLES)} FROM {role}")

    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_auth ON {table} FOR ALL TO {_ROLE} "
            "USING (true) WITH CHECK (true)"
        )

    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON app_user TO {_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON otp_challenge TO {_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON auth_session TO {_ROLE}")
    # Append-only; the three columns the abuse counters read are the only readable ones.
    op.execute(f"GRANT INSERT ON auth_audit_event TO {_ROLE}")
    op.execute(f"GRANT SELECT (at, event, ip_hash) ON auth_audit_event TO {_ROLE}")


def downgrade() -> None:
    # Dropping the tables drops their policies, grants and indexes.
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("REVOKE USAGE ON SCHEMA public FROM guidance_auth")
    op.execute(_REVOKE_CONNECT)
    # The role is cluster-wide and may serve other databases; it is not dropped.
