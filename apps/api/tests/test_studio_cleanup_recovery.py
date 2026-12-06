"""Cleanup failures must not destroy files referenced by committed metadata."""

from datetime import timedelta
from threading import Event, Thread
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import Base
from app.domain.models import AudioAsset, StemJob, User, utc_now
from app.services import audio_studio, studio_retention


@pytest.fixture
def stored_job(tmp_path, monkeypatch):
    monkeypatch.setattr(audio_studio, "storage_root", lambda: tmp_path)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        user = User(display_name="Cleanup test")
        db.add(user)
        db.flush()
        asset_id, job_id = uuid4(), uuid4()
        source_key = f"assets/{asset_id}/original/source.wav"
        asset = AudioAsset(
            id=asset_id, user_id=user.id, original_filename="source.wav", media_type="audio/wav",
            size_bytes=6, sample_rate=44100, channels=2, storage_key=source_key, sha256="a" * 64,
            metadata_json={"retain_files": False}, updated_at=utc_now() - timedelta(days=2),
        )
        job = StemJob(
            id=job_id, user_id=user.id, audio_asset_id=asset_id, status="SUCCEEDED", stage="DONE",
            fingerprint="a" * 64, model_name="htdemucs", configuration={"retain_files": False},
            completed_at=utc_now() - timedelta(days=2),
        )
        db.add_all([asset, job])
        db.commit()
        source = tmp_path / source_key
        output = tmp_path / f"jobs/{job_id}/stems/vocals.flac"
        for file in (source, output):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"retain")
        yield db, user.id, job_id, asset_id, source, output, tmp_path
    engine.dispose()


def test_failed_commit_preserves_files_and_recovery_discards_intent(stored_job, monkeypatch):
    db, user_id, job_id, asset_id, source, output, root = stored_job
    commit = db.commit

    def unavailable():
        raise SQLAlchemyError("commit unavailable")

    monkeypatch.setattr(db, "commit", unavailable)
    with pytest.raises(SQLAlchemyError):
        studio_retention.delete_job(db, user_id, job_id)
    assert source.read_bytes() == output.read_bytes() == b"retain"
    assert list((root / ".cleanup").glob("*.json"))
    db.rollback()
    monkeypatch.setattr(db, "commit", commit)
    studio_retention.recover_pending_cleanup(db)
    assert db.get(StemJob, job_id) is not None
    assert db.get(AudioAsset, asset_id) is not None
    assert source.exists() and output.exists()
    assert not list((root / ".cleanup").glob("*.json"))


def test_restart_completes_committed_deletion_after_interruption(stored_job, monkeypatch):
    db, user_id, job_id, asset_id, source, output, root = stored_job
    finish = studio_retention._finish_cleanup

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(studio_retention, "_finish_cleanup", interrupted)
    with pytest.raises(KeyboardInterrupt):
        studio_retention.delete_job(db, user_id, job_id)
    assert db.get(StemJob, job_id) is None
    assert db.get(AudioAsset, asset_id) is None
    assert source.exists() and output.exists()
    monkeypatch.setattr(studio_retention, "_finish_cleanup", finish)
    studio_retention.recover_pending_cleanup(db)
    studio_retention.recover_pending_cleanup(db)
    assert not source.exists() and not output.exists()
    assert not list((root / ".cleanup").glob("*.json"))


def test_partial_disk_failure_retries_after_successful_metadata_deletion(stored_job, monkeypatch):
    db, user_id, job_id, asset_id, source, output, root = stored_job
    remove = studio_retention.shutil.rmtree

    def locked_source(path):
        if path == source.parent.parent:
            raise PermissionError("source is temporarily in use")
        remove(path)

    monkeypatch.setattr(studio_retention.shutil, "rmtree", locked_source)
    assert studio_retention.delete_job(db, user_id, job_id)
    assert db.get(StemJob, job_id) is None and db.get(AudioAsset, asset_id) is None
    assert source.exists() and not output.exists()
    assert list((root / ".cleanup").glob("*.json"))
    monkeypatch.setattr(studio_retention.shutil, "rmtree", remove)
    studio_retention.cleanup_expired(db)
    assert not source.exists()
    assert not list((root / ".cleanup").glob("*.json"))


def test_recovery_preserves_source_shared_with_another_job(stored_job, monkeypatch):
    db, user_id, job_id, asset_id, source, output, _root = stored_job
    shared = StemJob(
        user_id=user_id, audio_asset_id=asset_id, status="QUEUED", stage="QUEUED",
        fingerprint="b" * 64, model_name="htdemucs", configuration={},
    )
    db.add(shared)
    db.commit()
    finish = studio_retention._finish_cleanup
    monkeypatch.setattr(studio_retention, "_finish_cleanup", lambda *_args: None)
    studio_retention.delete_job(db, user_id, job_id)
    monkeypatch.setattr(studio_retention, "_finish_cleanup", finish)
    studio_retention.recover_pending_cleanup(db)
    assert not output.exists()
    assert source.exists()
    assert db.get(AudioAsset, asset_id) is not None
    assert db.get(StemJob, shared.id) is not None


def test_abandoned_upload_cleanup_is_recoverable(stored_job, monkeypatch):
    db, _user_id, job_id, asset_id, source, _output, root = stored_job
    db.delete(db.get(StemJob, job_id))
    db.commit()
    remove = studio_retention.shutil.rmtree

    def unavailable(_path):
        raise PermissionError("temporarily unavailable")

    monkeypatch.setattr(studio_retention.shutil, "rmtree", unavailable)
    studio_retention.cleanup_expired(db)
    assert db.get(AudioAsset, asset_id) is None
    assert source.exists() and list((root / ".cleanup").glob("*.json"))
    monkeypatch.setattr(studio_retention.shutil, "rmtree", remove)
    studio_retention.cleanup_expired(db)
    assert not source.exists()


def test_cleanup_lock_serializes_replay_until_writer_releases_it(stored_job):
    attempted, acquired = Event(), Event()

    def replay():
        attempted.set()
        with studio_retention._cleanup_lock():
            acquired.set()

    with studio_retention._cleanup_lock():
        thread = Thread(target=replay)
        thread.start()
        assert attempted.wait(timeout=2)
        assert not acquired.wait(timeout=0.1)
    thread.join(timeout=2)
    assert acquired.is_set() and not thread.is_alive()
