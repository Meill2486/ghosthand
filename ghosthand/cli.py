"""Thin stdlib-only `ghosthand` CLI: forwards project commands to the local daemon and formats results.

Only the standard library and stdlib-only ghosthand modules (ipc, install, skill) may be imported on
the client hot path; heavy modules (daemon, init) are imported lazily by their own subcommands.
"""

from __future__ import annotations

import argparse
import io
import json
import shlex
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

from . import install as installer
from . import skill
from .ipc import ClientError, request

# Window scanned for `job status --tail-lines`; the daemon pages logs in <= 8000-char chunks.
_TAIL_WINDOW = 16_000


def _project_dir(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "project_dir", ".")).resolve()


def _call(args: argparse.Namespace, action: str, **params: Any) -> Any:
    # Omit unset options so the daemon applies the same defaults as the MCP tools.
    return request(
        action,
        {name: value for name, value in params.items() if value is not None},
        project_dir=_project_dir(args),
    )


def _wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _json_console_safe(text: str, encoding: str) -> str:
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        pass
    out: list[str] = []
    for ch in text:
        try:
            ch.encode(encoding)
        except UnicodeEncodeError:
            out.append(json.dumps(ch, ensure_ascii=True)[1:-1])
        else:
            out.append(ch)
    return "".join(out)


def _print_json(value: Any, *, stream: TextIO | None = None) -> None:
    out = stream or sys.stdout
    text = json.dumps(value, ensure_ascii=False, indent=2)
    encoding = getattr(out, "encoding", None)
    if encoding:
        text = _json_console_safe(text, encoding)
    print(text, file=out)


def _write_text(text: str, *, stream: TextIO | None = None) -> None:
    out = stream or sys.stdout
    out.write(text)
    if text and not text.endswith("\n"):
        out.write("\n")


def _read_stdin_text() -> str:
    data = sys.stdin.buffer.read()
    try:
        # PowerShell may prepend a UTF-8 BOM when piping text to native commands.
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ClientError("INVALID_ARGUMENT", "stdin must be UTF-8 text") from None


def _read_local_text(path: str, *, strip_bom: bool = False) -> str:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise ClientError(
            "INVALID_ARGUMENT", f"Cannot read local file {path}: {exc.strerror}"
        ) from None
    try:
        return data.decode("utf-8-sig" if strip_bom else "utf-8")
    except UnicodeDecodeError:
        raise ClientError(
            "INVALID_ARGUMENT", f"Local file {path} must be UTF-8 text"
        ) from None


def _command_text(args: argparse.Namespace) -> str:
    words = list(args.command)
    if words[:1] == ["--"]:
        words = words[1:]
    if args.stdin == bool(words):
        raise ClientError(
            "INVALID_ARGUMENT",
            "Provide the shell command either as arguments or via --stdin",
        )
    if args.stdin:
        # PowerShell terminates piped lines with CRLF; a trailing CR breaks POSIX shell parsing.
        return _read_stdin_text().replace("\r\n", "\n")
    if getattr(args, "argv", False):
        return shlex.join(words)
    # Words are joined with spaces like ssh does; quote the command, use --argv, or use --stdin.
    return " ".join(words)


def _exit_code(result: dict[str, Any]) -> int:
    # Propagate the remote exit status; timeouts, unknown status, and error codes map to 1.
    code = result.get("exit_code")
    if isinstance(code, int) and 0 < code <= 255:
        return code
    return 0 if code == 0 and "error_code" not in result else 1


def _print_exec(result: dict[str, Any]) -> None:
    stdout = result.get("stdout") or ""
    sys.stdout.write(stdout)
    if result.get("stderr"):
        _write_text(result["stderr"], stream=sys.stderr)
    notes: list[str] = []
    if result.get("timed_out"):
        notes.append("timed_out=true")
    if "error_code" in result:
        notes.append(f"error_code={result['error_code']}")
    for stream in ("stdout", "stderr"):
        if result.get(f"{stream}_truncated"):
            notes.append(f"{stream}_truncated=true")
    if "output_id" in result:
        notes.append(
            f"output_id={result['output_id']} (read all: ghosthand output {result['output_id']} [--stream stderr])"
        )
    if notes or result.get("exit_code") != 0:
        if stdout and not stdout.endswith("\n"):
            sys.stdout.write("\n")
        print(
            f"[exit_code={result.get('exit_code')} process_state={result.get('process_state')} "
            f"duration_ms={result.get('duration_ms')}{''.join(' ' + n for n in notes)}]"
        )


