from datetime import timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event

from app.core.database import get_db
from app.domain.models import AudioAsset, StemJob, User, utc_now
from app.main import app


def test_history_pages_include_older_tasks_with_bounded_queries():
    generator = app.dependency_overrides[get_db]()
    db = next(generator)
    try:
        owner, other = User(display_name="History"), User(display_name="Other")
        db.add_all([owner, other])
        db.flush()
        now = utc_now()
        identifiers = []
        for index in range(28):
            user = other if index == 27 else owner
            asset = AudioAsset(
                user_id=user.id, original_filename=f"song-{index}.wav", media_type="audio/wav",
                size_bytes=100, sample_rate=44100, channels=2, duration_ms=1000,
                storage_key=f"assets/{uuid4()}/original/source.wav", sha256=f"{index:064x}",
            )
            db.add(asset)
            db.flush()
            job = StemJob(
                user_id=user.id, audio_asset_id=asset.id, status="SUCCEEDED", stage="COMPLETE",
                fingerprint=f"{index:064x}", model_name="htdemucs_6s", configuration={"retain_files": True},
                created_at=now - timedelta(seconds=index), completed_at=now,
            )
            db.add(job)
            db.flush()
            if user is owner:
                identifiers.append(str(job.id))
        db.commit()
        headers = {"X-MusicScope-User-ID": str(owner.id)}
        engine = db.get_bind()
        selects = []

        def count(_conn, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            with TestClient(app) as client:
                first = client.get("/api/v1/studio/jobs?limit=20", headers=headers)
                first_queries = len(selects)
                selects.clear()
                second = client.get("/api/v1/studio/jobs?limit=20&offset=20", headers=headers)
                second_queries = len(selects)
                empty = client.get("/api/v1/studio/jobs?offset=100", headers=headers)
                assert client.get("/api/v1/studio/jobs?limit=101", headers=headers).status_code == 422
                assert client.get("/api/v1/studio/jobs?offset=-1", headers=headers).status_code == 422
                oldest = client.get(f"/api/v1/studio/jobs/{identifiers[-1]}", headers=headers)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert first.status_code == second.status_code == oldest.status_code == 200
        assert first.json()["total"] == second.json()["total"] == 27
        assert first.json()["offset"] == 0 and second.json()["offset"] == 20
        assert first.json()["limit"] == 20
        assert [item["id"] for item in first.json()["items"] + second.json()["items"]] == identifiers
        assert empty.json()["items"] == [] and empty.json()["total"] == 27
        assert first_queries == second_queries <= 6
    finally:
        generator.close()
