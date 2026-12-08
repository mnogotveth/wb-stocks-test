"""leak_check находит токен (целиком и по подписи JWT) и не печатает его."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("leak_check", ROOT / "scripts" / "leak_check.py")
leak_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leak_check)

FAKE = "eyJhbGciOiJFUzI1NiJ9.eyJmYWtlIjoidGVzdCJ9.ZmFrZXNpZ25hdHVyZWZvcnRlc3RzMTIz"


def setup(tmp_path, files):
    env = tmp_path / "env_for_test"
    env.write_text("WB_TOKEN={}\n".format(FAKE))
    logs = tmp_path / "logs"
    logs.mkdir()
    for name, text in files.items():
        (logs / name).write_text(text)
    return env, logs


def test_not_found(tmp_path, capsys):
    env, logs = setup(tmp_path, {"a.json": '{"Authorization": "***"}'})
    assert leak_check.main([str(logs), "--env-file", str(env)]) == 0
    assert capsys.readouterr().out.strip() == "не найден"


def test_found_full_and_signature_without_printing(tmp_path, capsys):
    sig = FAKE.split(".")[2]
    env, logs = setup(tmp_path, {
        "full.json": "Authorization: " + FAKE,
        "sig_only.log": "...{}".format(sig),
        "clean.json": "{}",
    })
    assert leak_check.main([str(logs), "--env-file", str(env)]) == 1
    out = capsys.readouterr().out
    assert "full.json" in out and "sig_only.log" in out and "clean.json" not in out
    assert FAKE not in out and sig not in out


def test_bot_token_found_full_and_secret_part(tmp_path, capsys):
    bot = "123456789:AAFakeBotTokenForTests_abcdefghijkl"
    env, logs = setup(tmp_path, {"tg.log": "POST /bot" + bot + "/sendMessage", "part.log": bot.split(":")[1],
                                 "clean.log": "bot***"})
    env.write_text("WB_TOKEN={}\nTG_BOT_TOKEN={}\n".format(FAKE, bot))
    assert leak_check.main([str(logs), "--env-file", str(env)]) == 1
    out = capsys.readouterr().out
    assert "tg.log" in out and "part.log" in out and "clean.log" not in out and bot.split(":")[1] not in out
