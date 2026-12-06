"""Opt-in temporary Studio storage; legacy jobs and uploads remain saved."""

import json
import logging
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.models import AudioAsset, StemArtifact, StemJob, StudioTrackJob, utc_now
from app.services.audio_studio import StudioError, resolve_storage_key, user_job

logger = logging.getLogger(__name__)
TEMPORARY_LIFETIME = timedelta(hours=24)
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}


def retains_files(job: StemJob) -> bool:
    return job.configuration.get("retain_files") is not False


def expires_at(job: StemJob) -> datetime | None:
    if retains_files(job) or job.status not in TERMINAL or job.completed_at is None:
        return None
    anchor = job.completed_at.replace(tzinfo=UTC)
    requested = job.configuration.get("last_requested_at")
    if requested:
        anchor = max(anchor, datetime.fromisoformat(requested).replace(tzinfo=UTC))
    return anchor + TEMPORARY_LIFETIME


@contextmanager
def _cleanup_lock() -> Iterator[Path]:
    """Serialize journal publication/commit/replay across API and worker processes."""
    root = resolve_storage_key(".cleanup/pending", must_exist=False).parent
    root.mkdir(parents=True, exist_ok=True)
    with resolve_storage_key(".cleanup/lock", must_exist=False).open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield root
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _source_target(asset: AudioAsset) -> dict[str, str]:
    # Repaired uploads may live under a different UUID, so use the stored key.
    resolve_storage_key(asset.storage_key, must_exist=False)
    parts = asset.storage_key.split("/")
    if len(parts) != 4 or parts[0] != "assets" or parts[2] != "original":
        raise StudioError(500, "STORAGE_KEY_INVALID", "Stored audio location is invalid.")
    UUID(parts[1])
    return {"kind": "asset", "id": str(asset.id), "directory": "/".join(parts[:2])}


def _finish_cleanup(db: Session, journal: Path) -> None:
    targets = json.loads(journal.read_text(encoding="utf-8"))
    for target in targets:
        identifier = UUID(target["id"])
        directory = target["directory"]
        if target["kind"] == "job" and directory == f"jobs/{identifier}":
            referenced = db.scalar(select(StemJob.id).where(StemJob.id == identifier))
        elif target["kind"] == "asset":
            parts = directory.split("/")
            if len(parts) != 2 or parts[0] != "assets":
                raise ValueError("Invalid cleanup source")
            UUID(parts[1])
            referenced = db.scalar(select(AudioAsset.id).where(
                (AudioAsset.id == identifier) | AudioAsset.storage_key.startswith(directory + "/"),
            ).limit(1))
        else:
            raise ValueError("Invalid cleanup target")
        if referenced is None:
            path = resolve_storage_key(directory + "/.cleanup", must_exist=False).parent
            if path.exists():
                shutil.rmtree(path)
    # Existing rows mean the original transaction rolled back; keep those files.
    journal.unlink()


