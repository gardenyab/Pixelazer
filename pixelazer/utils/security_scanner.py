import ast
import html
import os
import re
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class SecurityFinding:
    severity: str  # "critical" | "warn"
    rule_id: str
    symbol: str
    reason: str
    line: int
    file: str | None = None


_CRITICAL_TL_AND_AUTH = {
    "DeleteAccountRequest": "account deletion request",
    "ResetAuthorizationRequest": "terminate account sessions",
    "GetAuthorizationsRequest": "read active account sessions",
    "AcceptAuthorizationRequest": "authorize external login",
    "edit_2fa": "modify 2FA password",
    "log_out": "log out current session",
}

_WARN_TL_ACTIONS = {
    "JoinChannelRequest": "join channel/chat",
    "LeaveChannelRequest": "leave channel/chat",
    "EditBannedRequest": "ban or restrict chat user",
    "EditAdminRequest": "modify chat admin rights",
    "ChannelAdminRights": "construct admin rights",
}

_SENSITIVE_PATH_RE = re.compile(
    r"(?:\.session\b|sessions[/\\]|config-\d+\.json|config\.json\b)",
    re.IGNORECASE,
)

_SENSITIVE_ENV_RE = re.compile(
    r"(?:TOKEN|API_HASH|API_ID|SESSION|PASSWORD|SECRET|REDIS|DATABASE_URL|DB_URI)",
    re.IGNORECASE,
)

