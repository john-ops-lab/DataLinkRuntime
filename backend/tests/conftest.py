"""Shared test fixtures: dedicated PostgreSQL test database and API client.

M1 backend tests run against real PostgreSQL (never SQLite) so JSONB, FK and
migration behavior is exercised for real. The suite provisions a dedicated
``dlr_test`` database, applies the actual Alembic migration chain and resets
table contents between tests.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from dlr.common.config import settings
from dlr.control import db
from dlr.control.app import create_app
from dlr.control.services import events as events_service

pytest_plugins = ["ai_sdk_fixtures"]

TEST_DATABASE = os.environ.get("DLR_TEST_DATABASE", "dlr_test")

# M2: fixed test tokens. conftest configures them on the settings singleton
# so every protected endpoint is exercised with real authentication in place.
ADMIN_TOKEN = "test-admin-token"
WORKER_TOKEN = "test-worker-token"

# M3.2: a test Master Key keeps the Secret Store available by default;
# individual tests monkeypatch it to None to exercise the 503 contract.
TEST_MASTER_KEY = "test-master-key"

settings.admin_token = ADMIN_TOKEN
settings.worker_token = WORKER_TOKEN
settings.master_key = TEST_MASTER_KEY


@pytest.fixture(scope="session")
def test_ingress_storage_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("ingress-storage")


@pytest.fixture
def deterministic_capacity_space(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide isolated ample storage for tests unrelated to disk behavior."""
    from dlr.control.services import ingress_capacity

    monkeypatch.setattr(ingress_capacity, "_storage_free_bytes", lambda: 64 * 1024**3)
    monkeypatch.setattr(ingress_capacity, "_disk_guard", ingress_capacity.DiskCapacityGuard())


@pytest.fixture(autouse=True)
def configure_test_ingress_storage(
    monkeypatch: pytest.MonkeyPatch, test_ingress_storage_root: Path
) -> None:
    # Host tests have no Compose PGDATA mount. Supply an explicit test anchor,
    # while preserving intentional private-runner/deployment overrides. Tests
    # may still replace the setting or disk_usage for their own failure cases.
    if "DLR_INGRESS_STORAGE_ROOT" not in os.environ:
        monkeypatch.setattr(settings, "ingress_storage_root", str(test_ingress_storage_root))


def _base_url() -> URL:
    """Configured database URL without the database name component."""
    return make_url(settings.database_url).set(database=None)


def _maintenance_engine() -> Engine:
    return create_engine(_base_url().set(database="postgres"), isolation_level="AUTOCOMMIT")


@pytest.fixture(scope="session")
def test_engine() -> Iterator[Engine]:
    """Provision the test database and apply real migrations once per run."""
    test_url = _base_url().set(database=TEST_DATABASE)

    maintenance = _maintenance_engine()
    with maintenance.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DATABASE} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {TEST_DATABASE}"))
    maintenance.dispose()

    alembic_config = Config()
    alembic_config.set_main_option("script_location", "alembic")
    alembic_config.set_main_option("sqlalchemy.url", test_url.render_as_string(hide_password=False))
    # env.py lets DATABASE_URL override the migration target; keep the
    # migration pointed at the test database during this run.
    saved_database_url = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(alembic_config, "head")
    finally:
        if saved_database_url is not None:
            os.environ["DATABASE_URL"] = saved_database_url

    engine = create_engine(test_url)
    yield engine
    engine.dispose()

    maintenance = _maintenance_engine()
    with maintenance.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DATABASE} WITH (FORCE)"))
    maintenance.dispose()


