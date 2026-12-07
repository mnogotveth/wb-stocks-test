"""Тесты PreToolUse-хука .claude/hooks/guard.py.

Хук запускается как отдельный процесс, как это делает Claude Code:
JSON на stdin, exit 0 разрешает, exit 2 блокирует.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "guard.py"


def run_guard(tool, **tool_input):
    payload = json.dumps({"tool_name": tool, "tool_input": tool_input})
    proc = subprocess.run(
        [sys.executable, str(GUARD)], input=payload, capture_output=True, text=True
    )
    return proc.returncode, proc.stderr


class AllowedTest(unittest.TestCase):
    def assertAllowed(self, tool, **tool_input):
        code, err = run_guard(tool, **tool_input)
        self.assertEqual(code, 0, "должно быть разрешено: {} {}\n{}".format(tool, tool_input, err))

    def test_plain_commands(self):
        for cmd in [
            "git status",
            "git diff HEAD~1",
            "ls -la",
            "test -f .env && echo есть",
            "python3 -m unittest discover -s tests",
            "rm -r build",
            "git push origin main",
            "git reset --soft HEAD~1",
            "rg TOKEN src",
        ]:
            with self.subTest(cmd=cmd):
                self.assertAllowed("Bash", command=cmd)

    def test_get_to_wb(self):
        for cmd in [
            "curl -s https://marketplace-api.essentq.ru/api/v3/warehouses -H \"Authorization: $WB_API_KEY\"",
            "curl -X GET https://common-api.essentq.ru/ping",
            "http GET https://marketplace-api.essentq.ru/ping",
            "wget -qO- https://content-api.essentq.ru/ping",
        ]:
            with self.subTest(cmd=cmd):
                self.assertAllowed("Bash", command=cmd)

    def test_files(self):
        self.assertAllowed("Read", file_path="/proj/src/app.py")
        self.assertAllowed("Write", file_path="/proj/.env.example")
        self.assertAllowed("Read", file_path="/proj/.venv/lib/site.py")


class BlockedTest(unittest.TestCase):
    def assertBlocked(self, tool, **tool_input):
        code, err = run_guard(tool, **tool_input)
        self.assertEqual(code, 2, "должно быть заблокировано: {} {}".format(tool, tool_input))
        self.assertIn("guard.py", err)

    def test_env_file_tools(self):
        self.assertBlocked("Read", file_path="/proj/.env")
        self.assertBlocked("Edit", file_path=".env.local", old_string="a", new_string="b")
        self.assertBlocked("Write", file_path="/proj/config/secret.yaml", content="")
        self.assertBlocked("Read", file_path="/proj/wb_token.txt")
        self.assertBlocked("Grep", pattern="x", path="/proj/.env")

    def test_env_in_bash(self):
        for cmd in [
            "cat .env",
            "less ./.env",
            "head -n 3 /proj/.env",
            "grep WB .env",
            "tail .env*",
            "echo $(cat .env)",
            "bash -c 'cat .env'",
            "source .env",
            "grep -r TOKEN .",
        ]:
            with self.subTest(cmd=cmd):
                self.assertBlocked("Bash", command=cmd)

    def test_env_dump(self):
        for cmd in ["env", "printenv", "printenv WB_TOKEN", "env | sort", "export -p",
                    "echo $WB_TOKEN"]:
            with self.subTest(cmd=cmd):
                self.assertBlocked("Bash", command=cmd)

    def test_destructive(self):
        for cmd in [
            "git push --force origin main",
            "git push -f",
            "git push origin +main",
            "git -C . push --force-with-lease",
            "rm -rf logs",
            "rm -fr /tmp/x",
            "rm -r -f build",
            "git reset --hard HEAD~1",
        ]:
            with self.subTest(cmd=cmd):
                self.assertBlocked("Bash", command=cmd)

    def test_write_to_wb(self):
        for cmd in [
            "curl -X PUT https://marketplace-api.essentq.ru/api/v3/stocks/1 -d '{}'",
            "curl --request=DELETE https://marketplace-api.essentq.ru/api/v3/stocks/1",
            "curl https://marketplace-api.essentq.ru/api/v3/stocks/1 --data '{}'",
            "curl -XPOST https://content-api.essentq.ru/content/v2/get/cards/list",
            "wget --method=PUT https://marketplace-api.essentq.ru/api/v3/stocks/1",
            "http PUT https://marketplace-api.essentq.ru/api/v3/stocks/1 stocks:='[]'",
            "http https://marketplace-api.essentq.ru/api/v3/stocks/1 sku=1",
            "python3 -c \"import requests; requests.put('https://marketplace-api.essentq.ru/x')\"",
        ]:
            with self.subTest(cmd=cmd):
                self.assertBlocked("Bash", command=cmd)


if __name__ == "__main__":
    unittest.main()