def _cmd_ls(args: argparse.Namespace) -> int:
    result = _call(args, "ls", rel_path=args.path, max_entries=args.max_entries)
    if _wants_json(args):
        _print_json(result)
        return 0
    for entry in result["entries"]:
        size = entry.get("size")
        size_text = "-" if size is None or entry["type"] == "directory" else str(size)
        suffix = "/" if entry["type"] == "directory" else ""
        print(f"{entry['type']:<9} {size_text:>10}  {entry['path']}{suffix}")
    if result.get("truncated"):
        print(f"[truncated at {args.max_entries} entries; raise --max-entries]")
    if result.get("skipped_entries"):
        print(f"[skipped_entries={result['skipped_entries']}]")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    result = _call(
        args,
        "search",
        pattern=args.pattern,
        sub_path=args.sub_path,
        max_results=args.max_results,
        include_hidden=args.include_hidden,
    )
    if _wants_json(args):
        _print_json(result)
    else:
        for match in result["matches"]:
            print(f"{match['path']}:{match['line']}:{match['text']}")
        if not result["matches"]:
            print("(no matches)")
        if result.get("truncated"):
            print(f"[truncated at {args.max_results} matches; raise --max-results]")
    # rg/grep convention: 0 = matches, 1 = none; anything else is a search failure.
    if result.get("exit_code") not in (0, 1):
        _write_text(result.get("stderr") or "", stream=sys.stderr)
        return 1
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    result = _call(
        args,
        "read",
        rel_path=args.path,
        start_line=args.start_line,
        end_line=args.end_line,
    )
    if _wants_json(args):
        _print_json(result)
        return 0
    if args.start_line > result["total_lines"]:
        lines_label = "empty"
    else:
        last = min(args.end_line, result["total_lines"])
        lines_label = f"{args.start_line}-{last}"
    print(
        f"# path={result['path']} lines={lines_label} "
        f"total_lines={result['total_lines']} sha256={result['sha256']}"
    )
    content = result["content"]
    if args.line_numbers and content:
        lines = list(io.StringIO(content, newline=""))
        width = len(str(args.start_line + len(lines) - 1))
        content = "".join(
            f"{line_no:>{width}} | {line}"
            for line_no, line in enumerate(lines, args.start_line)
        )
    _write_text(content)
    if result.get("content_truncated"):
        print("[content truncated at output limit; read a narrower line range]")
    return 0


def _print_update(result: dict[str, Any]) -> None:
    print(
        f"ok path={result['path']} bytes_written={result['bytes_written']} "
        f"sha256={result['sha256']} atomic_method={result['atomic_method']}"
    )


def _cmd_write(args: argparse.Namespace) -> int:
    if args.stdin:
        content = _read_stdin_text()
    elif args.from_file is not None:
        content = _read_local_text(args.from_file)
    else:
        content = args.content
    result = _call(
        args,
        "write",
        rel_path=args.path,
        content=content,
        expected_sha256=args.sha256,
        create_only=args.create_only,
    )
    if _wants_json(args):
        _print_json(result)
    else:
        _print_update(result)
    return 0


def _cmd_patch(args: argparse.Namespace) -> int:
    if args.old is not None:
        if args.delete:
            new_text = ""
        elif args.new is not None:
            new_text = args.new
        else:
            raise ClientError("INVALID_ARGUMENT", "--old requires --new or --delete")
        edits: Any = [{"old_text": args.old, "new_text": new_text}]
    else:
        if args.new is not None:
            raise ClientError("INVALID_ARGUMENT", "--new requires --old")
        if args.delete:
            raise ClientError("INVALID_ARGUMENT", "--delete requires --old")
        text = (
            _read_stdin_text()
            if args.stdin
            else _read_local_text(args.edits_file, strip_bom=True)
        )
        try:
            edits = json.loads(text)
        except ValueError:
            edits = None
        if not isinstance(edits, list):
            raise ClientError(
                "INVALID_ARGUMENT",
                'Edits must be a JSON array of {"old_text": ..., "new_text": ...} objects',
            )
    result = _call(
        args, "patch", rel_path=args.path, edits=edits, expected_sha256=args.sha256
    )
    if _wants_json(args):
        _print_json(result)
        return 0
    _print_update(result)
    _write_text(result.get("diff") or "")
    if result.get("diff_truncated"):
        print("[diff truncated]")
    return 0


