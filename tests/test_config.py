import pytest

from wbstocks.config import ConfigError, load_settings


def test_valid(base_env, fake_token, tmp_path):
    s = load_settings(environ=base_env)
    assert s.token.get() == fake_token
    assert s.warehouse_id == 529547
    assert s.marketplace_url == "https://marketplace-api.essentq.ru"
    assert s.stocks_path == tmp_path / "exchange" / "stocks.csv"
    assert s.apply is False


def test_settings_never_show_token(base_env, fake_token):
    s = load_settings(environ=base_env)
    for text in (repr(s), str(s), "{}".format(s.token), f"{s.token}", str(s.token)):
        assert fake_token not in text


@pytest.mark.parametrize("key", ["WB_TOKEN", "WB_WAREHOUSE_ID"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_required(base_env, key, value):
    env = dict(base_env)
    if value is None:
        del env[key]
    else:
        env[key] = value
    with pytest.raises(ConfigError, match=key):
        load_settings(environ=env)


@pytest.mark.parametrize("wh", ["abc", "-5", "0", "12.5", "529 547"])
def test_bad_warehouse(base_env, wh):
    with pytest.raises(ConfigError, match="WB_WAREHOUSE_ID"):
        load_settings(environ={**base_env, "WB_WAREHOUSE_ID": wh})


def test_error_text_has_no_token(base_env, fake_token):
    env = {**base_env, "WB_WAREHOUSE_ID": "", "WB_MARKETPLACE_URL": "http://x", "APPLY": "maybe"}
    with pytest.raises(ConfigError) as e:
        load_settings(environ=env)
    msg = str(e.value)
    assert "WB_WAREHOUSE_ID" in msg and "WB_MARKETPLACE_URL" in msg and "APPLY" in msg
    assert fake_token not in msg


def test_env_overrides_file(tmp_path, base_env):
    f = tmp_path / "settings.env"
    f.write_text("WB_TOKEN=from_file_value_1234567\nWB_WAREHOUSE_ID=987845\nWB_COMMON_URL=https://file.example/\n")
    env = {"WB_WAREHOUSE_ID": "529547", "WB_CONTENT_URL": base_env["WB_CONTENT_URL"],
           "WB_MARKETPLACE_URL": base_env["WB_MARKETPLACE_URL"]}
    s = load_settings(env_file=f, environ=env)
    assert s.token.get() == "from_file_value_1234567"
    assert s.warehouse_id == 529547
    assert s.common_url == "https://file.example"


def test_missing_env_file_is_ok(tmp_path, base_env):
    s = load_settings(env_file=tmp_path / "nope.env", environ=base_env)
    assert s.warehouse_id == 529547


@pytest.mark.parametrize("raw,expected", [("1", True), ("true", True), ("YES", True), ("0", False), ("", False)])
def test_apply_flag(base_env, raw, expected):
    assert load_settings(environ={**base_env, "APPLY": raw}).apply is expected


@pytest.mark.parametrize("key", ["WB_CONTENT_URL", "WB_MARKETPLACE_URL", "WB_COMMON_URL"])
def test_urls_required_no_hidden_default(base_env, key):
    env = {k: v for k, v in base_env.items() if k != key}
    env[key.replace("_URL", "_API")] = "https://typo.example"  # опечатка в имени ключа
    with pytest.raises(ConfigError, match=key):
        load_settings(environ=env)


@pytest.mark.parametrize("url", ["http://marketplace-api.essentq.ru", "marketplace-api.essentq.ru", "https://"])
def test_url_must_be_https(base_env, url):
    with pytest.raises(ConfigError, match="WB_MARKETPLACE_URL"):
        load_settings(environ={**base_env, "WB_MARKETPLACE_URL": url})


@pytest.mark.parametrize("wh", ["²", "５２９５４７", "٥٢٩"])
def test_non_ascii_digits_warehouse(base_env, wh):
    with pytest.raises(ConfigError, match="WB_WAREHOUSE_ID"):
        load_settings(environ={**base_env, "WB_WAREHOUSE_ID": wh})


def test_env_file_not_utf8(tmp_path):
    f = tmp_path / "settings.env"
    f.write_bytes("# Основной склад\nWB_WAREHOUSE_ID=529547\n".encode("cp1251"))
    with pytest.raises(ConfigError, match="UTF-8"):
        load_settings(env_file=f, environ={})


def test_swapped_values_do_not_print_token(base_env, fake_token):
    with pytest.raises(ConfigError) as e:
        load_settings(environ={**base_env, "WB_WAREHOUSE_ID": fake_token})
    assert "WB_WAREHOUSE_ID" in str(e.value)
    assert fake_token not in str(e.value)
