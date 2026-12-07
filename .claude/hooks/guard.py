#!/usr/bin/env python3
"""PreToolUse-хук: блокирует опасные действия Claude в этом проекте.

Получает JSON вызова инструмента на stdin. Exit 0 разрешает вызов,
exit 2 блокирует, текст из stderr уходит Claude как причина.

Это страховка от случайностей, а не защита от злоумышленника: разбор
shell-команд приблизительный и при сомнении блокирует.
"""
import fnmatch
import json
import os
import re
import shlex
import sys

FILE_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit", "Grep"}

ENV_ALLOWED_SUFFIXES = (".example", ".sample", ".template")
# Команды, которым можно упоминать .env: проверка существования и игнора.
ENV_SAFE_COMMANDS = {"ls", "test", "[", "[["}
ENV_SAFE_GIT = {"check-ignore", "ls-files"}

PREFIX_COMMANDS = {"sudo", "command", "exec", "nohup", "time", "nice", "builtin"}
SHELLS = {"bash", "sh", "zsh", "dash"}

WB_HOST_RE = re.compile(r"essentq\.ru", re.I)
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
CURL_DATA_FLAGS = {
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
    "--data-ascii", "--json", "-F", "--form", "--form-string",
    "-T", "--upload-file",
}
WGET_NON_GET_FLAGS = ("--post-data", "--post-file", "--body-data", "--body-file")
HTTPIE_COMMANDS = {"http", "https", "xh", "xhs"}
INLINE_WRITE_RE = re.compile(
    r"\.(post|put|patch|delete)\s*\(|method\s*=\s*['\"]?(post|put|patch|delete)", re.I
)
SECRET_VAR_RE = re.compile(r"\$\{?[A-Za-z_]*(TOKEN|SECRET|KEY|AUTH)[A-Za-z_]*", re.I)


class Blocked(Exception):
    pass


# ---------- файлы ----------

def is_env_name(name):
    """.env и .env.* (кроме .env.example и подобных), с учётом glob-шаблонов."""
    base = name.rstrip("/").rsplit("/", 1)[-1].strip("'\"").lstrip("<")
    if any(ch in base for ch in "*?["):
        # shell-glob не раскрывается в dot-файлы, если шаблон не начинается с точки
        return base.startswith(".") and (
            fnmatch.fnmatch(".env", base) or fnmatch.fnmatch(".env.local", base))
    if base == ".env":
        return True
    return base.startswith(".env.") and not base.endswith(ENV_ALLOWED_SUFFIXES)


def is_secret_name(name):
    base = name.rstrip("/").rsplit("/", 1)[-1].lower()
    return "token" in base or "secret" in base


def check_file_tool(tool, tool_input):
    paths = []
    for key in ("file_path", "notebook_path", "path"):
        if tool_input.get(key):
            paths.append(str(tool_input[key]))
    if tool == "Grep" and tool_input.get("glob"):
        paths.append(str(tool_input["glob"]))
    for p in paths:
        if is_env_name(p):
            raise Blocked("{}: доступ к .env запрещён ({}). Токен живёт только в .env, "
                          "Claude его не читает и не правит.".format(tool, p))
        if is_secret_name(p):
            raise Blocked("{}: файлы с 'token' или 'secret' в имени запрещены ({}). "
                          "Переименуй файл, если в нём нет секрета.".format(tool, p))


# ---------- bash: разбор ----------

HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)\n\s*\2\s*(?:\n|$)", re.S)


def strip_heredocs(cmd):
    """Убирает тела heredoc, чтобы строки кода внутри не считались командами."""
    return HEREDOC_RE.sub(lambda m: m.group(0).split("\n", 1)[0] + "\n", cmd)


def substitutions(cmd):
    """Содержимое $(...) и `...` разбирается как отдельные команды."""
    found = re.findall(r"\$\(([^()]*)\)", cmd)
    found += re.findall(r"`([^`]*)`", cmd)
    return found


