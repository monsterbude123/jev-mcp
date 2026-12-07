# pre-commit-scan: 本地工具仓库的入库门禁 —— 本机路径、机器名 / 用户名、私有 token 不得进入提交历史。
# 默认只扫「已暂存的新增行」（上游已有的文件不会被误伤）；--all [路径…] 扫已跟踪 + 未忽略的未跟踪文件（人工审计用）。
# 命中即退出 1；输出里只有脱敏后的片段，不回显命中值。
# 本文件只是脚本，激活与否由仓库主人决定。激活方式二选一：
#   git config core.hooksPath local-shim/hooks        （让同目录的 pre-commit 生效；撤销：git config --unset core.hooksPath；
#                                                     入库时记得 git update-index --chmod=+x local-shim/hooks/pre-commit）
#   或把同目录的 pre-commit 复制 / 链接到 .git/hooks/pre-commit
import os
import re
import socket
import subprocess
import sys

SECRET_RES = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer", re.compile(r"Bearer\s+[A-Za-z0-9._\-]{20,}")),
    # 名字后面可以跟引号（JSON 的 "password": …）；名字前面允许下划线（JEV_SHIM_TOKEN、OPENAI_API_KEY）；值可以不带引号（.env / YAML）
    ("assigned-secret", re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|key|token|secret|password)[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_\-./+=]{12,})")),
]
# 占位值不算密钥：<...>、xxx、your-、dummy、example、***
PLACEHOLDER = re.compile(r"(?i)(^<|xxx|your|dummy|example|\*\*\*|^\.+$)")
# 代码里的取值表达式也不是密钥：token: process.env.JEV_SHIM_TOKEN、password: os.environ["DB_PASSWORD"]
EXPRESSION = re.compile(r"(?i)^(?:process\.env\.|os\.environ|env\[|ENV\[|settings\.)")


def looks_like_secret(value):
    """真密钥几乎都含数字；没有数字又要够长，免得把代码里的标识符（如 token = upstreamToken()）当成密钥。"""
    return any(ch.isdigit() for ch in value) or len(value) >= 24
# 盘符开头的绝对路径都算本机路径，只放过系统目录
SYSTEM_PREFIX = re.compile(r"(?i)^[a-z]:[\\/](?:windows|program files|programdata)(?:[\\/]|$)")
ABSOLUTE_PATH = re.compile(r"(?<![A-Za-z0-9%$])([a-z]:[\\/][^\s\"'`<>|,;)\]]+)", re.I)


def machine_rules():
    """随机器变化的字面量：账户名、用户目录名（两者可以不同）、主机名。太短的词容易误伤，跳过。"""
    rules = []
    needles = [("username", os.environ.get("USERNAME", "")), ("home-dir-name", os.path.basename(os.path.expanduser("~"))),
               ("hostname", socket.gethostname())]
    for name, value in needles:
        if len(value) >= 5:
            rules.append((name, re.compile(r"(?i)(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(value))))
    return rules


def scan_line(text, rules):
    hits = []
    for rule, rx in SECRET_RES:
        for m in rx.finditer(text):
            value = m.group(1) if rule == "assigned-secret" else m.group(0)
            if rule == "assigned-secret" and (PLACEHOLDER.search(value) or EXPRESSION.match(value) or not looks_like_secret(value)):
                continue
            hits.append((rule, "%s…（%d 字符，已脱敏）" % (value[:3], len(value))))
    for m in ABSOLUTE_PATH.finditer(text):
        if not SYSTEM_PREFIX.match(m.group(1)):
            hits.append(("absolute-path", m.group(1)[:90]))
    for rule, rx in rules:
        if rx.search(text):
            hits.append((rule, "（已脱敏）"))
    return hits


def git(*args):
    r = subprocess.run(["git"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def staged_added_lines():
    code, out, err = git("diff", "--cached", "--no-color", "-U0", "--diff-filter=AM")
    if code:
        raise RuntimeError(err.strip()[:200])
    path, lineno = None, 0
    for line in out.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
        else:
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if m:
                lineno = int(m.group(1))
            elif line.startswith("+") and path:
                yield path, lineno, line[1:]
                lineno += 1


def tracked_lines(pathspec):
    code, out, err = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *(pathspec or []))
    if code:
        raise RuntimeError(err.strip()[:200])
    for path in filter(None, out.split("\0")):
        if not os.path.isfile(path) or os.path.getsize(path) > 2 * 1024 * 1024:
            continue
        raw = open(path, "rb").read(8192)
        if b"\0" in raw:  # binary
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                yield path, n, line.rstrip("\r\n")


def main(argv):
    rules = machine_rules()
    source = tracked_lines(argv[1:]) if argv[:1] == ["--all"] else staged_added_lines()
    found = 0
    try:
        for path, lineno, text in source:
            for rule, masked in scan_line(text, rules):
                found += 1
                print("%s:%d: [%s] %s" % (path, lineno, rule, masked))
    except RuntimeError as e:
        print("pre-commit-scan: git 失败 —— %s" % e)
        return 2
    mode = "全部已跟踪文件" if argv[:1] == ["--all"] else "已暂存的新增行"
    print("pre-commit-scan：%s 命中 %d 处%s" % (mode, found, "" if found else "（规则：私有 token / 盘符绝对路径 / 用户名 / 主机名）"))
    return 1 if found else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main(sys.argv[1:]))