def _cmd_exec(args: argparse.Namespace) -> int:
    result = _call(
        args, "exec", command=_command_text(args), cwd=args.cwd, timeout=args.timeout
    )
    if _wants_json(args):
        _print_json(result)
    else:
        _print_exec(result)
    return _exit_code(result)


def _cmd_sudo(args: argparse.Namespace) -> int:
    argv = list(args.argv)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        raise ClientError(
            "INVALID_ARGUMENT", "Usage: ghosthand sudo [--cwd .] -- /abs/path [args...]"
        )
    result = _call(args, "sudo", argv=argv, cwd=args.cwd, timeout=args.timeout)
    if _wants_json(args):
        _print_json(result)
    else:
        _print_exec(result)
    return _exit_code(result)


def _cmd_output(args: argparse.Namespace) -> int:
    result = _call(
        args,
        "output",
        output_id=args.output_id,
        stream=args.stream,
        offset=args.offset,
        length=args.length,
    )
    if _wants_json(args):
        _print_json(result)
        return 0
    _write_text(result["content"])
    print(
        f"[stream={result['stream']} offset={result['offset']} next_offset={result['next_offset']} "
        f"cached_chars={result['cached_chars']} total_chars={result['total_chars']}]"
    )
    return 0


def _cmd_job_start(args: argparse.Namespace) -> int:
    result = _call(args, "job_start", command=_command_text(args), cwd=args.cwd)
    if _wants_json(args):
        _print_json(result)
        return 0
    print(f"job_id={result['job_id']} state={result.get('state')} cwd={result.get('cwd')}")
    print(f"[poll: ghosthand job status {result['job_id']} --tail-lines 50]")
    return 0


def _job_tail(args: argparse.Namespace) -> dict[str, Any]:
    result = _call(args, "job_status", job_id=args.job_id, offset=0, length=1)
    available = result["available_chars"]
    offset = max(0, available - _TAIL_WINDOW)
    chunks: list[str] = []
    while offset < available:
        result = _call(args, "job_status", job_id=args.job_id, offset=offset, length=_TAIL_WINDOW)
        if not result["content"]:
            break
        chunks.append(result["content"])
        offset = result["next_offset"]
    lines = "".join(chunks).splitlines(keepends=True)
    result["content"] = "".join(lines[-args.tail_lines :]) if args.tail_lines else ""
    return result


def _cmd_job_status(args: argparse.Namespace) -> int:
    if args.tail_lines is not None:
        if args.tail_lines < 0:
            raise ClientError("INVALID_ARGUMENT", "--tail-lines must be >= 0")
        result = _job_tail(args)
    else:
        result = _call(
            args, "job_status", job_id=args.job_id, offset=args.offset, length=args.length
        )
    if _wants_json(args):
        _print_json(result)
        return 0
    _write_text(result.get("content") or "")
    truncated = " log_truncated=true" if result.get("log_truncated") else ""
    print(
        f"[job_id={result['job_id']} state={result.get('state')} exit_code={result.get('exit_code')} "
        f"next_offset={result.get('next_offset')} available_chars={result.get('available_chars')}{truncated}]"
    )
    return 0


def _cmd_job_kill(args: argparse.Namespace) -> int:
    result = _call(args, "job_kill", job_id=args.job_id)
    if _wants_json(args):
        _print_json(result)
    else:
        print(
            f"job_id={result['job_id']} state={result.get('state')} exit_code={result.get('exit_code')}"
        )
    return 0


def _cmd_job_list(args: argparse.Namespace) -> int:
    result = _call(
        args, "job_list", max_results=args.max_results, state=args.state
    )
    if _wants_json(args):
        _print_json(result)
        return 0
    jobs = result["jobs"]
    if not jobs:
        print("(no jobs)")
        return 0
    for item in jobs:
        exit_text = "-" if item.get("exit_code") is None else str(item["exit_code"])
        duration = item.get("duration_ms")
        duration_text = "-" if duration is None else f"{duration}ms"
        cmd = item.get("command")
        if isinstance(cmd, str):
            preview = " ".join(cmd.split())
            if len(preview) > 80:
                preview = preview[:77] + "..."
        else:
            preview = "-"
        print(
            f"{item['job_id']}  {item['state']:<7}  exit={exit_text:<4}  "
            f"{duration_text:>8}  {preview}"
        )
    if result.get("truncated"):
        print(
            f"[truncated at {len(jobs)} of {result.get('total_jobs', len(jobs))} jobs; raise --max-results]"
        )
    return 0


