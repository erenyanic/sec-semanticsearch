-- The three database roles and their rights on the database (D69).
--
-- Run by the `db-roles` job on every start, in one transaction, as a role that
-- may create roles. Running it again changes nothing; it also takes back any
-- right on the database or its `public` schema that was granted by hand.
--
--   owner        owns the database and every table; used only by `migrate`
--   app          the API and the CLI: data only, no schema changes
--   maintenance  retention, partitions and clean-up
--
-- Tables are not granted here: the migration that creates a table grants
-- exactly what each role needs on it, so a forgotten grant fails visibly
-- instead of leaving too much access.
--
-- `database/postgres.py` fills in the names in braces (`roles_script()`).

DO $roles$
DECLARE
    product_roles CONSTANT text[] := ARRAY[{owner_name}, {app_name}, {maintenance_name}];
    wanted text;
BEGIN
    FOREACH wanted IN ARRAY product_roles LOOP
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = wanted) THEN
            EXECUTE format(
                'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                wanted
            );
        END IF;
    END LOOP;

    -- Refused rather than repaired: only a superuser may change these, and
    -- someone set them on purpose.
    SELECT rolname INTO wanted
    FROM pg_catalog.pg_roles
    WHERE rolname = ANY (product_roles)
        AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'role "%" has an administrative attribute; remove it first', wanted;
    END IF;

    SELECT member.rolname INTO wanted
    FROM pg_catalog.pg_auth_members AS membership
    JOIN pg_catalog.pg_roles AS member ON member.oid = membership.member
    WHERE member.rolname = ANY (product_roles)
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'role "%" is a member of another role; revoke that first', wanted;
    END IF;
END
$roles$;

-- The database's owner is implicitly the owner of its `public` schema.
ALTER DATABASE {database} OWNER TO {owner};
REVOKE ALL ON DATABASE {database} FROM PUBLIC, {app}, {maintenance};
GRANT CONNECT ON DATABASE {database} TO {app}, {maintenance};

REVOKE ALL ON SCHEMA public FROM PUBLIC, {app}, {maintenance};
GRANT USAGE ON SCHEMA public TO {app}, {maintenance};
