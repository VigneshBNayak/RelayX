import asyncio

from services.analytics_service.app import main as analytics_main


def test_analytics_calculations(monkeypatch):
    async def metrics():
        return (
            [{"status": "succeeded"}, {"status": "failed"}],
            [
                {"status": "succeeded", "attempts": [{"processing_duration": 0.2}]},
                {"status": "failed", "attempts": [{"processing_duration": 0.4}]},
            ],
        )

    monkeypatch.setattr(analytics_main, "get_metrics", metrics)
    result = asyncio.run(analytics_main.overview())

    assert result["event_count"] == 2
    assert result["successful_deliveries"] == 1
    assert result["failed_deliveries"] == 1
    assert result["success_percentage"] == 50.0
    assert result["average_attempt_latency_seconds"] == 0.3
