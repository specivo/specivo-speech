from sqlalchemy import text


async def test_new_columns_exist_and_settings_seeded(db_session):
    cols = (
        await db_session.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE column_name IN ('model','diarize_method') "
                "AND table_name IN ('queues','files')"
            )
        )
    ).all()
    pairs = {(t, c) for t, c in cols}
    assert ("queues", "model") in pairs
    assert ("queues", "diarize_method") in pairs
    assert ("files", "model") in pairs
    assert ("files", "diarize_method") in pairs

    rows = dict(
        (
            await db_session.execute(
                text("SELECT key, value FROM settings WHERE key IN ('default_model','enabled_models')")
            )
        ).all()
    )
    assert rows["default_model"] == "whisper-large-v3"
    assert rows["enabled_models"] == ""