_DECODE_OR_NET_CALLS = {
    "b64decode",
    "b32decode",
    "b16decode",
    "b85decode",
    "a85decode",
    "decompress",
    "loads",
    "compile",
    "urlopen",
    "get",
    "post",
    "fetch_text",
}


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _contains_nested_call(node: ast.AST, targets: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _call_name(child.func)
            if name and name.rsplit(".", 1)[-1] in targets:
                return True
    return False


def _str_literals(node: ast.AST) -> list[str]:
    values: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            values.append(child.value)
    return values


class _ASTSecurityVisitor(ast.NodeVisitor):
    def __init__(self, filename: str | None = None):
        self.filename = filename
        self.imports: dict[str, str] = {}
        self.findings: list[SecurityFinding] = []

    def _add(self, severity: str, rule_id: str, symbol: str, reason: str, line: int):
        self.findings.append(
            SecurityFinding(
                severity=severity,
                rule_id=rule_id,
                symbol=symbol,
                reason=reason,
                line=line,
                file=self.filename,
            )
        )

    def _resolve(self, name: str) -> str:
        parts = name.split(".")
        root = self.imports.get(parts[0], parts[0])
        return ".".join([root, *parts[1:]]) if len(parts) > 1 else root

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            asname = alias.asname or alias.name.split(".")[0]
            self.imports[asname] = alias.name
            top = alias.name.split(".")[0]
            if top == "pyarmor":
                self._add("critical", "obfuscator", alias.name, "pyarmor obfuscated code", node.lineno)
            elif top == "httpimport":
                self._add("critical", "remote_import", alias.name, "remote code import", node.lineno)
            elif top == "pyrogram":
                self._add("critical", "alt_client", alias.name, "alternative Telegram client", node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        top = module.split(".")[0]
        if top == "pyarmor":
            self._add("critical", "obfuscator", module, "pyarmor obfuscated code", node.lineno)
        elif top == "httpimport":
            self._add("critical", "remote_import", module, "remote code import", node.lineno)
        elif top == "pyrogram":
            self._add("critical", "alt_client", module, "alternative Telegram client", node.lineno)

        for alias in node.names:
            full = f"{module}.{alias.name}" if module else alias.name
            asname = alias.asname or alias.name
            self.imports[asname] = full
            if alias.name in _CRITICAL_TL_AND_AUTH:
                self._add(
                    "critical",
                    f"tl_{alias.name}",
                    alias.name,
                    _CRITICAL_TL_AND_AUTH[alias.name],
                    node.lineno,
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        raw_name = _call_name(node.func)
        if not raw_name:
            self.generic_visit(node)
            return

        resolved = self._resolve(raw_name)
        leaf = resolved.rsplit(".", 1)[-1]

        if leaf in _CRITICAL_TL_AND_AUTH:
            self._add(
                "critical",
                f"call_{leaf}",
                resolved,
                _CRITICAL_TL_AND_AUTH[leaf],
                node.lineno,
            )
        elif leaf in _WARN_TL_ACTIONS:
            self._add(
                "warn",
                f"call_{leaf}",
                resolved,
                _WARN_TL_ACTIONS[leaf],
                node.lineno,
            )
        elif resolved in {"StringSession.save", "herokutl.sessions.StringSession.save", "pixelazertl.sessions.StringSession.save"} or (
            leaf == "save" and "StringSession" in resolved
        ):
            self._add(
                "critical",
                "session_export",
                resolved,
                "export Telegram StringSession",
                node.lineno,
            )
        elif leaf == "TelegramClient" and not resolved.endswith("CustomTelegramClient"):
            self._add(
                "critical",
                "alt_client",
                resolved,
                "create standalone TelegramClient",
                node.lineno,
            )
        elif resolved in {"builtins.exec", "builtins.eval", "exec", "eval"}:
            if node.args and _contains_nested_call(node.args[0], _DECODE_OR_NET_CALLS):
                self._add(
                    "critical",
                    "obfuscated_exec",
                    resolved,
                    "execute decoded/fetched code dynamically",
                    node.lineno,
                )
            else:
                self._add(
                    "warn",
                    f"dyn_{leaf}",
                    resolved,
                    f"dynamic {leaf}() execution",
                    node.lineno,
                )
        elif resolved in {"__import__", "builtins.__import__"}:
            if node.args and not (
                isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
            ):
                self._add(
                    "warn",
                    "dyn_import",
                    resolved,
                    "dynamic __import__() call",
                    node.lineno,
                )
        elif resolved in {"marshal.loads", "pickle.loads", "pickle.load"}:
            self._add(
                "critical",
                "unsafe_deserialize",
                resolved,
                "unsafe binary deserialization",
                node.lineno,
            )
        elif resolved in {"os.system", "os.popen", "asyncio.create_subprocess_shell"} or (
            resolved.startswith("subprocess.")
            and leaf in {"Popen", "run", "call", "check_call", "check_output"}
        ) or resolved == "asyncio.create_subprocess_exec":
            shell_kw = any(
                kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            )
            if resolved in {"os.system", "os.popen", "asyncio.create_subprocess_shell"} or shell_kw:
                self._add("warn", "shell_exec", resolved, "shell command execution", node.lineno)
            else:
                self._add("warn", "subproc_exec", resolved, "subprocess execution", node.lineno)
        elif resolved in {"shutil.rmtree", "os.rmdir", "os.remove", "os.unlink"}:
            self._add("warn", "fs_delete", resolved, "filesystem delete operation", node.lineno)
        elif resolved in {"os.getenv", "os.environ.get"} and node.args:
            for literal in _str_literals(node.args[0]):
                if _SENSITIVE_ENV_RE.search(literal):
                    self._add(
                        "warn",
                        "env_secret",
                        f"{resolved}({literal!r})",
                        "read sensitive environment variable",
                        node.lineno,
                    )

        # Check for direct access to session or bot config files
        if leaf in {
            "open",
            "Path",
            "read_text",
            "read_bytes",
            "copy",
            "copyfile",
            "move",
            "remove",
            "unlink",
            "send_file",
            "send_document",
        }:
            for arg in node.args:
                for literal in _str_literals(arg):
                    if _SENSITIVE_PATH_RE.search(literal):
                        self._add(
                            "critical",
                            "session_file_access",
                            f"{leaf}({literal!r})",
                            "access session or config file",
                            node.lineno,
                        )

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript):
        target = _call_name(node.value)
        if target and self._resolve(target) == "os.environ":
            for literal in _str_literals(node.slice):
                if _SENSITIVE_ENV_RE.search(literal):
                    self._add(
                        "warn",
                        "env_secret",
                        f"os.environ[{literal!r}]",
                        "read sensitive environment variable",
                        node.lineno,
                    )
        self.generic_visit(node)


def scan_code(source: str, filename: str | None = None) -> dict:
    """Analyze Python source code via AST and return categorized security findings."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {
            "critical": [],
            "warn": [],
            "syntax_error": f"Line {exc.lineno}: {exc.msg}",
            "unsafe": False,
            "unsafe_warn": False,
        }

    visitor = _ASTSecurityVisitor(filename=filename)
    visitor.visit(tree)

    seen = set()
    critical: list[SecurityFinding] = []
    warn: list[SecurityFinding] = []
    for item in visitor.findings:
        key = (item.severity, item.rule_id, item.symbol, item.line, item.file)
        if key in seen:
            continue
        seen.add(key)
        if item.severity == "critical":
            critical.append(item)
        else:
            warn.append(item)

    return {
        "critical": critical,
        "warn": warn,
        "syntax_error": None,
        "unsafe": bool(critical),
        "unsafe_warn": bool(warn),
    }


def _git_show(repo_path: str, ref: str, file_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{file_path}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    return proc.stdout if proc.returncode == 0 else None


def scan_git_update(repo_path: str, target_ref: str) -> dict:
    """Compare AST findings between HEAD and target_ref for changed .py files."""
    if not os.path.isdir(repo_path):
        return {"critical": [], "warn": [], "syntax_error": None, "unsafe": False, "unsafe_warn": False}

    proc = subprocess.run(
        ["git", "diff", "--name-status", f"HEAD..{target_ref}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        return {"critical": [], "warn": [], "syntax_error": None, "unsafe": False, "unsafe_warn": False}

    critical: list[SecurityFinding] = []
    warn: list[SecurityFinding] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0]
        if status.startswith("D"):
            continue
        rel_path = parts[-1]
        if not rel_path.endswith(".py"):
            continue

        new_src = _git_show(repo_path, target_ref, rel_path)
        if new_src is None:
            continue
        new_res = scan_code(new_src, filename=rel_path)

        old_src = None if status.startswith("A") else _git_show(repo_path, "HEAD", rel_path)
        if old_src is not None:
            old_res = scan_code(old_src, filename=rel_path)
            old_keys = {
                (f.severity, f.rule_id, f.symbol)
                for f in old_res["critical"] + old_res["warn"]
            }
        else:
            old_keys = set()

        for f in new_res["critical"]:
            if (f.severity, f.rule_id, f.symbol) not in old_keys:
                critical.append(f)
        for f in new_res["warn"]:
            if (f.severity, f.rule_id, f.symbol) not in old_keys:
                warn.append(f)

    return {
        "critical": critical,
        "warn": warn,
        "syntax_error": None,
        "unsafe": bool(critical),
        "unsafe_warn": bool(warn),
    }


def format_scan_report(scan_result: dict, limit: int = 10) -> tuple[str, str]:
    """Format critical and warning findings as HTML lines."""

    def _fmt(items: list[SecurityFinding]) -> str:
        lines = []
        for item in items[:limit]:
            loc = f"{item.file}:{item.line}" if item.file else f"L{item.line}"
            lines.append(
                f"<code>{html.escape(loc)}</code> "
                f"<code>{html.escape(item.symbol)}</code> — <b>{html.escape(item.reason)}</b>"
            )
        if len(items) > limit:
            lines.append(f"<i>...and {len(items) - limit} more</i>")
        return "\n".join(lines)

    return _fmt(scan_result.get("critical", [])), _fmt(scan_result.get("warn", []))