def _truncate(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE control_image_transitions, "
                "control_storage_bindings, control_storage_maintenance, "
                "control_storage_observations, control_attachment_retirements, "
                "control_attachment_jobs, control_attachment_objects, control_attachment_scopes, "
                "control_ha_capacity, control_process_instances, control_cluster_authority, "
                "worker_pool_audit, worker_pool_members, worker_pool_revisions, "
                "worker_pools, worker_environment_classes, "
                "ingress_capacity_configurations, ingress_capacity_audits, "
                "adapter_batches, subscription_quotas, user_templates, "
                "builtin_packages, "
                "builtin_package_uploads, "
                "builtin_package_settings, adapters, adapter_versions, adapter_schedules, "
                "adapter_input_configs, adapter_webhooks, "
                "adapter_input_artifact_bindings, managed_input_artifacts, "
                "managed_input_upload_reservations, artifact_deletion_jobs, "
                "managed_input_capacity, managed_input_settings, "
                "worker_cache_management_children, worker_cache_snapshot_items, "
                "worker_cache_snapshots, "
                "worker_cache_management_operations, workers, worker_cache_operations, "
                "worker_cache_guards, claim_operations_v4, executions, "
                "execution_input_artifact_leases, "
                "execution_credential_binding_snapshots, "
                "execution_outbox, execution_attempts, adapter_execution_slots, "
                "worker_capacities, worker_resource_reservations, worker_placement_cutover, "
                "worker_capacity_verifiers, "
                "runtime_reconciliation_cursors, "
                "schedule_dispatch_outcomes, execution_infrastructure_incidents, "
                "execution_incident_dispositions, "
                "execution_artifact_holds, "
                "rabbitmq_runtime_capabilities, "
                "global_execution_admission, "
                "adapter_permissions, worker_cleanup_requests, "
                "knowledge_source_settings, credentials, adapter_credential_bindings, "
                "package_sources, ai_custom_providers, ai_model_settings, "
                "system_settings, user_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )
        conn.execute(text("INSERT INTO system_settings (id, locale) VALUES (1, 'zh-CN')"))
        conn.execute(
            text("""
            INSERT INTO control_storage_maintenance (purpose)
            VALUES ('managed_files'), ('builtin_packages'), ('ai_attachments')
        """)
        )
        conn.execute(text("INSERT INTO worker_placement_cutover (id, mode) VALUES (1, 'fixed')"))
        conn.execute(
            text(
                "INSERT INTO runtime_reconciliation_cursors (name) "
                "VALUES ('worker_placement'), ('worker_placement_expiration'), "
                "('schedule_due'), ('fixed_retry_due'), ('reserved_retry_due'), "
                "('subscription_dispatch'), ('subscription_completion'), ('rabbitmq_topology'), "
                "('admission_adapter'), ('admission_execution'), ('execution_retention'), "
                "('subscription_quota'), ('subscription_global_quota')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO runtime_reconciliation_cursors (name, after_id, upper_id) "
                "VALUES ('expired_attempts', 0, 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO managed_input_settings ("
                "id, default_retention_seconds, max_file_bytes, platform_quota_bytes, "
                "adapter_quota_bytes, allow_manual_delete, max_custom_retention_seconds, "
                "min_free_space_bytes, staged_ttl_seconds"
                ") VALUES (1, 86400, 104857600, 10737418240, 1073741824, true, 2592000, "
                "1073741824, 3600)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO managed_input_capacity (id, actual_bytes, reserved_bytes) "
                "VALUES (1, 0, 0)"
            )
        )


@pytest.fixture(scope="session")
def session_factory(test_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=test_engine, expire_on_commit=False)


@contextmanager
def api_client_for_database(
    engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """API client wired to the test database via dependency override.

    Requests carry the admin bearer token by default, so the M1 suite keeps
    working with M2 authentication in place; worker endpoints are called
    with an explicit Worker token header in their own tests.
    """
    _truncate(engine)

    def override_get_session() -> Iterator[Session]:
        session = factory()
        try:
            yield session
        finally:
            session.close()

    # M3: the SSE event stream owns its own session (the response outlives
    # the request handler), and the stream's 404 pre-check opens its own
    # short-lived session; neither can go through the dependency override,
    # so point both session factories at the test database.
    monkeypatch.setattr(events_service, "SessionLocal", factory)
    monkeypatch.setattr(db, "SessionLocal", factory)

    app = create_app()
    app.dependency_overrides[db.get_session] = override_get_session
    try:
        yield TestClient(app, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    finally:
        app.dependency_overrides.clear()
        _truncate(engine)


@pytest.fixture()
def api_client(
    test_engine: Engine,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    with api_client_for_database(test_engine, session_factory, monkeypatch) as client:
        yield client
