import json
import uuid
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import override_settings

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.sql_guard import SqlGuardError, execute_readonly_sql, validate_readonly_sql
from purchases.models import Cafe, Category, Product, Unit

User = get_user_model()


def _make_ctx(user, *, is_global: bool = True, allowed_cafe_ids: list[int] | None = None) -> McpAuthContext:
    return McpAuthContext(
        user=user,
        scope='read_only',
        is_global=is_global,
        allowed_cafe_ids=allowed_cafe_ids or [],
        api_key=None,
        oauth_token=None,
        ip_address='127.0.0.1',
    )


class TestValidateReadonlySql:
    @pytest.mark.parametrize(
        'bad_input',
        [
            None,
            123,
            ['SELECT 1'],
            '',
            '   \n\t  ',
            '-- just a comment',
            '/* just a comment */',
            ';',
            'SELECT 1\x00',
            "SELECT 'unclosed",
            'SELECT "unclosed',
            "SELECT 'foo\\' ; DROP TABLE purchases_cafe --'",
            "SELECT 'a\\', 'b'",
            'SELECT $$unclosed ; DROP TABLE purchases_cafe',
            'SELECT $tag$unclosed ; DROP TABLE purchases_cafe',
        ],
    )
    def test_rejects_invalid_empty_nul_and_malformed_inputs(self, bad_input):
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(bad_input)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        'dangerous_sql',
        [
            'DELETE FROM purchases_cafe',
            "UPDATE purchases_cafe SET name = 'hacked'",
            "INSERT INTO purchases_cafe (name, code) VALUES ('x', 'x')",
            'DROP TABLE purchases_cafe',
            'ALTER TABLE purchases_cafe ADD COLUMN evil TEXT',
            'TRUNCATE TABLE purchases_cafe',
            'CREATE TABLE evil (id INT)',
            "REPLACE INTO purchases_cafe (id, name, code) VALUES (1, 'x', 'x')",
            "MERGE INTO purchases_cafe USING (SELECT 1) s ON 1=1 WHEN MATCHED THEN DELETE",
            'SELECT 1; DROP TABLE purchases_cafe;',
            'SELECT 1; SELECT 2',
            'SELECT 1;;',
            'SELECT 1; -- comment\nDELETE FROM purchases_cafe',
            "/* safe */ UPDATE purchases_cafe SET name = 'x'",
            '-- comment\nDELETE FROM purchases_cafe',
            "/*+ hint */ UPDATE purchases_cafe SET name = 'x'",
            "UPDATE/*c*/purchases_cafe SET name = 'x'",
            'WITH x AS (SELECT 1) DELETE FROM purchases_cafe',
            "WITH x AS (SELECT 1) UPDATE purchases_cafe SET name = 'x'",
            "WITH x AS (SELECT 1) INSERT INTO purchases_cafe (name, code) VALUES ('x', 'x')",
            "WITH x AS (SELECT 1), y AS (INSERT INTO purchases_cafe (name, code) VALUES ('x', 'x') RETURNING *) SELECT * FROM y",
            "WITH x AS (SELECT 1) REPLACE INTO purchases_cafe (id, name, code) VALUES (1, 'x', 'x')",
            'WITH x AS (VALUES (1))',
            'SELECT * FROM (DELETE FROM purchases_cafe RETURNING *) t',
            'PRAGMA table_info(purchases_user)',
            'PRAGMA query_only = OFF',
            "ATTACH DATABASE ':memory:' AS aux",
            'DETACH DATABASE aux',
            'VACUUM',
            'REINDEX',
            'ANALYZE',
            "COPY purchases_cafe TO '/tmp/out.csv'",
            'GRANT ALL ON purchases_cafe TO public',
            'REVOKE ALL ON purchases_cafe FROM public',
            'EXEC sp_executesql',
            'EXECUTE evil_proc()',
            'CALL evil_proc()',
            "SELECT load_extension('evil.so')",
            'LOCK TABLE purchases_cafe IN ACCESS EXCLUSIVE MODE',
            "SET statement_timeout = '0'",
            'SELECT * INTO evil_copy FROM purchases_cafe',
            "SELECT * FROM purchases_cafe INTO OUTFILE '/tmp/x'",
            "SELECT * FROM purchases_cafe INTO DUMPFILE '/tmp/x'",
            'SELECT * FROM purchases_cafe FOR UPDATE',
            'SELECT * FROM purchases_cafe FOR SHARE',
            'SELECT * FROM purchases_cafe FOR KEY SHARE',
            'SELECT * FROM purchases_cafe FOR NO KEY UPDATE',
            'EXPLAIN SELECT * FROM purchases_cafe',
            '(SELECT 1)',
            'BEGIN',
            'COMMIT',
            'ROLLBACK',
        ],
    )
    def test_blocks_dml_ddl_multi_statement_cte_and_admin_commands(self, dangerous_sql):
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(dangerous_sql)

    @pytest.mark.parametrize(
        'blocked_table_sql',
        [
            'SELECT * FROM mcp_bridge_mcpapikey',
            'SELECT * FROM MCP_BRIDGE_MCPAPIKEY',
            'SELECT * FROM mcp_bridge_mcpapikey_allowed_cafes',
            'SELECT * FROM django_session',
            'SELECT * FROM authtoken_token',
            'SELECT * FROM auth_permission',
            'SELECT * FROM auth_group',
            'SELECT * FROM auth_group_permissions',
            'SELECT * FROM django_migrations',
            'SELECT * FROM mcp_bridge_mcpoauthtoken',
            'SELECT * FROM mcp_bridge_mcpoauthcode',
            'SELECT * FROM mcp_bridge_mcpoauthclient',
            'SELECT * FROM mcp_bridge_mcpsettings',
            'SELECT * FROM django_content_type',
            'SELECT * FROM django_admin_log',
            'SELECT * FROM "public"."mcp_bridge_mcpoauthtoken"',
            'SELECT * FROM public.mcp_bridge_mcpapikey',
            'SELECT * FROM [public].[mcp_bridge_mcpapikey]',
            'SELECT * FROM `public`.`django_session`',
            'SELECT * FROM "public.mcp_bridge_mcpapikey"',
            'WITH cte AS (SELECT id FROM "main"."mcp_bridge_mcpapikey") SELECT * FROM cte',
        ],
    )
    def test_blocks_tier_0_tables_with_quotes_and_schema_prefixes(self, blocked_table_sql):
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(blocked_table_sql)

    @pytest.mark.parametrize(
        'dangerous_func_sql',
        [
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT pg_read_binary_file('/etc/passwd')",
            "SELECT pg_ls_dir('/etc')",
            "SELECT pg_stat_file('/etc/passwd')",
            'SELECT pg_terminate_backend(123)',
            'SELECT pg_cancel_backend(123)',
            "SELECT lo_import('/etc/passwd')",
            "SELECT lo_export(123, '/tmp/x')",
            "SELECT dblink('host=evil', 'SELECT 1')",
            "SELECT set_config('statement_timeout', '0', false)",
            'SELECT * FROM pg_catalog.pg_read_file(\'/etc/passwd\')',
            'SELECT "pg_read_file"(\'/etc/passwd\')',
            "SELECT * FROM pragma_table_info('mcp_bridge_mcpapikey')",
        ],
    )
    def test_blocks_dangerous_admin_and_file_functions(self, dangerous_func_sql):
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(dangerous_func_sql)

    def test_allows_valid_select_cte_joins_and_string_literals_and_strips_single_semicolon(self):
        q1 = validate_readonly_sql(
            "SELECT p.id, p.name FROM purchases_product p "
            "JOIN purchases_cafe c ON c.id = p.cafe_id "
            "WHERE p.name = %s AND p.name != 'delete me' AND p.name != 'pg_read_file';"
        )
        assert not q1.endswith(';')
        assert 'SELECT p.id' in q1

        q2 = validate_readonly_sql(
            '/* fetch totals */ WITH cte AS (SELECT cafe_id, COUNT(*) AS cnt FROM purchases_product GROUP BY cafe_id) '
            'SELECT * FROM cte ORDER BY cnt DESC; -- trailing comment'
        )
        assert not q2.endswith(';')
        assert q2.upper().startswith('WITH ')

        q3 = validate_readonly_sql(
            "SELECT REPLACE(name, 'a', 'b'), SUBSTRING(name FROM 1 FOR 3), ';' "
            "FROM purchases_product WHERE name = 'it''s fine'"
        )
        assert q3.upper().startswith('SELECT ')

        q4 = validate_readonly_sql('SELECT key FROM purchases_kukeritem UNION SELECT code FROM purchases_cafe')
        assert 'UNION' in q4.upper()

        q5 = validate_readonly_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_name = 'purchases_cafe'"
        )
        assert 'information_schema' in q5

        q6 = validate_readonly_sql('SELECT * FROM purchases_cafe /*+ ; DROP TABLE purchases_cafe */')
        assert q6 == 'SELECT * FROM purchases_cafe'