def _cmd_job_prune(args: argparse.Namespace) -> int:
    if args.prune_all and (args.keep is not None or args.older_than_days is not None):
        raise ClientError(
            "INVALID_ARGUMENT",
            "--all cannot be combined with --keep or --older-than-days",
        )
    result = _call(
        args,
        "job_prune",
        keep=args.keep,
        older_than_days=args.older_than_days,
        prune_all=args.prune_all,
    )
    if _wants_json(args):
        _print_json(result)
        return 0
    print(
        f"pruned={result['pruned_count']} kept={result['kept_count']} "
        f"running={result['running_count']} freed_bytes={result['freed_bytes']}"
    )
    return 0


def _daemon_request(action: str) -> Any:
    try:
        return request(action, start=False)
    except ClientError as exc:
        if exc.error_code == "DAEMON_NOT_RUNNING":
            return None
        raise


def _cmd_daemon(args: argparse.Namespace) -> int:
    if args.daemon_command == "run":
        from .daemon import main as run_daemon

        return run_daemon()
    result = _daemon_request(f"daemon.{args.daemon_command}")
    if _wants_json(args):
        _print_json({"running": False} if result is None else {"running": True, **result})
        return 0
    if result is None:
        print("daemon not running")
    elif args.daemon_command == "status":
        print(
            f"running pid={result['pid']} port={result['port']} uptime={result['uptime_seconds']}s "
            f"idle_timeout={result['idle_timeout_seconds']}s config={result['config_path']}"
        )
        for session in result["sessions"]:
            sudo = "on" if session["sudo_enabled"] else "off"
            print(f"  {session['project_dir']}  target={session['target']}  sudo={sudo}")
    elif args.daemon_command == "stop":
        print("daemon stopped")
    else:
        print(f"daemon reloaded: closed {result['closed_sessions']} session(s)")
    return 0


def _emit_report(args: argparse.Namespace, reports: list[dict[str, Any]]) -> None:
    if _wants_json(args):
        _print_json(reports[0] if len(reports) == 1 else reports)
    else:
        for report in reports:
            print(report["message"])


def _cmd_install(args: argparse.Namespace) -> int:
    global_skills = skill.global_skills_dir()
    if args.with_skill:
        # Fail on Skill conflicts before touching ~/.local/bin or the user PATH.
        skill.preflight_install(global_skills, force=args.force)
    reports = [installer.install()]
    if args.with_skill:
        reports.append(skill.install(global_skills, force=args.force))
    _emit_report(args, reports)
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    _emit_report(args, [installer.uninstall()])
    return 0


def _cmd_skill(args: argparse.Namespace) -> int:
    if args.dir is not None:
        skills_dir = Path(args.dir).absolute()
    elif args.project is not None:
        skills_dir = skill.project_skills_dir(Path(args.project).absolute())
    else:
        skills_dir = skill.global_skills_dir()
    if args.skill_command == "install":
        report = skill.install(skills_dir, force=args.force)
    elif args.skill_command == "status":
        report = skill.status(skills_dir)
    else:
        report = skill.uninstall(skills_dir)
    _emit_report(args, [report])
    return 0


