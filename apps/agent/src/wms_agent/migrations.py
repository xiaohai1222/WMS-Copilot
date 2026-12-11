"""版本化幂等数据库自动迁移执行器与受控默认种子初始化器。

安全特性（Phase 2.1 加固）：
- 全程受 PostgreSQL 会话级咨询锁 `pg_advisory_lock(88421001)` 互斥保护，杜绝多进程并发迁移竞态；
- `infra/migrations` 目录缺失或为空时显式抛错，杜绝静默跳过导致缺表故障；
- 默认演示账号仅在 `DEMO_SEED_ENABLED=true` 时幂等写入，生产部署关闭后绝不自动创建弱口令超管。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from psycopg import Connection

from wms_agent.config import REPO_ROOT, settings
from wms_agent.db import db
from wms_agent.security import hash_password, verify_password

logger = logging.getLogger("wms_agent.migrations")

DEFAULT_MIGRATIONS_DIR = REPO_ROOT / "infra" / "migrations"
DEFAULT_DEMO_PASSWORD = "Demo1234!"
MIGRATION_ADVISORY_LOCK_KEY = 88421001

DEFAULT_WORKSPACE = {
    "slug": "wms-demo",
    "name": "跨境云仓 WMS",
    "description": "默认跨境云仓智能运维工作区（OMS/WMS/TMS 订单、账单、物流与知识库）",
}

DEFAULT_DEMO_USERS: tuple[dict[str, Any], ...] = (
    {
        "username": "admin",
        "display_name": "系统管理员",
        "role": "admin",
        "allowed_tenants": [],
    },
    {
        "username": "dev_li",
        "display_name": "李研发",
        "role": "developer",
        "allowed_tenants": [],
    },
    {
        "username": "ops_alice",
        "display_name": "运营 Alice",
        "role": "operator",
        "allowed_tenants": ["1008", "1009"],
    },
    {
        "username": "ops_bob",
        "display_name": "运营 Bob",
        "role": "operator",
        "allowed_tenants": ["1008"],
    },
    {
        "username": "support_chen",
        "display_name": "客服 Chen",
        "role": "support",
        "allowed_tenants": [],
    },
)


def _ensure_migrations_table(conn: Connection[Any]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version      TEXT PRIMARY KEY,
                description  TEXT NOT NULL DEFAULT '',
                applied_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )


def _extract_sql_description(sql_path: Path, sql_text: str) -> str:
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("--"):
            text = stripped.lstrip("-").strip()
            if text and not text.startswith("=") and text != sql_path.name:
                return text[:200]
            continue
        break
    return sql_path.stem


def _seed_on_connection(conn: Connection[Any]) -> dict[str, Any]:
    """在已持有迁移互斥锁的连接事务内幂等写入默认工作区与（可选）演示账号。"""
    created_users: list[str] = []
    with conn.cursor() as cur:
        # 1. 幂等确保默认工作区存在（先锁工作区表防止并发默认冲突）
        cur.execute("SELECT id, slug, is_default FROM workspaces ORDER BY id ASC FOR UPDATE")
        existing_ws = cur.fetchall()
        default_ws = next((w for w in existing_ws if bool(w.get("is_default"))), None)
        demo_ws = next((w for w in existing_ws if str(w.get("slug")) == DEFAULT_WORKSPACE["slug"]), None)

        if demo_ws is None:
            cur.execute(
                """
                INSERT INTO workspaces (slug, name, description, is_default)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (slug) DO NOTHING
                RETURNING id
                """,
                (
                    DEFAULT_WORKSPACE["slug"],
                    DEFAULT_WORKSPACE["name"],
                    DEFAULT_WORKSPACE["description"],
                    default_ws is None,
                ),
            )
            inserted = cur.fetchone()
            if inserted is not None:
                ws_id = int(inserted["id"])
            else:
                cur.execute(
                    "SELECT id FROM workspaces WHERE slug = %s LIMIT 1",
                    (DEFAULT_WORKSPACE["slug"],),
                )
                ws_id = int(cur.fetchone()["id"])
        else:
            ws_id = int(demo_ws["id"])
            if default_ws is None:
                cur.execute(
                    "UPDATE workspaces SET is_default = TRUE, updated_at = NOW() WHERE id = %s",
                    (ws_id,),
                )

        # 2. 仅当 DEMO_SEED_ENABLED=true 时幂等写入默认演示数据源与 4 个默认演示账号（绝不覆盖已改密码）
        admin_seed_pwd = settings.admin_seed_password.strip()
        if settings.demo_seed_enabled:
            cur.execute("SELECT to_regclass('workspace_datasources') AS table_name")
            if cur.fetchone()["table_name"] is not None:
                cur.execute(
                    """
                    INSERT INTO workspace_datasources
                        (workspace_id, name, engine, dsn_ref, max_connections, query_timeout_ms, max_rows)
                    VALUES (%s, 'wms-demo-pg', 'postgresql', 'env:DATABASE_URL', 5, 3000, 50)
                    ON CONFLICT (workspace_id, name) DO NOTHING
                    """,
                    (ws_id,),
                )

            for item in DEFAULT_DEMO_USERS:
                cur.execute(
                    "SELECT id FROM users WHERE username = %s LIMIT 1",
                    (item["username"],),
                )
                if cur.fetchone() is not None:
                    continue
                raw_password = (
                    (admin_seed_pwd or DEFAULT_DEMO_PASSWORD)
                    if item["username"] == "admin"
                    else DEFAULT_DEMO_PASSWORD
                )
                pw_hash = hash_password(raw_password)
                cur.execute(
                    """
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'users' AND column_name = 'data_scope'
                    LIMIT 1
                    """
                )
                has_data_scope = cur.fetchone() is not None
                if has_data_scope:
                    data_scope_json = json.dumps(
                        {
                            "scope_type": "all",
                            "tenant_ids": item["allowed_tenants"],
                            "warehouse_ids": [],
                            "seller_ids": [],
                        },
                        ensure_ascii=False,
                    )
                    cur.execute(
                        """
                        INSERT INTO users (username, display_name, password_hash, role, is_active, allowed_tenants, data_scope)
                        VALUES (%s, %s, %s, %s, TRUE, %s::jsonb, %s::jsonb)
                        ON CONFLICT (username) DO NOTHING
                        RETURNING username
                        """,
                        (
                            item["username"],
                            item["display_name"],
                            pw_hash,
                            item["role"],
                            json.dumps(item["allowed_tenants"], ensure_ascii=False),
                            data_scope_json,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO users (username, display_name, password_hash, role, is_active, allowed_tenants)
                        VALUES (%s, %s, %s, %s, TRUE, %s::jsonb)
                        ON CONFLICT (username) DO NOTHING
                        RETURNING username
                        """,
                        (
                            item["username"],
                            item["display_name"],
                            pw_hash,
                            item["role"],
                            json.dumps(item["allowed_tenants"], ensure_ascii=False),
                        ),
                    )
                if cur.fetchone() is not None:
                    created_users.append(item["username"])
        else:
            logger.info("DEMO_SEED_ENABLED=false，已跳过默认演示数据源与演示账号写入。")

        # 3. 跨机平滑升级：若配置了 ADMIN_SEED_PASSWORD 且存量 admin 仍为默认弱口令，则幂等升级并吊销旧会话
        if admin_seed_pwd:
            cur.execute(
                "SELECT id, password_hash FROM users WHERE username = %s LIMIT 1",
                ("admin",),
            )
            existing_admin = cur.fetchone()
            if existing_admin is not None:
                existing_hash = str(existing_admin.get("password_hash") or "")
                if (
                    not verify_password(admin_seed_pwd, existing_hash)
                    and verify_password(DEFAULT_DEMO_PASSWORD, existing_hash)
                ):
                    cur.execute(
                        """
                        UPDATE users
                        SET password_hash = %s,
                            token_version = token_version + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (hash_password(admin_seed_pwd), int(existing_admin["id"])),
                    )
                    logger.info("已根据 ADMIN_SEED_PASSWORD 平滑更新 admin 密码并递增 token_version。")

    conn.commit()
    return {
        "default_workspace_id": int(default_ws["id"]) if default_ws is not None else ws_id,
        "seeded_users": created_users,
        "demo_seed_enabled": bool(settings.demo_seed_enabled),
    }


def ensure_default_seed_data() -> dict[str, Any]:
    """独立触发幂等种子写入（同样受迁移咨询锁保护）。"""
    with db._get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_ADVISORY_LOCK_KEY,))
        conn.commit()
        try:
            return _seed_on_connection(conn)
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_ADVISORY_LOCK_KEY,))
                conn.commit()
            except Exception:
                pass


def run_pending_migrations(migrations_dir: Path | None = None) -> dict[str, Any]:
    """在 PostgreSQL 咨询锁保护下按版本号顺序幂等执行 SQL 迁移，并补齐默认种子数据。"""
    target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    if not target_dir.is_dir():
        raise RuntimeError(
            f"数据库迁移目录不存在，已拒绝静默跳过: {target_dir}"
        )
    sql_files = sorted(p for p in target_dir.glob("*.sql") if p.is_file())
    if not sql_files:
        raise RuntimeError(
            f"数据库迁移目录下未发现任何 .sql 文件，已拒绝静默跳过: {target_dir}"
        )

    applied: list[str] = []
    skipped: list[str] = []

    with db._get_pool().connection() as conn:
        # 会话级互斥锁：阻塞其他并发启动的进程直到当前迁移+种子全部完成
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_ADVISORY_LOCK_KEY,))
        conn.commit()

        try:
            _ensure_migrations_table(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT version FROM schema_migrations")
                applied_versions = {str(row["version"]) for row in cur.fetchall()}
            conn.commit()

            for sql_path in sql_files:
                version = sql_path.stem
                if version in applied_versions:
                    skipped.append(version)
                    continue

                sql_text = sql_path.read_text(encoding="utf-8")
                description = _extract_sql_description(sql_path, sql_text)
                try:
                    conn.execute(sql_text)
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO schema_migrations (version, description)
                            VALUES (%s, %s)
                            ON CONFLICT (version) DO NOTHING
                            """,
                            (version, description),
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

                applied.append(version)
                logger.info("已应用数据库迁移 [%s]: %s", version, description)

            seed_result = _seed_on_connection(conn)
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_ADVISORY_LOCK_KEY,))
                conn.commit()
            except Exception:
                pass

    return {
        "ok": True,
        "migrations_dir": str(target_dir),
        "applied_migrations": applied,
        "skipped_migrations": skipped,
        **seed_result,
    }


def main() -> None:
    """命令行入口：python -m wms_agent.migrations"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    try:
        summary = run_pending_migrations()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
