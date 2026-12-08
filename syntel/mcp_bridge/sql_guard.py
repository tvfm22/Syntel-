"""Multi-layer read-only SQL guard, timeout enforcement, and secret field redaction."""
from __future__ import annotations

import time
import uuid
from datetime import date, datetime, time as time_type
from decimal import Decimal
from typing import Any

import sqlparse
from django.conf import settings
from django.db import OperationalError, connection, transaction
from sqlparse import tokens as sql_tokens

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import is_sensitive_field, is_table_blocked

_FORBIDDEN_KEYWORDS = frozenset({
    'INSERT',
    'UPDATE',
    'DELETE',
    'DROP',
    'ALTER',
    'ATTACH',
    'DETACH',
    'PRAGMA',
    'VACUUM',
    'COPY',
    'GRANT',
    'REVOKE',
    'CREATE',
    'TRUNCATE',
    'EXEC',
    'EXECUTE',
    'CALL',
    'MERGE',
    'LOAD_EXTENSION',
    'REINDEX',
    'ANALYZE',
    'LOCK',
    'SET',
    'INTO',
    'BEGIN',
    'COMMIT',
    'ROLLBACK',
    'SAVEPOINT',
    'RELEASE',
    'PREPARE',
    'DEALLOCATE',
    'DO',
    'EXPLAIN',
    'SHOW',
    'RESET',
    'DISCARD',
    'LISTEN',
    'NOTIFY',
    'UNLISTEN',
    'CLUSTER',
    'REASSIGN',
})

_BLOCKED_FUNCTIONS = frozenset({
    'pg_read_file',
    'pg_read_binary_file',
    'pg_ls_dir',
    'pg_stat_file',
    'pg_terminate_backend',
    'pg_cancel_backend',
    'pg_reload_conf',
    'pg_rotate_logfile',
    'pg_switch_wal',
    'pg_create_restore_point',
    'pg_export_snapshot',
    'pg_ls_waldir',
    'pg_ls_logdir',
    'pg_ls_tmpdir',
    'pg_ls_archive_statusdir',
    'pg_import_system_collations',
    'lo_import',
    'lo_export',
    'lo_create',
    'lo_unlink',
    'lo_from_bytea',
    'lo_get',
    'lo_put',
    'dblink',
    'dblink_exec',
    'dblink_connect',
    'dblink_connect_u',
    'dblink_send_query',
    'dblink_open',
    'set_config',
    'query_to_xml',
    'query_to_json',
    'copy_to',
    'load_extension',
    'fts3_tokenizer',
})

_TIMEOUT_ERROR_MESSAGE = 'زمان اجرای کوئری از سقف مجاز گذشت.'


class SqlGuardError(Exception):
    """Raised when SQL fails read-only validation, safety checks, or times out."""


def _unquote_identifier(part: str) -> str:
    cleaned = part.strip()
    if len(cleaned) >= 2:
        if cleaned.startswith('[') and cleaned.endswith(']'):
            cleaned = cleaned[1:-1]
        elif cleaned.startswith('"') and cleaned.endswith('"'):
            cleaned = cleaned[1:-1].replace('""', '"')
        elif cleaned.startswith('`') and cleaned.endswith('`'):
            cleaned = cleaned[1:-1].replace('``', '`')
    return cleaned.strip().lower()


def _extract_identifier_candidates(raw_value: str) -> list[str]:
    unquoted = _unquote_identifier(raw_value)
    if not unquoted:
        return []
    candidates = [unquoted]
    if '.' in unquoted:
        parts = [_unquote_identifier(segment) for segment in unquoted.split('.')]
        candidates.extend(part for part in parts if part)
    return candidates


def _is_quoted_identifier(token: sqlparse.sql.Token) -> bool:
    if token.ttype is sql_tokens.Literal.String.Symbol:
        return True
    val = token.value
    return (
        (val.startswith('`') and val.endswith('`'))
        or (val.startswith('[') and val.endswith(']'))
        or (val.startswith('"') and val.endswith('"'))
    )