def build_parser() -> argparse.ArgumentParser:
    # Shared options with SUPPRESS defaults so they work before or after the subcommand
    # without a subparser resetting a value given earlier.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-C",
        "--project-dir",
        metavar="DIR",
        default=argparse.SUPPRESS,
        help="local project directory; .ghosthand.env is searched upward from it (default: .)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the raw structured JSON result",
    )
    parser = argparse.ArgumentParser(
        prog="ghosthand",
        parents=[common],
        description="Operate a remote SSH / local WSL project configured by .ghosthand.env "
        "through a background session daemon.",
        epilog="Run `ghosthand <command> --help` for command options.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    def add(
        group: Any,
        name: str,
        summary: str,
        handler: Callable[[argparse.Namespace], int] | None = None,
    ) -> argparse.ArgumentParser:
        sub = group.add_parser(name, parents=[common], help=summary, description=summary)
        if handler is not None:
            sub.set_defaults(handler=handler)
        return sub

    def add_command_input(sub: argparse.ArgumentParser) -> None:
        mode = sub.add_mutually_exclusive_group()
        mode.add_argument(
            "--stdin", action="store_true", help="read the shell command from stdin"
        )
        mode.add_argument(
            "--argv",
            action="store_true",
            help="treat trailing words as an argv vector and POSIX-quote each word",
        )
        sub.add_argument(
            "--cwd", default=".", help="remote working directory relative to the project root"
        )
        sub.add_argument(
            "command",
            nargs=argparse.REMAINDER,
            help="shell command (put options before it; words are joined with spaces unless --argv is set)",
        )

    sub = add(commands, "ls", "List a remote directory", _cmd_ls)
    sub.add_argument("path", nargs="?", default=".")
    sub.add_argument("--max-entries", type=int, default=100)

    sub = add(commands, "search", "Search literal text with rg / git grep", _cmd_search)
    sub.add_argument("pattern")
    sub.add_argument("sub_path", nargs="?", default=".")
    sub.add_argument("--max-results", type=int, default=50)
    sub.add_argument("--include-hidden", action="store_true")

    sub = add(commands, "read", "Read a line range with full-file sha256", _cmd_read)
    sub.add_argument("path")
    sub.add_argument("--start-line", type=int, default=1)
    sub.add_argument("--end-line", type=int, default=200)
    sub.add_argument(
        "-n",
        "--line-numbers",
        action="store_true",
        help="prefix each line with its 1-based line number (text output)",
    )

    sub = add(commands, "write", "Atomically write a whole UTF-8 file", _cmd_write)
    sub.add_argument("path")
    source = sub.add_mutually_exclusive_group(required=True)
    source.add_argument("--stdin", action="store_true", help="read content from stdin")
    source.add_argument("--from-file", metavar="LOCAL_PATH", help="read content from a local file")
    source.add_argument("--content", metavar="TEXT", help="inline content (short text only)")
    guard = sub.add_mutually_exclusive_group()
    guard.add_argument("--sha256", help="expected current sha256 (optimistic lock)")
    guard.add_argument("--create-only", action="store_true", help="fail if the file exists")

    sub = add(commands, "patch", "Apply exact unique text replacements", _cmd_patch)
    sub.add_argument("path")
    sub.add_argument("--sha256", required=True, help="current sha256 from `ghosthand read`")
    edits = sub.add_mutually_exclusive_group(required=True)
    edits.add_argument("--stdin", action="store_true", help="read a JSON edits array from stdin")
    edits.add_argument("--edits-file", metavar="LOCAL_PATH", help="read a JSON edits array from a local file")
    edits.add_argument("--old", metavar="TEXT", help="single edit: exact text to replace (with --new or --delete)")
    replacement = sub.add_mutually_exclusive_group()
    replacement.add_argument("--new", metavar="TEXT", help="single edit: replacement text")
    replacement.add_argument(
        "--delete",
        action="store_true",
        help="single edit: delete --old text (equivalent to --new '')",
    )

    sub = add(commands, "exec", "Run a non-interactive shell command", _cmd_exec)
    sub.add_argument("--timeout", type=int, default=30, help="seconds (default: 30)")
    add_command_input(sub)

    sub = add(commands, "output", "Page through truncated exec output", _cmd_output)
    sub.add_argument("output_id")
    sub.add_argument("--stream", choices=("stdout", "stderr"), default="stdout")
    sub.add_argument("--offset", type=int, default=0)
    sub.add_argument("--length", type=int)

    job = add(commands, "job", "Manage persistent background jobs")
    jobs = job.add_subparsers(dest="job_command", required=True, metavar="<action>")
    add_command_input(add(jobs, "start", "Start a background job (never retried)", _cmd_job_start))
    sub = add(jobs, "status", "Show job state and log page", _cmd_job_status)
    sub.add_argument("job_id")
    sub.add_argument("--offset", type=int, default=0)
    sub.add_argument("--length", type=int)
    sub.add_argument("--tail-lines", type=int, metavar="N", help="show only the last N log lines")
    sub = add(jobs, "kill", "Terminate a job's process group", _cmd_job_kill)
    sub.add_argument("job_id")
    sub = add(jobs, "list", "List background jobs for the current project", _cmd_job_list)
    sub.add_argument(
        "--state",
        choices=("all", "running", "finished"),
        default="all",
        help="filter by job state (default: all)",
    )
    sub.add_argument("--max-results", type=int, default=50)
    sub = add(
        jobs,
        "prune",
        "Remove finished background job records (default: keep newest 20; running jobs are never deleted)",
        _cmd_job_prune,
    )
    sub.add_argument(
        "--keep",
        type=int,
        metavar="N",
        help="keep at most the newest N finished jobs (default: 20 when --older-than-days is unset)",
    )
    sub.add_argument(
        "--older-than-days",
        type=float,
        metavar="DAYS",
        help="remove finished jobs older than DAYS days",
    )
    sub.add_argument(
        "--all",
        dest="prune_all",
        action="store_true",
        help="remove all finished jobs (mutually exclusive with --keep/--older-than-days; running jobs are never deleted)",
    )

    sub = add(commands, "sudo", "Run one command as root after desktop approval", _cmd_sudo)
    sub.add_argument("--cwd", default=".")
    sub.add_argument("--timeout", type=int, default=30)
    sub.add_argument("argv", nargs=argparse.REMAINDER, help="-- /abs/path [args...]")

    # Dispatched before argparse in main(); registered here so it appears in --help.
    commands.add_parser(
        "init",
        add_help=False,
        help="Create .ghosthand.env, AGENTS.md, .gitignore (see `ghosthand init --help`)",
    )

    daemon = add(commands, "daemon", "Inspect or control the background daemon", _cmd_daemon)
    daemon.add_argument("daemon_command", choices=("status", "stop", "reload", "run"))

    sub = add(commands, "install", "Put the ghosthand launcher on the user PATH", _cmd_install)
    sub.add_argument("--with-skill", action="store_true", help="also install the global Skill")
    sub.add_argument("--force", action="store_true", help="overwrite a modified global Skill")
    add(commands, "uninstall", "Stop the daemon and remove the global launcher", _cmd_uninstall)

    sub = add(commands, "skill", "Manage the ghosthand Agent Skill", _cmd_skill)
    sub.add_argument("skill_command", choices=("install", "status", "uninstall"))
    scope = sub.add_mutually_exclusive_group()
    scope.add_argument(
        "-g", "--global", dest="global_scope", action="store_true",
        help="~/.agents/skills (default)",
    )
    scope.add_argument(
        "--project", nargs="?", const=".", metavar="DIR",
        help="<DIR>/.agents/skills (default DIR: .)",
    )
    scope.add_argument("--dir", metavar="PATH", help="custom skills directory: <PATH>/ghosthand/SKILL.md")
    sub.add_argument("--force", action="store_true", help="overwrite a modified Skill on install")
    return parser


