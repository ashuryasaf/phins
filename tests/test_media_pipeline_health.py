"""Media pipeline health, Replicate live-check cache, and poll backoff.

Covers the Growth Agent / admin-media / Video Agents connection surface and
the poll cadence used for long Replicate renders. Never contacts Replicate.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.request import Request, urlopen
import json

import pytest

import web_portal.server as portal


@pytest.fixture(autouse=True)
def _reset_replicate_probe_cache():
    with portal._REPLICATE_LIVE_PROBE_LOCK:
        portal._REPLICATE_LIVE_PROBE_CACHE["checked_at"] = 0.0
        portal._REPLICATE_LIVE_PROBE_CACHE["result"] = {}
    yield
    with portal._REPLICATE_LIVE_PROBE_LOCK:
        portal._REPLICATE_LIVE_PROBE_CACHE["checked_at"] = 0.0
        portal._REPLICATE_LIVE_PROBE_CACHE["result"] = {}


def test_media_video_poll_rearm_backs_off_with_job_age(monkeypatch):
    monkeypatch.delenv("PHINS_MEDIA_VIDEO_POLL_FIXED", raising=False)
    monkeypatch.delenv("PHINS_MEDIA_VIDEO_POLL_INTERVAL_SECONDS", raising=False)
    fresh = {"requested_at": datetime.now().isoformat()}
    mid = {"requested_at": (datetime.now() - timedelta(seconds=45)).isoformat()}
    long_job = {"requested_at": (datetime.now() - timedelta(minutes=4)).isoformat()}
    stale = {"requested_at": (datetime.now() - timedelta(minutes=15)).isoformat()}
    assert portal.media_video_poll_rearm_seconds(fresh) == portal.MEDIA_VIDEO_POLL_INTERVAL_SECONDS
    assert portal.media_video_poll_rearm_seconds(mid) == 10
    assert portal.media_video_poll_rearm_seconds(long_job) == 20
    assert portal.media_video_poll_rearm_seconds(stale) == portal.MEDIA_VIDEO_POLL_MAX_INTERVAL_SECONDS


def test_media_video_poll_rearm_can_stay_fixed(monkeypatch):
    monkeypatch.setenv("PHINS_MEDIA_VIDEO_POLL_FIXED", "1")
    monkeypatch.setenv("PHINS_MEDIA_VIDEO_POLL_INTERVAL_SECONDS", "7")
    stale = {"requested_at": (datetime.now() - timedelta(hours=1)).isoformat()}
    assert portal.media_video_poll_rearm_seconds(stale) == 7


def test_poll_once_uses_adaptive_rearm(monkeypatch):
    class _Stub:
        def poll_video_generation(self, **kwargs):
            return {"status": "processing", "provider_status": "processing", "progress_pct": 10}

    monkeypatch.setattr(portal, "get_media_generation_service", lambda: _Stub())
    monkeypatch.delenv("PHINS_MEDIA_VIDEO_POLL_FIXED", raising=False)
    job_id = "mjob-poll-backoff"
    portal.MEDIA_PROCESSING_JOBS[job_id] = {
        "id": job_id,
        "job_kind": "video_generation",
        "status": "processing",
        "provider": "replicate",
        "provider_job_id": "pred-1",
        "provider_state": {},
        "requested_at": (datetime.now() - timedelta(minutes=3)).isoformat(),
        "requested_by": "t",
    }
    try:
        outcome = portal.poll_media_video_job_once(job_id)
        assert outcome["status"] == "processing"
        assert outcome["rearm_in"] == 20
    finally:
        portal.MEDIA_PROCESSING_JOBS.pop(job_id, None)


def test_replicate_probe_is_cached(monkeypatch):
    monkeypatch.setenv("REPLICATE_API_TOKEN", "r8_test")
    monkeypatch.setenv("PHINS_REPLICATE_LIVE_CHECK", "1")
    monkeypatch.setenv("PHINS_REPLICATE_LIVE_CHECK_TTL", "120")
    calls = {"n": 0}

    class _Svc:
        def probe_replicate_account(self):
            calls["n"] += 1
            return {"ok": True, "http_status": 200, "detail": "accepted"}

    monkeypatch.setattr(portal, "get_media_generation_service", lambda: _Svc())
    first = portal.probe_replicate_account_cached()
    second = portal.probe_replicate_account_cached()
    forced = portal.probe_replicate_account_cached(force=True)
    assert first["ok"] is True and first["cached"] is False
    assert second["ok"] is True and second["cached"] is True
    assert forced["ok"] is True and forced["cached"] is False
    assert calls["n"] == 2


def test_media_pipeline_health_counts_in_flight_and_hides_secrets(monkeypatch):
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("KLING_API_KEY", raising=False)
    import services.media_generation_service as mgs

    mgs._media_generation_service = None
    job_id = "mjob-pipe-health"
    portal.MEDIA_PROCESSING_JOBS[job_id] = {
        "id": job_id,
        "job_kind": "video_generation",
        "status": "processing",
        "provider": "replicate",
        "provider_job_id": "pred-x",
        "requested_at": datetime.now().isoformat(),
    }
    try:
        snap = portal.media_pipeline_health(include_live_check=False)
        assert snap["in_flight"] >= 1
        assert snap["in_flight_by_provider"].get("replicate", 0) >= 1
        assert "submission_queue_depth" in snap
        assert "poll_backoff" in snap
        blob = json.dumps(snap)
        assert "r8_" not in blob
        assert isinstance(snap["providers_enabled"], dict)
    finally:
        portal.MEDIA_PROCESSING_JOBS.pop(job_id, None)
        mgs._media_generation_service = None


def test_diagnose_includes_pipeline_block(monkeypatch):
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("KLING_API_KEY", raising=False)
    import services.media_generation_service as mgs

    mgs._media_generation_service = None
    diag = portal.diagnose_media_video_providers()
    assert "pipeline" in diag
    assert "in_flight" in diag["pipeline"]
    assert "live_check" in diag["providers"]["replicate"]
    assert "cached" in diag["providers"]["replicate"]["live_check"]
    mgs._media_generation_service = None


def test_public_health_includes_media_pipeline():
    base = portal.TEST_BASE_URL if hasattr(portal, "TEST_BASE_URL") else None
    import os

    base = os.environ.get("TEST_BASE_URL")
    assert base, "embedded pytest server should publish TEST_BASE_URL"
    with urlopen(Request(base.rstrip("/") + "/api/health"), timeout=10) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    assert body["status"] == "healthy"
    assert "media_pipeline" in body
    pipeline = body["media_pipeline"]
    assert "providers_enabled" in pipeline
    assert "any_connected" in pipeline
    assert "in_flight" in pipeline
    assert "replicate_live_check" not in pipeline  # public health stays offline of live probes
