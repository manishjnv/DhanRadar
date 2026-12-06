"""Stale-source alert (RCA 2026-12-06): one email at 3 failures, then every 30th."""

from unittest.mock import AsyncMock, patch

import pytest

from dhanradar.tasks import ingestion_run as ir


def test_should_alert_thresholds():
    hits = [n for n in range(1, 100) if ir._should_alert(n)]
    assert hits == [3, 30, 60, 90]


@pytest.mark.asyncio
async def test_alert_sends_once_at_threshold_and_never_raises():
    with patch(
        "dhanradar.notifications.channels.send_transactional_email", new=AsyncMock()
    ) as send:
        await ir._alert_stale_source("amfi_nav", 2, "x")
        send.assert_not_awaited()
        await ir._alert_stale_source("amfi_nav", 3, "<zero rows>")
        send.assert_awaited_once()
        kw = send.await_args.kwargs
        assert "amfi_nav" in kw["subject"] and "&lt;zero rows&gt;" in kw["html"]
        send.side_effect = RuntimeError("mail down")
        await ir._alert_stale_source("amfi_nav", 30, None)  # must not raise


@pytest.mark.asyncio
async def test_stuck_run_reaper_never_raises():
    with patch.object(ir, "TaskSessionLocal", side_effect=RuntimeError("db down")):
        await ir._reap_stuck_runs()