def _is_string_literal(token: sqlparse.sql.Token) -> bool:
    if token.ttype is sql_tokens.Literal:
        return True
    return (
        token.ttype in sql_tokens.Literal.String
        and token.ttype is not sql_tokens.Literal.String.Symbol
    )


def _check_identifier_safety(raw_value: str) -> None:
    for candidate in _extract_identifier_candidates(raw_value):
        if is_table_blocked(candidate):
            raise SqlGuardError(f'دسترسی به جدول مسدودشده مجاز نیست: {candidate}')
        if candidate in _BLOCKED_FUNCTIONS or candidate.startswith('pragma_'):
            raise SqlGuardError(f'استفاده از تابع غیرمجاز در کوئری مجاز نیست: {candidate}')


def _check_unquoted_keyword_safety(
    token: sqlparse.sql.Token,
    index: int,
    meaningful_tokens: list[sqlparse.sql.Token],
) -> None:
    upper_val = token.value.upper()
    if upper_val in _FORBIDDEN_KEYWORDS:
        raise SqlGuardError(f'دستور یا کلیدواژه غیرمجاز در کوئری: {upper_val}')

    if upper_val == 'REPLACE':
        next_tok = meaningful_tokens[index + 1] if index + 1 < len(meaningful_tokens) else None
        is_scalar_call = token.ttype is sql_tokens.Name and next_tok is not None and next_tok.value == '('
        if not is_scalar_call:
            raise SqlGuardError('دستور REPLACE در کوئری فقط-خواندنی مجاز نیست.')

    if upper_val == 'FOR' and token.ttype in sql_tokens.Keyword:
        next_tok = meaningful_tokens[index + 1] if index + 1 < len(meaningful_tokens) else None
        if next_tok is not None and next_tok.value.upper() in ('UPDATE', 'SHARE', 'NO', 'KEY'):
            raise SqlGuardError('قفل‌گذاری ردیف‌ها (FOR UPDATE / FOR SHARE) در کوئری فقط-خواندنی مجاز نیست.')


def _reconstruct_cleaned_sql(stmt: sqlparse.sql.Statement, strip_trailing_semicolon: bool) -> str:
    parts = [
        ' ' if tok.ttype in sql_tokens.Comment else tok.value
        for tok in stmt.flatten()
    ]
    cleaned = ''.join(parts).strip()
    if strip_trailing_semicolon and cleaned.endswith(';'):
        cleaned = cleaned[:-1].strip()
    return cleaned


def _extract_meaningful_tokens(stmt: sqlparse.sql.Statement) -> list[sqlparse.sql.Token]:
    return [
        tok
        for tok in stmt.flatten()
        if not tok.is_whitespace and tok.ttype not in sql_tokens.Comment
    ]


def _validate_statement_header(
    stmt: sqlparse.sql.Statement,
    meaningful_tokens: list[sqlparse.sql.Token],
) -> None:
    first_tok = meaningful_tokens[0]
    first_upper = first_tok.value.upper()
    if first_upper not in ('SELECT', 'WITH') or first_tok.ttype not in sql_tokens.Keyword:
        raise SqlGuardError('فقط کوئری‌های SELECT یا WITH مجاز هستند.')

    stmt_type = (stmt.get_type() or 'UNKNOWN').upper()
    if first_upper == 'SELECT' and stmt_type != 'SELECT':
        raise SqlGuardError('نوع دستور SQL باید SELECT باشد.')
    if first_upper == 'WITH':
        if stmt_type not in ('SELECT', 'UNKNOWN'):
            raise SqlGuardError('کوئری CTE فقط برای SELECT مجاز است.')
        has_select = any(
            tok.ttype in sql_tokens.Keyword and tok.value.upper() == 'SELECT'
            for tok in meaningful_tokens[1:]
        )
        if not has_select:
            raise SqlGuardError('کوئری CTE باید شامل دستور SELECT باشد.')