def tokenize(cmd):
    cmd = cmd.replace("\n", " ; ")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return cmd.split()


def segments(cmd):
    seg = []
    for tok in tokenize(cmd):
        if tok and set(tok) <= set(";&|()"):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(tok)
    if seg:
        yield seg


def strip_prefix(seg):
    """Убирает VAR=val, sudo, xargs и т.п. перед настоящей командой."""
    i = 0
    while i < len(seg):
        tok = seg[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
        elif tok in PREFIX_COMMANDS:
            i += 1
        elif tok == "xargs":
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
        else:
            break
    return seg[i:]


def git_subcommand(args):
    """args без 'git'. Возвращает (подкоманда, её аргументы)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return a, args[i + 1:]
    return None, []


# ---------- bash: правила ----------

def check_env_access(cmd, args):
    if cmd in ENV_SAFE_COMMANDS:
        return
    if cmd == "git" and git_subcommand(args)[0] in ENV_SAFE_GIT:
        return
    if cmd == "zip" and "-x" in args:
        args = args[:args.index("-x")]
    if cmd in ("grep", "egrep", "fgrep"):
        recursive = any(a in ("--recursive", "--dereference-recursive")
                        or (re.match(r"^-[A-Za-z]+$", a) and ("r" in a or "R" in a))
                        for a in args)
        excluded = any(a.startswith("--exclude=") and is_env_name(a.split("=", 1)[1])
                       for a in args)
        if recursive and not excluded:
            raise Blocked("Bash: 'grep -r' прочитает .env. Используй инструмент Grep или rg "
                          "(они пропускают файлы из .gitignore) либо добавь --exclude='.env*'.")
    for a in args:
        if a.startswith("-"):
            continue
        if is_env_name(a):
            raise Blocked("Bash: команда '{}' обращается к .env. Читать, копировать и "
                          "подгружать .env запрещено; проверить наличие можно через "
                          "'test -f .env'.".format(cmd))


def check_env_dump(cmd, args):
    if cmd in ("env", "printenv"):
        raise Blocked("Bash: '{}' запрещён: печатает переменные окружения, "
                      "среди них может быть токен.".format(cmd))
    if cmd in ("export", "declare", "typeset") and (not args or args[0] in ("-p", "-x", "-px")):
        raise Blocked("Bash: '{}' без аргументов печатает окружение, запрещено.".format(cmd))
    if cmd == "set" and not args:
        raise Blocked("Bash: 'set' без аргументов печатает окружение, запрещено.")
    if cmd in ("echo", "printf", "print") and any(SECRET_VAR_RE.search(a) for a in args):
        raise Blocked("Bash: печать переменной с TOKEN/SECRET/KEY/AUTH в имени запрещена.")


def check_destructive(cmd, args):
    if cmd == "rm":
        flags = "".join(a.lstrip("-") for a in args if re.match(r"^-[A-Za-z]+$", a))
        long_flags = {a for a in args if a.startswith("--")}
        recursive = "r" in flags or "R" in flags or "--recursive" in long_flags
        force = "f" in flags or "--force" in long_flags
        if recursive and force:
            raise Blocked("Bash: 'rm -rf' запрещён. Удаляй конкретные файлы или попроси меня.")
    if cmd == "git":
        sub, rest = git_subcommand(args)
        if sub == "push":
            forced = any(
                a in ("-f", "--force") or a.startswith("--force-with-lease")
                or a.startswith("--force-if-includes")
                or (re.match(r"^-[A-Za-z]+$", a) and "f" in a)
                or (a.startswith("+") and len(a) > 1)
                for a in rest
            )
            if forced:
                raise Blocked("Bash: 'git push --force' запрещён.")
        if sub == "reset" and "--hard" in rest:
            raise Blocked("Bash: 'git reset --hard' запрещён: теряет незакоммиченную работу.")


def curl_method(args):
    method = None
    has_data = False
    get_flag = False
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-X", "--request") and i + 1 < len(args):
            method = args[i + 1].upper()
            i += 2
            continue
        if a.startswith("--request="):
            method = a.split("=", 1)[1].upper()
        elif re.match(r"^-X[A-Za-z]+$", a):
            method = a[2:].upper()
        elif a in ("-I", "--head"):
            method = method or "HEAD"
        elif a in ("-G", "--get"):
            get_flag = True
        elif a in CURL_DATA_FLAGS or any(a.startswith(f + "=") for f in CURL_DATA_FLAGS if f.startswith("--")):
            has_data = True
        elif re.match(r"^-[dFT].+", a):
            has_data = True
        i += 1
    if method:
        return method
    if has_data and not get_flag:
        return "POST"
    return "GET"


def wget_method(args):
    for i, a in enumerate(args):
        if a == "--method" and i + 1 < len(args):
            return args[i + 1].upper()
        if a.startswith("--method="):
            return a.split("=", 1)[1].upper()
        if a.startswith(WGET_NON_GET_FLAGS):
            return "POST"
    return "GET"


def httpie_method(args):
    if any(a in ("-f", "--form", "--raw") or a.startswith("--raw=") for a in args):
        forced_post = True
    else:
        forced_post = False
    positional = [a for a in args if not a.startswith("-")]
    if positional and positional[0].upper() in HTTP_METHODS:
        return positional[0].upper()
    items = positional[1:]
    has_data = any(
        ("=" in it and "==" not in it) or ":=" in it or re.match(r"^[^:=]+@", it)
        for it in items
    )
    return "POST" if (has_data or forced_post) else "GET"


def check_http_to_wb(cmd, args):
    if cmd == "curl":
        method = curl_method(args)
    elif cmd == "wget":
        method = wget_method(args)
    elif cmd in HTTPIE_COMMANDS:
        method = httpie_method(args)
    else:
        return
    if method == "GET":
        return
    targets_wb = any(WB_HOST_RE.search(a) for a in args)
    unknown_url = any("$" in a for a in args if not a.startswith("-"))
    if targets_wb or unknown_url:
        raise Blocked("Bash: {} {} к учебному WB (*.essentq.ru) запрещён. Из терминала "
                      "можно только GET; остатки меняются только кодом сервиса."
                      .format(cmd, method))


def check_inline_http(raw):
    if WB_HOST_RE.search(raw) and INLINE_WRITE_RE.search(raw):
        raise Blocked("Bash: похоже на запрос на запись к *.essentq.ru из inline-кода. "
                      "Остатки меняются только кодом сервиса, не из терминала.")


def check_bash(command, depth=0):
    if depth > 5:
        raise Blocked("Bash: слишком глубокая вложенность команд, не могу проверить.")
    check_inline_http(command)
    body = strip_heredocs(command)
    for sub in substitutions(body):
        check_bash(sub, depth + 1)
    for seg in segments(body):
        seg = strip_prefix(seg)
        if not seg:
            continue
        cmd = os.path.basename(seg[0])
        args = seg[1:]
        if cmd in SHELLS and "-c" in args:
            idx = args.index("-c")
            if idx + 1 < len(args):
                check_bash(args[idx + 1], depth + 1)
        if cmd == "eval":
            check_bash(" ".join(args), depth + 1)
        check_env_access(cmd, args)
        check_env_dump(cmd, args)
        check_destructive(cmd, args)
        check_http_to_wb(cmd, args)


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        print("guard.py: не смог разобрать вход хука", file=sys.stderr)
        return 2
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    try:
        if tool in FILE_TOOLS:
            check_file_tool(tool, tool_input)
        elif tool == "Bash":
            check_bash(str(tool_input.get("command", "")))
    except Blocked as e:
        print("Заблокировано guard.py. " + str(e), file=sys.stderr)
        return 2
    except Exception as e:  # ошибка в самом хуке: лучше заблокировать, чем пропустить
        print("guard.py упал ({}: {}), вызов заблокирован. Сообщи пользователю."
              .format(type(e).__name__, e), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
