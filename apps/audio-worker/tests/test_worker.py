from __future__ import annotations

import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import numpy as np
import pytest
from app.core.database import Base
from app.domain.models import AudioAsset, StemJob, User, utc_now
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from audio_worker import worker
from audio_worker.beat_analysis import SAMPLE_RATE, estimate_beat_grid


def test_database_failure_terminates_the_owned_separator(monkeypatch, tmp_path):
    engine, db, user, asset = make_database()
    job = make_job(db, user, asset)
    processes = []
    original_popen = subprocess.Popen

    def capture_process(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker.subprocess, "Popen", capture_process)
    monkeypatch.setattr(db, "expire_all", lambda: (_ for _ in ()).throw(RuntimeError("database unavailable")))
    try:
        with pytest.raises(RuntimeError, match="database unavailable"):
            worker._run_owned_process(db, job, [sys.executable, "-c", "import time; time.sleep(60)"],
                                      tmp_path / "separator.log", 120)
        assert processes[0].poll() is not None
        assert worker.ACTIVE_PROCESS is None
    finally:
        for process in processes:
            worker._terminate_process_group(process)
        db.close()
        engine.dispose()


def test_separator_keeps_windows_runtime_paths_without_secrets(monkeypatch, tmp_path):
    for key in ("SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.setenv(key, f"test-{key}")
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "must-not-leak")
    monkeypatch.setenv("DATABASE_URL", "must-not-leak")
    monkeypatch.setenv("PYTHONPATH", "must-not-inherit")
    environment = worker.separator_environment(tmp_path)
    assert environment["SystemRoot"] == "test-SystemRoot"
    assert environment["TEMP"] == "test-TEMP"
    assert environment["PYTHONNOUSERSITE"] == "1"
    assert environment["TORCH_HOME"] == str(tmp_path / "torch")
    assert not {"SECRET_ENCRYPTION_KEY", "DATABASE_URL", "PYTHONPATH"} & environment.keys()


def make_database() -> tuple[object, Session, User, AudioAsset]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = Session(engine, expire_on_commit=False)
    user = User(display_name="Worker User")
    db.add(user)
    db.flush()
    asset = AudioAsset(
        user_id=user.id,
        original_filename="source.wav",
        media_type="audio/wav",
        size_bytes=100,
        sample_rate=44100,
        channels=2,
        storage_key="assets/source.wav",
        sha256="a" * 64,
        duration_ms=1000,
    )
    db.add(asset)
    db.commit()
    return engine, db, user, asset


def make_job(db: Session, user: User, asset: AudioAsset, **values: object) -> StemJob:
    fields: dict[str, object] = {
        "user_id": user.id,
        "audio_asset_id": asset.id,
        "status": "QUEUED",
        "stage": "QUEUED",
        "fingerprint": uuid4().hex + uuid4().hex,
        "model_name": "htdemucs",
        "configuration": {},
        "progress": 0,
        **values,
    }
    job = StemJob(**fields)
    db.add(job)
    db.commit()
    return job


@pytest.mark.parametrize("same_timestamp", [False, True])
def test_claim_is_ordered_and_records_attempt_identity(same_timestamp: bool) -> None:
    engine, db, user, asset = make_database()
    try:
        timestamp = utc_now()
        # Explicit times avoid depending on Windows clock resolution; reverse
        # insertion also verifies the ID tie-break when creation times match.
        second = make_job(db, user, asset, id=UUID(int=2), created_at=timestamp)
        first = make_job(
            db, user, asset, id=UUID(int=1),
            created_at=timestamp if same_timestamp else timestamp - timedelta(seconds=1),
        )
        run_id = uuid4()
        claimed = worker.claim_next_job(db, run_id)
        assert claimed is not None and claimed.id == first.id
        assert claimed.status == "PREPARING" and claimed.stage == "PROBING"
        assert claimed.worker_run_id == run_id and claimed.attempt_count == 1
        assert db.get(StemJob, second.id).status == "QUEUED"
    finally:
        db.close()
        engine.dispose()


def test_stale_jobs_fail_safely_and_can_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, db, user, asset = make_database()
    try:
        stale = make_job(
            db,
            user,
            asset,
            status="RUNNING",
            stage="SEPARATING",
            heartbeat_at=utc_now() - timedelta(minutes=10),
        )
        monkeypatch.setattr(worker, "_cleanup_job_tmp", lambda _job_id: None)
        assert worker.recover_stale_jobs(db) == [stale.id]
        db.refresh(stale)
        assert stale.status == "FAILED"
        assert stale.safe_error_code == "WORKER_INTERRUPTED"
        assert stale.worker_run_id is None and stale.heartbeat_at is None
    finally:
        db.close()
        engine.dispose()