def _commit_cleanup(db: Session, root: Path, targets: list[dict[str, str]]) -> None:
    journal = root / f"{uuid4()}.json"
    # Publish a complete intent before commit. Replay checks committed rows, so
    # interruption on either side of commit never loses a referenced file.
    temporary = journal.with_suffix(".tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        json.dump(targets, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(journal)
    db.commit()
    try:
        _finish_cleanup(db, journal)
    except (OSError, StudioError, SQLAlchemyError):
        db.rollback()
        logger.warning("Studio files await cleanup: %s", journal.name)


def recover_pending_cleanup(db: Session) -> None:
    with _cleanup_lock() as root:
        for journal in root.glob("*.json"):
            try:
                _finish_cleanup(db, journal)
            except (OSError, StudioError, ValueError, KeyError, TypeError):
                logger.warning("Studio cleanup will retry: %s", journal.name)
        # An interrupted journal write never reached database commit.
        for temporary in root.glob("*.tmp"):
            temporary.unlink(missing_ok=True)
    db.commit()


def delete_job(
    db: Session, user_id: UUID, job_id: UUID, *, expired_before: datetime | None = None,
) -> bool:
    with _cleanup_lock() as root:
        try:
            return _delete_job(db, user_id, job_id, root, expired_before=expired_before)
        except BaseException:
            # Finish rollback before allowing another process to replay intent.
            db.rollback()
            raise


def _delete_job(
    db: Session, user_id: UUID, job_id: UUID, root: Path, *, expired_before: datetime | None,
) -> bool:
    job = user_job(db, user_id, job_id)
    asset_id = job.audio_asset_id
    db.execute(update(AudioAsset).where(AudioAsset.id == asset_id)
               .values(size_bytes=AudioAsset.size_bytes, updated_at=AudioAsset.updated_at))
    # Refresh after taking the source lock: another request may have retried it.
    job = db.scalar(select(StemJob).where(StemJob.id == job_id, StemJob.user_id == user_id)
                    .execution_options(populate_existing=True))
    if job is None:
        db.rollback()
        return False
    deadline = expires_at(job)
    if expired_before is not None and (deadline is None or deadline > expired_before):
        db.rollback()
        return False
    if job.status not in TERMINAL:
        raise StudioError(409, "JOB_STILL_ACTIVE", "Cancel the job and wait for it to stop before deleting.")
    resolve_storage_key(f"jobs/{job.id}/.cleanup", must_exist=False)
    targets = [{"kind": "job", "id": str(job.id), "directory": f"jobs/{job.id}"}]
    db.execute(delete(StudioTrackJob).where(StudioTrackJob.stem_job_id == job.id))
    db.execute(delete(StemArtifact).where(StemArtifact.stem_job_id == job.id))
    db.delete(job)
    db.flush()
    asset = db.get(AudioAsset, asset_id)
    shared = db.scalar(select(StemJob.id).where(StemJob.audio_asset_id == asset_id).limit(1))
    if asset is not None and shared is None:
        # Automatic cleanup only owns explicitly temporary uploads. Manual
        # deletion also removes the last job's source, never the user's original.
        if expired_before is None or asset.metadata_json.get("retain_files") is False:
            targets.append(_source_target(asset))
            db.delete(asset)
    _commit_cleanup(db, root, targets)
    return True


def cleanup_expired(db: Session, *, now: datetime | None = None) -> int:
    recover_pending_cleanup(db)
    now = now or utc_now()
    cutoff = now - TEMPORARY_LIFETIME
    candidates = list(db.scalars(select(StemJob).where(
        StemJob.status.in_(TERMINAL), StemJob.completed_at <= cutoff,
    )))
    removed = 0
    for job in candidates:
        if retains_files(job):
            continue
        job_id, user_id = job.id, job.user_id
        try:
            removed += delete_job(db, user_id, job_id, expired_before=now)
        except (StudioError, OSError, SQLAlchemyError):
            db.rollback()
            logger.warning("Temporary Studio job cleanup will retry: %s", job_id)
    # Uploads abandoned before job creation must not accumulate indefinitely.
    assets = list(db.scalars(select(AudioAsset).where(
        AudioAsset.updated_at <= cutoff,
        ~select(StemJob.id).where(StemJob.audio_asset_id == AudioAsset.id).exists(),
    )))
    for asset in assets:
        if asset.metadata_json.get("retain_files") is not False:
            continue
        asset_id = asset.id
        try:
            with _cleanup_lock() as root:
                db.execute(update(AudioAsset).where(AudioAsset.id == asset_id)
                           .values(size_bytes=AudioAsset.size_bytes, updated_at=AudioAsset.updated_at))
                asset = db.scalar(select(AudioAsset).where(AudioAsset.id == asset_id)
                                  .execution_options(populate_existing=True))
                if (asset is not None and asset.updated_at.replace(tzinfo=UTC) <= cutoff
                    and not db.scalar(
                    select(StemJob.id).where(StemJob.audio_asset_id == asset_id).limit(1)
                )):
                    target = _source_target(asset)
                    db.delete(asset)
                    _commit_cleanup(db, root, [target])
                else:
                    db.commit()
        except (StudioError, OSError, SQLAlchemyError):
            db.rollback()
            logger.warning("Temporary Studio upload cleanup will retry: %s", asset_id)
    db.commit()
    return removed