def _skip_global_options(argv: list[str]) -> list[str]:
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in ("-C", "--project-dir"):
            index += 2
        elif token == "--json" or token.startswith("--project-dir=") or (
            token.startswith("-C") and len(token) > 2
        ):
            index += 1
        else:
            break
    return argv[index:]


def _fail(args: argparse.Namespace | None, exc: ClientError) -> int:
    if args is not None and _wants_json(args):
        _print_json(exc.payload(), stream=sys.stderr)
    else:
        print(f"ERROR [{exc.error_code}]: {exc}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point for `ghosthand`."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        # Remote text may not fit a legacy console/pipe code page; escape instead of crashing.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    rest = _skip_global_options(arguments)
    if rest[:1] == ["init"]:
        if arguments[:1] != ["init"]:
            # init has its own target_dir; silently ignoring -C would write into cwd.
            return _fail(
                None,
                ClientError(
                    "INVALID_ARGUMENT",
                    "Global options are not supported with init; "
                    "use `ghosthand init <ssh|wsl> [target_dir]`",
                ),
            )
        from .init import main as init_main

        return init_main(rest[1:], prog="ghosthand init")
    try:
        args = build_parser().parse_args(arguments)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    try:
        return args.handler(args)
    except ClientError as exc:
        return _fail(args, exc)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
