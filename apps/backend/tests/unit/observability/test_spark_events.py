from core.observability import product_analytics, spark_events


def test_voice_cost_properties_are_allowed_only_from_the_server(monkeypatch):
    seen = []
    monkeypatch.setattr(product_analytics, "capture_product_event", lambda **event: seen.append(event))

    spark_events.server_event(
        "user_a", "voice_session_ended", "session-1", {"seconds": 180, "cost_usd": 0.09, "priced": "usage", "text": "x"}
    )
    spark_events.server_event(
        "user_a", "voice_session_ended", "session-2", {"seconds": 180, "cost_usd": float("nan"), "priced": "other"}
    )

    assert seen[0]["properties"] == {"seconds": 180, "cost_usd": 0.09, "priced": "usage", "product": "spark"}
    assert seen[1]["properties"] == {"seconds": 180, "product": "spark"}
    assert "voice_session_ended" not in spark_events.APP_EVENTS
