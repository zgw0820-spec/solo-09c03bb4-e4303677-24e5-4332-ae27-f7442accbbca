"""Configuration from environment variables (12-factor style)."""

from __future__ import annotations

import os


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class Settings:
    # MySQL connection
    db_host: str = os.getenv("DB_HOST", "127.0.0.1")
    db_port: int = _int("DB_PORT", 3306)
    db_name: str = os.getenv("DB_NAME", "account_audit")
    db_user: str = os.getenv("DB_USER", "audit")
    db_password: str = os.getenv("DB_PASSWORD", "auditpw")
    db_connect_timeout: int = _int("DB_CONNECT_TIMEOUT", 10)

    # Account table / columns (override if your schema uses other names)
    account_schema: str = os.getenv("ACCOUNT_SCHEMA", os.getenv("DB_NAME", "account_audit"))
    account_table: str = os.getenv("ACCOUNT_TABLE", "account")
    id_column: str = os.getenv("ID_COLUMN", "id")
    login_column: str = os.getenv("LOGIN_COLUMN", "login_name")

    # Collation the login column is migrating TO
    target_collation: str = os.getenv("TARGET_COLLATION", "utf8mb4_0900_ai_ci")

    # Stress-test bench: fixed table populated by POST /bench/refresh.
    bench_table: str = os.getenv("BENCH_TABLE", "account_bench")
    # Prefix for the copy being retired by a swap, e.g. "_account_bench_old_ab12cd34".
    bench_retired_table: str = os.getenv("BENCH_RETIRED_TABLE", "_account_bench_old")
    # Cross-process refresh mutex (MySQL GET_LOCK), max 64 chars.
    bench_lock_name: str = os.getenv("BENCH_LOCK_NAME", "")
    # Publish budget for readers of the old copy; capped at 2 seconds.
    bench_publish_wait_seconds: int = _int("BENCH_PUBLISH_WAIT_SECONDS", 2)
    # Metadata-lock budget while copying / cleaning up (seconds).
    bench_copy_lock_wait_seconds: int = _int("BENCH_COPY_LOCK_WAIT_SECONDS", 5)
    # Socket read/write timeout for the (server-side) copy statement.
    bench_copy_timeout_seconds: int = _int("BENCH_COPY_TIMEOUT_SECONDS", 600)


settings = Settings()
