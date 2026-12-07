import pytest

# Фейковый токен в формате JWT. Настоящий токен в тестах не нужен и не используется.
FAKE_TOKEN = "eyJhbGciOiJFUzI1NiJ9.eyJmYWtlIjoidGVzdCJ9.ZmFrZXNpZ25hdHVyZWZvcnRlc3RzMTIz"


@pytest.fixture
def fake_token():
    return FAKE_TOKEN


@pytest.fixture
def base_env(tmp_path):
    """Минимальные корректные настройки; логи и обмен во временной папке."""
    return {
        "WB_TOKEN": FAKE_TOKEN,
        "WB_WAREHOUSE_ID": "529547",
        "WB_CONTENT_URL": "https://content-api.essentq.ru",
        "WB_MARKETPLACE_URL": "https://marketplace-api.essentq.ru",
        "WB_COMMON_URL": "https://common-api.essentq.ru",
        "LOG_DIR": str(tmp_path / "logs"),
        "DB_PATH": str(tmp_path / "data" / "test.sqlite"),
        "EXCHANGE_DIR": str(tmp_path / "exchange"),
        "STATUS_PORT": "0",  # тесты цикла не занимают порт 8080
    }
