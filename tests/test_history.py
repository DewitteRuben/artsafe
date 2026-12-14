import json
import logging
import os
import time
from threading import Thread

import pytest
from PIL import Image

from artsafe.config import Config
from artsafe.engine import Engine
from artsafe.vault import Vault, VersionUnavailable

DAY = 86400
GB = 1024**3


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    cfg = Config(vault_dir=str(tmp_path / "vault"), watched_folders=[str(tmp_path)],
                 max_vault_gb=1 / GB, include_images=True)
    v = Vault(cfg)
    yield v
    v.close()


def save(v, name, color, days=0, kind="file"):
    path = v.root.parent / name
    Image.new("RGB", (20, 20), color).save(path)
    t = time.time() - days * DAY
    os.utime(path, (t, t))
    row = v.backup_file(path, kind=kind)
    with v.db:
        v.db.execute("UPDATE versions SET backed_up_at=? WHERE id=?", (t, row.id))
    return v.get_version(row.id)


@pytest.mark.parametrize("used,expected", [(56, 57), (57, 0), (100, 0)])
def test_upgrade_only_retires_exhausted_limit_once(vault, used, expected):
    path = Config.path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"max_vault_gb": 57, "vault_dir": str(vault.root),
                                "keep_all_days": 11, "auto_update": False}))
    cfg = Config.load()
    assert cfg.review_legacy_limit(used * GB) == (expected == 0)
    loaded = Config.load()
    assert loaded.max_vault_gb == expected
    assert loaded.retired_limit_gb == (0 if expected else 57)
    assert loaded.keep_all_days == 11 and not loaded.auto_update
    loaded.max_vault_gb = 25
    loaded.save()
    cfg = Config.load()
    assert not cfg.review_legacy_limit(100 * GB)
    assert cfg.max_vault_gb == 25


def test_overwriting_old_art_starts_a_new_recovery_window(vault, caplog):
    caplog.set_level(logging.INFO, logger="artsafe.vault")
    old = save(vault, "drawing.png", "red", 200)
    recent = save(vault, "drawing.png", "blue", 1)
    latest = save(vault, "drawing.png", "green")
    assert vault.prune() == 0
    assert vault.limit_reached()
    copy = vault.save_copy(old, vault.root.parent / "recovered.png")
    with Image.open(copy) as im:
        assert im.getpixel((0, 0)) == (255, 0, 0)
    assert vault.prune(time.time() + 8 * DAY) == 2
    assert vault.list_versions(old.file_id) == [latest]
    assert any(f"version {old.id} of {old.path}" in m and "history expired" in m for m in caplog.messages)
    assert any(f"version {recent.id} of {old.path}" in m and "size limit" in m for m in caplog.messages)


def test_size_limit_never_removes_history_that_costs_nothing(vault):
    shared = save(vault, "a.png", "red", 20)
    save(vault, "a.png", "blue", 12)
    save(vault, "b.png", "red", 10)
    save(vault, "snapshot.png", "white", 2, "autosave")
    save(vault, "snapshot.png", "black", 1, "autosave")
    assert vault.prune() == 0
    assert vault.get_version(shared.id) == shared
    assert len(vault.list_autosaves()) == 2


def test_stale_dialog_cannot_write_after_id_is_reused(vault):
    old = save(vault, "first.png", "red", 30, "autosave")
    assert vault.prune() == 1
    dest = vault.root.parent / "existing.png"
    dest.write_bytes(b"untouched")
    with pytest.raises(VersionUnavailable):
        vault.save_copy(old, dest)
    new = save(vault, "different.png", "blue")
    assert new.id == old.id
    with pytest.raises(VersionUnavailable):
        vault.restore(old, dest)
    assert dest.read_bytes() == b"untouched"


def test_cleanup_refreshes_open_window_and_warns(vault, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from artsafe.gui import QApplication, Bridge, MainWindow, _Mover

    app = QApplication.instance() or QApplication([])
    bridge = Bridge()
    engine = Engine(vault.cfg, vault, on_cleanup=bridge.cleaned_up.emit)
    save(vault, "a.png", "red", 20)
    save(vault, "a.png", "blue", 10)
    vault.cfg.max_vault_gb = 57
    with vault.db:
        vault.db.execute("UPDATE versions SET size=?", (58 * GB,))
    win = MainWindow(vault.cfg, vault, engine, bridge)
    try:
        page = win.files_page
        assert page.versions.count() == 2
        assert "target reached" in win.status.text()
        assert not win.settings_page.limit_warning.isHidden()
        worker = Thread(target=engine._cleanup)
        worker.start()
        worker.join()
        app.processEvents()
        assert page.versions.count() == 1
        assert page._selected_version() is None
        assert not page.restore_btn.isEnabled() and not page.copy_btn.isEnabled()
        win.go_settings()
        win.settings_page.max_gb.setValue(0)
        assert not vault.limit_reached()
        assert win.settings_page.limit_warning.isHidden()
        assert "target reached" not in win.status.text()
        mover = _Mover()
        received = []
        mover.progress.connect(lambda done, total: received.append((done, total)))
        mover.progress.emit(4 * GB, 57 * GB)
        assert received == [(4 * GB, 57 * GB)]
    finally:
        win.deleteLater()
        app.processEvents()