@pytest.mark.django_db
class TestExecuteReadonlySql:
    @pytest.fixture
    def seed_data(self):
        cafe = Cafe.objects.create(name='Test Cafe', code='test_cafe')
        unit = Unit.objects.create(name='Kilogram', symbol='kg', cafe=cafe)
        cat = Category.objects.create(name='Coffee', cafe=cafe)
        prod = Product.objects.create(
            name='Espresso Beans',
            unit=unit,
            category=cat,
            cafe=cafe,
            base_unit_price=Decimal('125000.50'),
        )
        ceo = User.objects.create_user(username='ceo_sql', password='super_secret_pw', role='ceo', cafe=None)
        mgr = User.objects.create_user(username='mgr_sql', password='mgr_secret_pw', role='manager', cafe=cafe)
        return {'cafe': cafe, 'unit': unit, 'cat': cat, 'prod': prod, 'ceo': ceo, 'mgr': mgr}

    def test_non_global_context_raises_permission_error(self, seed_data):
        restricted_ctx = _make_ctx(seed_data['mgr'], is_global=False, allowed_cafe_ids=[seed_data['cafe'].id])
        with pytest.raises(PermissionError):
            execute_readonly_sql(restricted_ctx, 'SELECT 1')

        global_scoped_ctx = _make_ctx(seed_data['ceo'], is_global=False, allowed_cafe_ids=[seed_data['cafe'].id])
        with pytest.raises(PermissionError):
            execute_readonly_sql(global_scoped_ctx, 'SELECT 1')

    def test_rejects_invalid_params_and_limit(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        with pytest.raises(SqlGuardError):
            execute_readonly_sql(ctx, 'SELECT 1', params='bad')  # type: ignore[arg-type]
        with pytest.raises(SqlGuardError):
            execute_readonly_sql(ctx, 'SELECT 1', limit='abc')  # type: ignore[arg-type]
        with pytest.raises(SqlGuardError):
            execute_readonly_sql(ctx, 'SELECT 1', limit=True)  # type: ignore[arg-type]

    def test_redacts_password_and_sensitive_columns_and_supports_params(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        result = execute_readonly_sql(
            ctx,
            'SELECT * FROM purchases_user WHERE username = %s',
            params=['ceo_sql'],
        )
        assert 'password' not in result['columns']
        assert 'password' in result['redacted_columns']
        assert result['row_count'] == 1
        assert result['truncated'] is False
        assert result['rows'][0]['username'] == 'ceo_sql'
        assert 'password' not in result['rows'][0]
        json.dumps(result)

        # Named dict parameters + multiple sensitive fields + zero-row query still reports redacted_columns
        zero_res = execute_readonly_sql(
            ctx,
            "SELECT id, password, 'sec' AS api_secret, 'tok' AS oauth_token_hash "
            'FROM purchases_user WHERE username = %(uname)s',
            params={'uname': 'does_not_exist'},
        )
        assert zero_res['columns'] == ['id']
        assert zero_res['redacted_columns'] == ['password', 'api_secret', 'oauth_token_hash']
        assert zero_res['row_count'] == 0
        assert zero_res['rows'] == []

    def test_serializes_sqlite_bytes_and_pg_python_types_via_public_api(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)

        # Real SQLite execution with hex BLOB literals -> bytes serialized cleanly
        res_sqlite = execute_readonly_sql(
            ctx,
            "SELECT X'68656c6c6f' AS txt_bytes, X'fffe' AS raw_bytes, base_unit_price, created_at "
            'FROM purchases_product WHERE id = %s',
            params=[seed_data['prod'].id],
        )
        assert res_sqlite['row_count'] == 1
        assert res_sqlite['rows'][0]['txt_bytes'] == 'hello'
        assert res_sqlite['rows'][0]['raw_bytes'] == 'fffe'
        json.dumps(res_sqlite)

        # Full DB-API Python types (as returned by psycopg2 on PostgreSQL): Decimal, datetime, date, UUID, bytes
        sample_uuid = uuid.uuid4()
        sample_dt = datetime(2026, 5, 10, 14, 30, 0, tzinfo=dt_timezone.utc)
        sample_date = date(2026, 5, 10)

        class TypesCursor:
            description = [
                ('amount',),
                ('created_at',),
                ('due_date',),
                ('change_id',),
                ('payload',),
            ]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                return None

            def fetchmany(self, size):
                return [(Decimal('42.75'), sample_dt, sample_date, sample_uuid, b'hello-bytes')]

        fake_conn = SimpleNamespace(vendor='postgresql', cursor=lambda: TypesCursor())
        with (
            patch('mcp_bridge.sql_guard.connection', fake_conn),
            patch('mcp_bridge.sql_guard.transaction.atomic'),
        ):
            res_types = execute_readonly_sql(ctx, 'SELECT 1 AS amount')

        assert res_types['rows'] == [
            {
                'amount': '42.75',
                'created_at': '2026-05-10T14:30:00+00:00',
                'due_date': '2026-05-10',
                'change_id': str(sample_uuid),
                'payload': 'hello-bytes',
            }
        ]
        json.dumps(res_types)

    @override_settings(MCP_SQL_MAX_ROWS=3)
    def test_limit_is_clamped_and_sets_truncated_flag(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        for idx in range(5):
            Category.objects.create(name=f'Cat {idx}', cafe=seed_data['cafe'])

        # limit=500 clamped to MCP_SQL_MAX_ROWS=3, with >3 rows -> truncated=True
        res_capped = execute_readonly_sql(
            ctx,
            'SELECT id, name FROM purchases_category ORDER BY id',
            limit=500,
        )
        assert res_capped['row_count'] == 3
        assert len(res_capped['rows']) == 3
        assert res_capped['truncated'] is True

        # limit=0 clamped to minimum 1
        res_min = execute_readonly_sql(
            ctx,
            'SELECT id, name FROM purchases_category ORDER BY id',
            limit=0,
        )
        assert res_min['row_count'] == 1
        assert res_min['truncated'] is True

        # Fewer rows than limit -> truncated=False
        res_exact = execute_readonly_sql(
            ctx,
            'SELECT id FROM purchases_cafe',
            limit=10,
        )
        assert res_exact['row_count'] == 1
        assert res_exact['truncated'] is False

    def test_sqlite_enforces_query_only_during_execution_and_restores_off_after_success_and_error(self, seed_data):
        from django.db import connection

        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        connection.ensure_connection()
        raw_conn = connection.connection
        assert raw_conn is not None

        def _read_query_only():
            return raw_conn.execute('PRAGMA query_only').fetchone()[0]

        raw_conn.create_function('test_read_qo', 0, _read_query_only)
        try:
            res = execute_readonly_sql(ctx, 'SELECT test_read_qo() AS qo')
            assert res['rows'] == [{'qo': 1}]
            assert _read_query_only() == 0

            # ORM write must succeed after execute_readonly_sql
            c_after_ok = Cafe.objects.create(name='After OK', code='after_ok')
            assert c_after_ok.pk is not None

            # Even if query fails with a DB OperationalError, PRAGMA query_only=OFF must still be restored
            with pytest.raises(OperationalError):
                execute_readonly_sql(ctx, 'SELECT * FROM nonexistent_table_for_test')

            assert _read_query_only() == 0
            c_after_err = Cafe.objects.create(name='After Err', code='after_err')
            assert c_after_err.pk is not None
        finally:
            raw_conn.create_function('test_read_qo', 0, None)

    def test_unsupported_vendor_raises_sql_guard_error(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        fake_conn = SimpleNamespace(vendor='mysql')
        with (
            patch('mcp_bridge.sql_guard.connection', fake_conn),
            pytest.raises(SqlGuardError),
        ):
            execute_readonly_sql(ctx, 'SELECT 1')

    @override_settings(MCP_SQL_TIMEOUT_SECONDS=0.05)
    def test_sqlite_timeout_raises_sql_guard_error_and_restores_writability(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        slow_cte = (
            'WITH RECURSIVE cnt(x) AS ('
            'SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 100000000'
            ') SELECT COUNT(*) AS total FROM cnt'
        )
        with pytest.raises(SqlGuardError):
            execute_readonly_sql(ctx, slow_cte)

        # Progress handler cleared AND PRAGMA query_only=OFF restored so ORM writes still work
        c_after_timeout = Cafe.objects.create(name='After Timeout', code='after_timeout')
        assert c_after_timeout.pk is not None

    @override_settings(MCP_SQL_TIMEOUT_SECONDS=5)
    def test_postgresql_branch_sets_readonly_and_statement_timeout_and_maps_timeout(self, seed_data):
        ctx = _make_ctx(seed_data['ceo'], is_global=True)
        executed: list[tuple[str, object]] = []

        class FakeCursor:
            def __init__(self, should_timeout: bool = False):
                self.should_timeout = should_timeout
                self.description = [('id',), ('password',)]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                executed.append((sql, params))
                if self.should_timeout and sql.startswith('SELECT'):
                    raise OperationalError('canceling statement due to statement timeout')

            def fetchmany(self, size):
                assert size == 11
                return [(1, 'secret-hash')]

        fake_conn = SimpleNamespace(
            vendor='postgresql',
            cursor=lambda: FakeCursor(should_timeout=False),
        )

        with (
            patch('mcp_bridge.sql_guard.connection', fake_conn),
            patch('mcp_bridge.sql_guard.transaction.atomic'),
        ):
            res = execute_readonly_sql(ctx, 'SELECT id, password FROM purchases_user', limit=10)

        assert ('SET TRANSACTION READ ONLY', None) in executed
        assert ('SET LOCAL statement_timeout = %s', [5000]) in executed
        assert res['columns'] == ['id']
        assert res['redacted_columns'] == ['password']
        assert res['rows'] == [{'id': 1}]

        fake_timeout_conn = SimpleNamespace(
            vendor='postgresql',
            cursor=lambda: FakeCursor(should_timeout=True),
        )
        with (
            patch('mcp_bridge.sql_guard.connection', fake_timeout_conn),
            patch('mcp_bridge.sql_guard.transaction.atomic'),
            pytest.raises(SqlGuardError),
        ):
            execute_readonly_sql(ctx, 'SELECT id, password FROM purchases_user', limit=10)