def validate_readonly_sql(sql: str) -> str:
    """Validate that sql is a single safe read-only SELECT/WITH query and return cleaned SQL."""
    if not isinstance(sql, str):
        raise SqlGuardError('کوئری SQL باید یک رشته متنی باشد.')
    if '\x00' in sql:
        raise SqlGuardError('کوئری SQL شامل کاراکتر غیرمجاز است.')
    if not sql.strip():
        raise SqlGuardError('کوئری SQL نمی‌تواند خالی باشد.')

    stripped_comments = sqlparse.format(sql, strip_comments=True).strip()
    if not stripped_comments:
        raise SqlGuardError('کوئری SQL نمی‌تواند خالی باشد.')

    parsed = sqlparse.parse(stripped_comments)
    non_empty = [
        (stmt, toks)
        for stmt in parsed
        if (toks := _extract_meaningful_tokens(stmt))
    ]
    if len(non_empty) != 1:
        raise SqlGuardError('تنها اجرای یک دستور SQL مجاز است.')

    stmt, meaningful_tokens = non_empty[0]

    if any(tok.value == ';' for tok in meaningful_tokens[:-1]):
        raise SqlGuardError('اجرای چند دستور هم‌زمان با نقطه‌ویرگول مجاز نیست.')

    has_trailing_semicolon = meaningful_tokens[-1].value == ';'
    if has_trailing_semicolon:
        meaningful_tokens = meaningful_tokens[:-1]
        if not meaningful_tokens:
            raise SqlGuardError('کوئری SQL نمی‌تواند خالی باشد.')

    _validate_statement_header(stmt, meaningful_tokens)

    for idx, tok in enumerate(meaningful_tokens):
        if tok.ttype is sql_tokens.Error:
            raise SqlGuardError('نحو کوئری SQL نامعتبر یا کوتیشن باز است.')

        if _is_string_literal(tok):
            # Reject backslash-escaped quotes to prevent sqlparse vs SQLite/PostgreSQL parser differentials.
            if "\\'" in tok.value:
                raise SqlGuardError('استفاده از بک‌اسلش قبل از کوتیشن در رشته مجاز نیست.')
            continue

        if _is_quoted_identifier(tok):
            if '\\"' in tok.value:
                raise SqlGuardError('استفاده از بک‌اسلش قبل از کوتیشن در شناسه مجاز نیست.')
            _check_identifier_safety(tok.value)
            continue

        _check_unquoted_keyword_safety(tok, idx, meaningful_tokens)
        _check_identifier_safety(tok.value)

    cleaned_sql = _reconstruct_cleaned_sql(stmt, strip_trailing_semicolon=has_trailing_semicolon)
    if not cleaned_sql:
        raise SqlGuardError('کوئری SQL نمی‌تواند خالی باشد.')
    return cleaned_sql