def test_exactly_four_stems_are_required(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    for stem in worker.STEM_TYPES:
        (output / f"{stem.casefold()}.flac").write_bytes(b"flac")
    assert set(worker._find_stems(output)) == set(worker.STEM_TYPES)
    (output / "bass.flac").unlink()
    with pytest.raises(worker.WorkerFailure, match="exactly 4"):
        worker._find_stems(output)
    (output / "bass.flac").write_bytes(b"flac")
    nested = output / "duplicate"
    nested.mkdir()
    (nested / "vocals.flac").write_bytes(b"flac")
    with pytest.raises(worker.WorkerFailure, match="Duplicate"):
        worker._find_stems(output)


def test_six_stem_model_requires_guitar_and_piano(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    expected = ("VOCALS", "DRUMS", "BASS", "GUITAR", "PIANO", "OTHER")
    for stem in expected:
        (output / f"{stem.casefold()}.flac").write_bytes(b"flac")
    assert set(worker._find_stems(output, expected)) == set(expected)
    (output / "piano.flac").unlink()
    with pytest.raises(worker.WorkerFailure, match="exactly 6"):
        worker._find_stems(output, expected)


def test_stem_validation_rejects_corrupt_or_desynchronized_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = {stem: tmp_path / f"{stem}.flac" for stem in worker.STEM_TYPES}
    for path in paths.values():
        path.write_bytes(b"audio")
    valid = SimpleNamespace(media_type="audio/flac", duration_ms=1000, sample_rate=44100, channels=2)
    monkeypatch.setattr(worker, "probe_audio", lambda _path: valid)
    metadata = worker._validate_stems(paths, 1000)
    assert set(metadata) == set(worker.STEM_TYPES)
    monkeypatch.setattr(
        worker,
        "probe_audio",
        lambda _path: SimpleNamespace(
            media_type="audio/flac", duration_ms=1200, sample_rate=44100, channels=2
        ),
    )
    with pytest.raises(worker.WorkerFailure, match="synchronization"):
        worker._validate_stems(paths, 1000)


class ProcessDb:
    def __init__(self, job: object) -> None:
        self.job = job
        self.commits = 0

    def expire_all(self) -> None: pass
    def get(self, _model: object, _id: object) -> object: return self.job
    def commit(self) -> None: self.commits += 1


def test_owned_process_maps_nonzero_oom_timeout_and_cancellation(tmp_path: Path) -> None:
    job = SimpleNamespace(id=uuid4(), cancellation_requested_at=None, heartbeat_at=None)
    db = ProcessDb(job)
    with pytest.raises(worker.WorkerFailure) as oom:
        worker._run_owned_process(
            db, job, [sys.executable, "-c", "print('MPS backend out of memory'); raise SystemExit(2)"],
            tmp_path / "oom.log", 5,
        )
    assert oom.value.code == "OUT_OF_MEMORY"
    with pytest.raises(worker.WorkerFailure) as timeout:
        worker._run_owned_process(
            db, job, [sys.executable, "-c", "import time; time.sleep(3)"],
            tmp_path / "timeout.log", 0,
        )
    assert timeout.value.code == "SEPARATION_FAILED"
    job.cancellation_requested_at = utc_now()
    with pytest.raises(worker.WorkerFailure) as cancelled:
        worker._run_owned_process(
            db, job, [sys.executable, "-c", "import time; time.sleep(3)"],
            tmp_path / "cancel.log", 5,
        )
    assert cancelled.value.code == "PROCESS_CANCELLED"
    assert worker.ACTIVE_PROCESS is None


def test_owned_process_heartbeats(tmp_path: Path) -> None:
    job = SimpleNamespace(id=uuid4(), cancellation_requested_at=None, heartbeat_at=None)
    db = ProcessDb(job)
    worker._run_owned_process(
        db, job, [sys.executable, "-c", "import time; time.sleep(.2)"],
        tmp_path / "ok.log", 5,
    )
    assert db.commits >= 1 and job.heartbeat_at is not None


def test_waveform_uses_real_sample_extrema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    samples = np.array([-0.75, 0.5, -0.25, 0.9], dtype="<f4")
    monkeypatch.setattr(
        worker.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout=samples.tobytes()),
    )
    paths = {stem: tmp_path / f"{stem}.flac" for stem in worker.STEM_TYPES}
    destination = tmp_path / "peaks.json"
    payload = worker.generate_waveform(paths, 1000, destination)
    assert destination.is_file()
    assert payload["version"] == "peaks-json-v1"
    assert payload["beat_grid"] is None
    assert payload["stems"]["VOCALS"]["peaks"] == [[-0.75, -0.75], [0.5, 0.5], [-0.25, -0.25], [0.9, 0.9]]


def test_steady_drum_hits_produce_estimated_bpm_and_beat_positions() -> None:
    samples = np.zeros(SAMPLE_RATE * 20, dtype="<f4")
    for time_seconds in np.arange(0.25, 20, 0.5):
        start = round(time_seconds * SAMPLE_RATE)
        samples[start : start + 40] = np.linspace(1, 0, 40)
    beat_grid = estimate_beat_grid(samples, 20_000)
    assert beat_grid is not None
    assert beat_grid["bpm"] == 120
    assert beat_grid["source"] == "drums"
    assert abs(beat_grid["beats_ms"][0] - 250) <= 30
    assert len(beat_grid["beats_ms"]) == 40


def test_silence_and_unstructured_noise_do_not_invent_beats() -> None:
    assert estimate_beat_grid(np.zeros(SAMPLE_RATE * 20, dtype="<f4"), 20_000) is None
    noise = np.random.default_rng(42).normal(0, 0.02, SAMPLE_RATE * 20).astype("<f4")
    assert estimate_beat_grid(noise, 20_000) is None


def test_device_policy_is_explicit_and_never_silently_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_torch = SimpleNamespace(
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
        cuda=SimpleNamespace(is_available=lambda: False),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    monkeypatch.setenv("AUDIO_WORKER_DEVICE", "cpu")
    assert worker.select_device() == "cpu"

    monkeypatch.setenv("AUDIO_WORKER_DEVICE", "cuda")
    with pytest.raises(worker.WorkerFailure) as unavailable_cuda:
        worker.select_device()
    assert unavailable_cuda.value.code == "MODEL_UNAVAILABLE"

    monkeypatch.setenv("AUDIO_WORKER_DEVICE", "mps")
    with pytest.raises(worker.WorkerFailure) as unavailable:
        worker.select_device()
    assert unavailable.value.code == "MODEL_UNAVAILABLE"

    monkeypatch.delenv("AUDIO_WORKER_DEVICE")
    assert worker.select_device() == "cpu"

    fake_torch.cuda.is_available = lambda: True
    assert worker.select_device() == "cuda"


def test_failure_mapping_persists_only_safe_public_error(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, db, user, asset = make_database()
    try:
        job = make_job(db, user, asset, status="RUNNING", stage="SEPARATING")
        monkeypatch.setattr(worker, "_cleanup_job_tmp", lambda _job_id: None)
        failure = worker.WorkerFailure(
            "PROCESS_CANCELLED", "Separation was cancelled.", "/private/path"
        )
        worker.fail_job(db, job, failure)
        refreshed = db.scalar(select(StemJob).where(StemJob.id == job.id))
        assert refreshed is not None and refreshed.status == "CANCELLED"
        assert refreshed.safe_error_message == "Separation was cancelled."
        assert "/private/path" not in refreshed.safe_error_message
        assert refreshed.diagnostic_error == {"summary": "/private/path"}
    finally:
        db.close()
        engine.dispose()


def test_worker_cleans_expired_temporary_jobs_when_restarted_idle(monkeypatch, tmp_path):
    from app.services import audio_studio

    engine, db, user, asset = make_database()
    expired = make_job(
        db, user, asset, status="CANCELLED", configuration={"retain_files": False},
        completed_at=utc_now() - timedelta(hours=25),
    )
    expired_id = expired.id
    db.close()
    monkeypatch.setattr(audio_studio, "storage_root", lambda: tmp_path)
    monkeypatch.setattr(worker, "get_engine", lambda: engine)
    monkeypatch.setattr(worker, "_acquire_worker_lock", lambda: engine.connect())
    monkeypatch.setattr(worker, "STOP_REQUESTED", False)
    try:
        assert worker.run(once=True) == 0
        with Session(engine) as check:
            assert check.get(StemJob, expired_id) is None
    finally:
        engine.dispose()


def test_quick_restart_recovers_recent_jobs_only_after_acquiring_exclusive_lock(monkeypatch):
    engine, db, user, asset = make_database()
    try:
        recent = make_job(
            db, user, asset, status="RUNNING", stage="SEPARATING",
            heartbeat_at=utc_now(), worker_run_id=uuid4(),
        )
        monkeypatch.setattr(worker, "_cleanup_job_tmp", lambda _job_id: None)
        assert worker.recover_stale_jobs(db) == []
        monkeypatch.setattr(worker, "get_engine", lambda: engine)
        monkeypatch.setattr(worker, "_acquire_worker_lock", lambda: None)
        assert worker.run(once=True) == 0
        db.refresh(recent)
        assert recent.status == "RUNNING"
        monkeypatch.setattr(worker, "_acquire_worker_lock", lambda: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr(worker, "cleanup_expired", lambda _db: None)
        monkeypatch.setattr(worker, "STOP_REQUESTED", False)
        assert worker.run(once=True) == 0
        db.refresh(recent)
        assert recent.status == "FAILED"
        assert recent.safe_error_code == "WORKER_INTERRUPTED"
        assert recent.worker_run_id is None and recent.heartbeat_at is None
    finally:
        db.close()
        engine.dispose()
