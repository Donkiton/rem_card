from contextlib import contextmanager
from pathlib import Path

import pytest

from rem_card.data.settings.settings_db import SettingsDatabase
from rem_card.services.settings import startup_cache
from rem_card.services.settings.settings_service import SettingsService


@pytest.fixture
def settings_source(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.delenv("REMCARD_UI_ROLE", raising=False)
    monkeypatch.setattr(startup_cache, "_active_cache", None)
    root = tmp_path / "shared"
    db = SettingsDatabase(baza_dir=str(root))
    assert Path(db.db_path).is_relative_to(root)
    db.ensure_ready()
    settings = SettingsService(db)
    settings._ready = True
    settings.set_app_setting("shared", "display_settings", {"compact": True})
    settings.set_app_setting("doctor", "print_config", {"mode": "fixture"}, catalog_key="print_settings")
    settings.save_prescription_item("drugs", "fixture", {"latin": "fixture"})
    settings.save_prescription_item("templates", "fixture", {"name": "fixture"})
    return root, db, settings


def test_reopen_reads_only_versions_when_unchanged(settings_source, monkeypatch):
    root, db, _ = settings_source
    first = startup_cache.activate_startup_settings_cache(str(root))
    assert first.refresh()
    saved_time = first.local_path.stat().st_mtime_ns
    original = SettingsDatabase.read_connection
    trace = []

    @contextmanager
    def traced(database):
        with original(database) as conn:
            conn.set_trace_callback(trace.append)
            yield conn

    monkeypatch.setattr(SettingsDatabase, "read_connection", traced)
    restored = startup_cache.activate_startup_settings_cache(str(root))
    service = SettingsService(db)
    assert service.get_app_setting("shared", "display_settings") == {"compact": True}
    assert service.cached_prescription_datasets()[1]["drugs"]["fixture"]["latin"] == "fixture"
    assert not trace
    assert restored.refresh()
    statements = [sql for sql in trace if sql.lstrip().startswith("SELECT")]
    assert len(statements) == 1
    assert "FROM settings_catalog_versions" in statements[0]
    assert restored.local_path.stat().st_mtime_ns == saved_time


def test_only_changed_group_is_fetched_and_runtime_uses_latest_value(settings_source, monkeypatch):
    root, db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    original_drugs = cache.snapshot("drug_catalog")
    author.set_app_setting("doctor", "print_config", {"mode": "updated"}, catalog_key="print_settings")
    assert author.get_app_setting("doctor", "print_config") == {"mode": "updated"}
    original = SettingsDatabase.read_connection
    trace = []

    @contextmanager
    def traced(database):
        with original(database) as conn:
            conn.set_trace_callback(trace.append)
            yield conn

    monkeypatch.setattr(SettingsDatabase, "read_connection", traced)
    assert cache.refresh()
    assert cache.snapshot("drug_catalog") == original_drugs
    statements = [sql for sql in trace if sql.lstrip().startswith("SELECT")]
    assert len(statements) == 2
    assert "app_settings WHERE key IN ('print_config')" in statements[1]
    reader = SettingsService(db)
    assert reader.get_app_setting("doctor", "print_config") == {"mode": "updated"}
    assert reader.get_app_setting("nurse", "print_config", default={}) == {}
    assert len(trace) == 3  # BEGIN and two SELECTs


def test_offline_keeps_only_the_selected_source(settings_source, monkeypatch):
    root, db, _ = settings_source
    assert startup_cache.activate_startup_settings_cache(str(root)).refresh()

    @contextmanager
    def offline(_):
        raise OSError("test share unavailable")
        yield

    monkeypatch.setattr(SettingsDatabase, "read_connection", offline)
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert not cache.refresh()
    assert cache.status == "unverified"
    cached = SettingsService(db)
    assert cached.cached_prescription_datasets()[1]["templates"]["fixture"]["name"] == "fixture"
    assert cached.get_app_setting("shared", "display_settings") == {"compact": True}
    other = startup_cache.activate_startup_settings_cache(str(root.parent / "other"))
    assert cache.local_path != other.local_path
    assert startup_cache.startup_settings_cache_for(db.db_path) is None
    assert other.prescription_snapshots() == (None, None)


def test_settings_monitor_refreshes_and_discards_local_override(settings_source):
    root, db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    initial_change_id = author.latest_change_id()
    author.set_app_setting("doctor", "print_config", {"mode": "local"}, catalog_key="print_settings")
    peer = SettingsService(db)
    peer.use_startup_cache = False
    peer._ready = True
    peer.set_app_setting("doctor", "print_config", {"mode": "peer"}, catalog_key="print_settings")
    changes = author.fetch_changes_since(initial_change_id, refresh_app_settings=True)
    assert len(changes) == 2
    assert author.get_app_setting("doctor", "print_config") == {"mode": "peer"}



def test_failed_update_keeps_version_and_value_together(settings_source, monkeypatch):
    from rem_card.services.settings import settings_service

    root, db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    previous = cache.snapshot("print_settings")
    author.set_app_setting("doctor", "print_config", {"mode": "updated"}, catalog_key="print_settings")
    original = settings_service.read_startup_settings_group

    def broken(conn, group):
        if group == "print_settings":
            raise OSError("test read interrupted")
        return original(conn, group)

    with monkeypatch.context() as patch:
        patch.setattr(settings_service, "read_startup_settings_group", broken)
        assert not cache.refresh()
    assert cache.snapshot("print_settings") == previous
    assert settings_service.SettingsService(db).get_app_setting("doctor", "print_config") == {"mode": "fixture"}
    assert cache.refresh()
    restarted = startup_cache.activate_startup_settings_cache(str(root))
    assert restarted.snapshot("print_settings")[0] != previous[0]
    assert settings_service.SettingsService(db).get_app_setting("doctor", "print_config") == {"mode": "updated"}


def test_damaged_local_storage_is_rebuilt_from_the_selected_source(settings_source):
    root, db, _ = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    cache.local_path.write_bytes(b"damaged local cache")
    restarted = startup_cache.activate_startup_settings_cache(str(root))
    assert restarted.prescription_snapshots() == (None, None)
    assert restarted.refresh()
    assert restarted.prescription_snapshots() == cache.prescription_snapshots()
    assert SettingsService(db).get_app_setting("shared", "display_settings") == {"compact": True}



def test_local_storage_error_keeps_settings_monitor_usable(settings_source, monkeypatch):
    root, db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    change_id = author.latest_change_id()

    def cannot_save(_path):
        raise OSError("test local disk unavailable")

    monkeypatch.setattr(cache, '_refresh_file', cannot_save)
    author.set_app_setting("doctor", "print_config", {"mode": "updated"}, catalog_key="print_settings")
    changes = author.fetch_changes_since(change_id, refresh_app_settings=True)
    assert len(changes) == 1
    assert not cache.local_path.exists()
    assert SettingsService(db).get_app_setting("doctor", "print_config") == {"mode": "updated"}



def test_cold_managed_settings_do_not_read_shared_database_from_getters(settings_source, monkeypatch):
    root, db, _ = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.status == "pending"
    service = SettingsService(db)

    def unexpected():
        pytest.fail("A managed getter entered the shared settings database")

    with monkeypatch.context() as patch:
        patch.setattr(service, "ensure_ready", unexpected)
        assert service.get_app_setting("shared", "display_settings", default={}) == {}
        assert not service.list_lab_templates()
        assert not service.list_diet_templates()
    assert cache.refresh()
    assert service.get_app_setting("shared", "display_settings") == {"compact": True}


def test_pending_cache_refresh_preserves_committed_local_setting(settings_source, monkeypatch):
    root, db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    change_id = author.latest_change_id()
    author.set_app_setting("doctor", "print_config", {"mode": "local"}, catalog_key="print_settings")
    with monkeypatch.context() as patch:
        patch.setattr(cache, "refresh_if_changed", lambda *_args, **_kwargs: False)
        assert author.fetch_changes_since(change_id, refresh_app_settings=True)
        assert author.get_app_setting("doctor", "print_config") == {"mode": "local"}
    assert cache.refresh()
    assert SettingsService(db).get_app_setting("doctor", "print_config") == {"mode": "local"}


def test_editing_prescription_catalog_republishes_managed_cache(settings_source, monkeypatch):
    from rem_card.services import prescription_engine

    root, _db, author = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    monkeypatch.setattr(prescription_engine, "get_settings_service", lambda: author)
    engine = prescription_engine.PrescriptionEngine()
    original = engine.managed_catalog_revision()
    engine.save_custom_drug("new", {"latin": "new"})
    assert engine.ensure_catalog_ready()
    assert engine.managed_catalog_revision() != original
    assert "new" in engine.drugs
    assert "new" in cache.snapshot("drug_catalog")[1]["drugs"]


def test_valid_sqlite_with_damaged_catalog_payload_refetches_only_that_group(settings_source):
    import sqlite3
    from contextlib import closing

    root, db, _ = settings_source
    cache = startup_cache.activate_startup_settings_cache(str(root))
    assert cache.refresh()
    with closing(sqlite3.connect(cache.local_path)) as local, local:
        local.execute("UPDATE snapshots SET payload = ? WHERE group_key = 'diet_templates'", ('{"rows":[{}]}',))
    restored = startup_cache.activate_startup_settings_cache(str(root))
    assert restored.snapshot("diet_templates") is None
    assert restored.snapshot("drug_catalog") == cache.snapshot("drug_catalog")
    assert SettingsService(db).list_diet_templates() == []
    assert restored.refresh()
    assert restored.snapshot("diet_templates") == cache.snapshot("diet_templates")


@pytest.mark.parametrize("cancelled", [False, True])
def test_role_settings_read_keeps_qt_responsive_and_publishes_only_after_success(settings_source, monkeypatch, cancelled):
    import threading
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from rem_card.app.startup_check_worker import StartupCheckAborted, startup_check_runner
    from rem_card.ui.shared.startup_check import role_startup_check_runner

    app = QApplication.instance() or QApplication([])
    _, db, service = settings_source
    service.invalidate_cache()
    gui = threading.get_ident()
    cancel, ticked = threading.Event(), threading.Event()
    reads = []
    original = db.read_connection

    @contextmanager
    def read():
        reads.append(threading.get_ident())
        assert ticked.wait(2)
        with original() as conn:
            yield conn

    def tick():
        assert threading.get_ident() == gui
        if cancelled:
            cancel.set()
        ticked.set()

    monkeypatch.setattr(db, "read_connection", read)
    QTimer.singleShot(0, app, tick)
    with startup_check_runner(role_startup_check_runner(cancel, lambda *_: None)):
        if cancelled:
            with pytest.raises(StartupCheckAborted):
                service._prime_app_setting_cache()
            assert not service._app_setting_cache_complete
        else:
            service._prime_app_setting_cache()
            assert service.get_app_setting("shared", "display_settings") == {"compact": True}
            assert service.get_app_setting("institution", "identity", default={}) == {}
    assert len(reads) == 1 and reads[0] != gui
