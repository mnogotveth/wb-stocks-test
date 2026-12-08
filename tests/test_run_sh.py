"""run.sh с поддельным python: без сети и pip. Поддельный python пишет в журнал папку и аргументы."""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FAKE_PY = """#!/bin/sh
echo "$(pwd)|$*|$(basename "$0")|$#" >> "$FAKE_LOG"
case "$1 $2" in
  "-m venv") mkdir -p "$3/bin" && cp "$0" "$3/bin/python" ;;
  "-m pip") exit "${PIP_EXIT:-0}" ;;
  "-m wbstocks") exit "${SERVICE_EXIT:-0}" ;;
esac
exit 0
"""


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "my repo"  # путь с пробелом
    d.mkdir()
    shutil.copy(ROOT / "run.sh", d / "run.sh")
    (d / "requirements.txt").write_text("httpx==1\n")
    py = tmp_path / "fakepy"
    py.write_text(FAKE_PY)
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    return d


def run(repo, *args, **env):
    log = repo.parent / "log.txt"
    log.write_text("")
    full_env = {**os.environ, "PYTHON": str(repo.parent / "fakepy"), "FAKE_LOG": str(log), **env}
    # Запуск из другой папки: run.sh сам переходит в папку репозитория.
    p = subprocess.run(["sh", str(repo / "run.sh"), *args], cwd=str(repo.parent), env=full_env,
                       capture_output=True, text=True, timeout=30)
    calls = [line.split("|") for line in log.read_text().splitlines()]
    return p, calls


def args_of(calls):
    return [c[1] for c in calls if not c[1].startswith("-c ") and c[1] != "-m pip --version"]  # без проверок


def test_first_run_creates_venv_installs_and_starts(repo):
    p, calls = run(repo, "--once", "--apply", "--env-file", "a b.env")
    assert p.returncode == 0, p.stderr
    assert {c[0] for c in calls} == {str(repo)}
    a = args_of(calls)
    assert "-m venv .venv" in a
    assert any(x.startswith("-m pip install") and x.endswith("-r requirements.txt") for x in a)
    assert a[-1] == "-m wbstocks --once --apply --env-file a b.env"
    assert calls[-1][3] == "6"  # «a b.env» дошёл одним аргументом


def test_second_run_skips_install_until_requirements_change(repo):
    run(repo)
    p, calls = run(repo)
    assert p.returncode == 0
    assert args_of(calls) == ["-m wbstocks"]
    (repo / "requirements.txt").write_text("httpx==2\n")
    _, calls = run(repo)
    assert any(x.startswith("-m pip install") for x in args_of(calls))


def test_service_exit_code_passed_through(repo):
    p, _ = run(repo, "--once", SERVICE_EXIT="1")
    assert p.returncode == 1


def test_pip_failure_stops_and_retries_next_time(repo):
    p, calls = run(repo, PIP_EXIT="1")
    assert p.returncode != 0
    assert not any(x.startswith("-m wbstocks") for x in args_of(calls))
    _, calls = run(repo)
    assert any(x.startswith("-m pip install") for x in args_of(calls))


def test_broken_venv_recreated(repo):
    (repo / ".venv" / "bin").mkdir(parents=True)  # .venv без python, например после обновления python
    p, calls = run(repo)
    assert p.returncode == 0
    assert "-m venv .venv" in args_of(calls)


def stub(path, body):
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_venv_without_pip_recreated(repo):
    # python есть, pip нет: оборванный venv или Debian без python3-venv
    (repo / ".venv" / "bin").mkdir(parents=True)
    shutil.copy(repo.parent / "fakepy", repo / ".venv" / "bin" / "python")
    p, calls = run(repo, PIP_EXIT="1")
    assert "-m venv .venv" in args_of(calls)


def test_venv_from_old_python_recreated(repo):
    (repo / ".venv" / "bin").mkdir(parents=True)
    stub(repo / ".venv" / "bin" / "python", "exit 1")  # «старый»: проверка версии не проходит
    p, calls = run(repo)
    assert p.returncode == 0
    assert "-m venv .venv" in args_of(calls)


def test_search_prefers_new_python_over_old_python3(repo, tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    shutil.copy(tmp_path / "fakepy", bin_ / "python3.11")
    stub(bin_ / "python3", "exit 1")  # как системный 3.9 на macOS
    for tool in ("dirname", "cmp", "rm", "mkdir", "cp", "basename"):
        (bin_ / tool).symlink_to(shutil.which(tool))
    env = {k: v for k, v in os.environ.items() if k != "PYTHON"}
    log = tmp_path / "log.txt"
    p = subprocess.run(["/bin/sh", str(repo / "run.sh")], cwd=str(repo), capture_output=True, text=True,
                       env={**env, "PATH": str(bin_), "FAKE_LOG": str(log)}, timeout=30)
    assert p.returncode == 0, p.stderr
    venv_calls = [line for line in log.read_text().splitlines() if "|-m venv" in line]
    assert venv_calls and venv_calls[0].split("|")[2] == "python3.11"


@pytest.mark.parametrize("version,ok", [((3, 9, 6), False), ((3, 10, 0), True)])
def test_python_version_threshold(repo, tmp_path, version, ok):
    # Проверку версии из run.sh выполняет настоящий python с подменённым sys.version_info.
    py = tmp_path / "py-{}".format(version[1])
    stub(py, '[ "$1" = -c ] && exec "{}" -c "import sys; sys.version_info = {!r}; exec(sys.argv[1])" "$2"\n'
             'exec "{}" "$@"'.format(sys.executable, version, tmp_path / "fakepy"))
    p, calls = run(repo, PYTHON=str(py))
    assert (p.returncode == 0) is ok, p.stderr
    assert ("Python 3.10" in p.stderr) is not ok


def test_missing_python_clear_error(repo):
    p, calls = run(repo, PYTHON=str(repo / "no-such-python"))
    assert p.returncode == 2 and "Python 3.10" in p.stderr
    assert calls == []
