"""Compile literal Python stdin blocks in a POSIX script without running them."""
import re
import shlex
import sys
from pathlib import Path


def check_python(script):
    lines = script.splitlines(keepends=True)
    cursor = 0
    while cursor < len(lines):
        command = lines[cursor]
        cursor += 1
        while True:
            try:
                words = list(shlex.shlex(command, posix=True, punctuation_chars="<>;&|()"))
                break
            except ValueError:
                if cursor == len(lines):
                    return  # sh -n handles shell syntax.
                command += lines[cursor]
                cursor += 1
        # Consume other heredocs as data too. Text inside them is not shell code.
        redirects = [i for i, word in enumerate(words[:-1]) if word == "<<"]
        for index in redirects:
            delimiter = words[index + 1]
            strip_tabs = delimiter.startswith("-")
            delimiter = delimiter.removeprefix("-") if strip_tabs else delimiter
            start = cursor
            while cursor < len(lines):
                line = lines[cursor].rstrip("\r\n")
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    break
                cursor += 1
            end = cursor
            cursor += 1
            args = words[:index]
            if not (args and re.fullmatch(r"(?:.*/)?python(?:3(?:\.\d+)?)?", args[0])
                    and all(arg in {"-", "-I", "-u", "-B", "-S"} for arg in args[1:])
                    and re.fullmatch(r"[A-Za-z_]\w*", delimiter)):
                continue
            body = "".join(line.lstrip("\t") if strip_tabs else line for line in lines[start:end])
            quoted_markers = (f"'{delimiter}'", f'"{delimiter}"', "\\" + delimiter)
            quoted = any(re.search(r"<<-?\s*" + re.escape(marker) + r"(?:\s|$)", command)
                         for marker in quoted_markers)
            if not quoted and any(c in body for c in ("$", "`", "\\")):
                continue  # Shell expansions can change the Python source.
            if end == len(lines):
                raise ValueError(f"run.sh:{start}: Python heredoc 缺少终止符 {delimiter}")
            compile("\n" * start + body, "run.sh", "exec", dont_inherit=True)


if __name__ == "__main__":
    try:
        check_python(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except SyntaxError as exc:
        sys.exit(f"run.sh:{exc.lineno}:{exc.offset}: {exc.msg}\n{(exc.text or '').strip()}")