def _serialize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time_type)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(value)
        try:
            return raw_bytes.decode('utf-8')
        except UnicodeDecodeError:
            return raw_bytes.hex()
    if isinstance(value, dict):
        return {
            str(key): _serialize_value(item)
            for key, item in value.items()
            if not is_sensitive_field(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    return str(value)


def _normalize_params(params: list | tuple | dict | None) -> list[Any] | dict[str, Any] | None:
    if params is None:
        return None
    if isinstance(params, (list, tuple)):
        return list(params) if params else None
    if isinstance(params, dict):
        return dict(params) if params else None
    raise SqlGuardError('پارامترهای کوئری باید آرایه یا دیکشنری باشند.')


def _clamp_limit(limit: int) -> int:
    if isinstance(limit, bool):
        raise SqlGuardError('مقدار limit نامعتبر است.')
    try:
        parsed_limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise SqlGuardError('مقدار limit نامعتبر است.') from exc
    max_rows = max(1, int(getattr(settings, 'MCP_SQL_MAX_ROWS', 200)))
    return max(1, min(parsed_limit, max_rows))


def _execute_on_cursor(
    cursor: Any,
    cleaned_sql: str,
    exec_params: list[Any] | dict[str, Any] | None,
    effective_limit: int,
) -> tuple[Any, list[tuple[Any, ...]]]:
    if exec_params is None:
        cursor.execute(cleaned_sql)
    else:
        cursor.execute(cleaned_sql, exec_params)
    description = cursor.description or ()
    rows_raw = cursor.fetchmany(effective_limit + 1)
    return description, rows_raw


def _run_sqlite_query(
    cleaned_sql: str,
    exec_params: list[Any] | dict[str, Any] | None,
    effective_limit: int,
    timeout_seconds: float,
) -> tuple[Any, list[tuple[Any, ...]]]:
    connection.ensure_connection()
    raw_conn = connection.connection
    deadline = time.monotonic() + timeout_seconds

    def _check_deadline() -> int:
        return 1 if time.monotonic() > deadline else 0

    try:
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA query_only = ON')
            if raw_conn is not None:
                raw_conn.set_progress_handler(_check_deadline, 1000)
            return _execute_on_cursor(cursor, cleaned_sql, exec_params, effective_limit)
    except OperationalError as exc:
        if 'interrupted' in str(exc).lower():
            raise SqlGuardError(_TIMEOUT_ERROR_MESSAGE) from exc
        raise
    finally:
        if raw_conn is not None:
            raw_conn.set_progress_handler(None, 0)
        with connection.cursor() as reset_cursor:
            reset_cursor.execute('PRAGMA query_only = OFF')


def _run_postgres_query(
    cleaned_sql: str,
    exec_params: list[Any] | dict[str, Any] | None,
    effective_limit: int,
    timeout_seconds: float,
) -> tuple[Any, list[tuple[Any, ...]]]:
    timeout_ms = max(1, int(round(timeout_seconds * 1000)))
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION READ ONLY')
                cursor.execute('SET LOCAL statement_timeout = %s', [timeout_ms])
                return _execute_on_cursor(cursor, cleaned_sql, exec_params, effective_limit)
    except OperationalError as exc:
        msg = str(exc).lower()
        if 'statement timeout' in msg or 'canceling statement' in msg or 'interrupted' in msg:
            raise SqlGuardError(_TIMEOUT_ERROR_MESSAGE) from exc
        raise


def _build_redacted_result(
    description: Any,
    rows_raw: list[tuple[Any, ...]],
    effective_limit: int,
) -> dict[str, Any]:
    truncated = len(rows_raw) > effective_limit
    if truncated:
        rows_raw = rows_raw[:effective_limit]

    raw_columns = [col_desc[0] for col_desc in description]
    redacted_columns: list[str] = []
    seen_redacted: set[str] = set()
    visible_indices: list[int] = []
    visible_columns: list[str] = []

    for idx, col_name in enumerate(raw_columns):
        if is_sensitive_field(col_name):
            if col_name not in seen_redacted:
                seen_redacted.add(col_name)
                redacted_columns.append(col_name)
        else:
            visible_indices.append(idx)
            visible_columns.append(col_name)

    visible_rows = [
        {
            raw_columns[idx]: _serialize_value(row[idx])
            for idx in visible_indices
        }
        for row in rows_raw
    ]

    return {
        'columns': visible_columns,
        'rows': visible_rows,
        'row_count': len(visible_rows),
        'truncated': truncated,
        'redacted_columns': redacted_columns,
    }


def execute_readonly_sql(
    ctx: McpAuthContext,
    sql: str,
    params: list | dict | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Validate and execute a read-only SQL query for a global MCP context."""
    if ctx is None or not ctx.is_global:
        raise PermissionError('اجرای کوئری SQL فقط برای دسترسی سراسری مجاز است.')

    cleaned_sql = validate_readonly_sql(sql)
    exec_params = _normalize_params(params)
    effective_limit = _clamp_limit(limit)
    timeout_seconds = max(0.001, float(getattr(settings, 'MCP_SQL_TIMEOUT_SECONDS', 10)))

    vendor = connection.vendor
    if vendor == 'sqlite':
        description, rows_raw = _run_sqlite_query(
            cleaned_sql,
            exec_params,
            effective_limit,
            timeout_seconds,
        )
    elif vendor == 'postgresql':
        description, rows_raw = _run_postgres_query(
            cleaned_sql,
            exec_params,
            effective_limit,
            timeout_seconds,
        )
    else:
        raise SqlGuardError(f'درایور پایگاه‌داده پشتیبانی نمی‌شود: {vendor}')

    return _build_redacted_result(description, rows_raw, effective_limit)
