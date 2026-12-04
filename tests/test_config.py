import pytest
from pydantic import ValidationError

from gujigi.config import Settings, board_map


def test_runtime_settings_validate_time_and_redact_token():
    settings = Settings(
        _env_file=None,
        discord_bot_token="example-secret",
        owner_user_id=42,
        collection_time="07:00",
    )
    assert "example-secret" not in repr(settings)
    assert settings.collection_time == "07:00"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, collection_time="25:00")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, owner_user_id=-1)


def test_board_list_is_explicit():
    assert board_map("Example=example, Another=another") == {
        "Example": "example",
        "Another": "another",
    }
    with pytest.raises(ValueError):
        board_map("guessed-board")
