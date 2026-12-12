"""vector extension, app role, rls_probe with row level security

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None

# Local development password only; real environments set it out of band.
_CREATE_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'guidance_app') THEN
        CREATE ROLE guidance_app LOGIN PASSWORD 'guidance_app'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
    END IF;
END
$$
"""

_GRANT_CONNECT = """
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO guidance_app', current_database());
END
$$
"""

_REVOKE_CONNECT = """
DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM guidance_app', current_database());
END
$$
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(_CREATE_ROLE)
    op.execute(_GRANT_CONNECT)
    op.execute("GRANT USAGE ON SCHEMA public TO guidance_app")
    # Future tables created by the owner are usable by the app role (RLS still applies).
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO guidance_app"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO guidance_app"
    )

    op.execute(
        """
        CREATE TABLE rls_probe (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            owner_user_id text NOT NULL,
            note text NOT NULL DEFAULT ''
        )
        """
    )
    op.execute("ALTER TABLE rls_probe ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE rls_probe FORCE ROW LEVEL SECURITY")
    # nullif: an unset or emptied setting yields NULL, so nothing matches (fail closed).
    op.execute(
        """
        CREATE POLICY rls_probe_owner ON rls_probe
            FOR ALL TO PUBLIC
            USING (owner_user_id = nullif(current_setting('app.current_user_id', true), ''))
            WITH CHECK (owner_user_id = nullif(current_setting('app.current_user_id', true), ''))
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON rls_probe TO guidance_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS rls_probe")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM guidance_app"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE USAGE, SELECT ON SEQUENCES FROM guidance_app"
    )
    op.execute("REVOKE USAGE ON SCHEMA public FROM guidance_app")
    op.execute(_REVOKE_CONNECT)
    # The role is cluster-wide and may serve other databases; it is not dropped.
    op.execute("DROP EXTENSION IF EXISTS vector")
