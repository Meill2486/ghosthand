"""Bounded, ANSI-stripped, credential-redacted stream collectors and output paging cache."""

from __future__ import annotations

import asyncio
import errno
import inspect
import io
import re
from typing import Any, Literal
from uuid import uuid4

from .errors import GhosthandError

_OUTPUT_CAPTURE_CHARS = 200_000
_OUTPUT_CACHE_SIZE = 8
_FRAME_LIMIT = 64 * 1024
_STDIN_CHUNK_CHARS = 16_384
OUTPUT_PAGE_CHARS = 8_000
_PRIVATE_KEY_BEGIN = re.compile(
    r"-----BEGIN ([A-Z0-9 -]{0,64}PRIVATE KEY(?: BLOCK)?)-----"
)
_CREDENTIAL_PREFIX = re.compile(
    r"(?<=[^a-z0-9])(?:bearer[ \t]|(?:aws_secret_access_key|openai_api_key|"
    r"""anthropic_api_key|github_token|password|secret(?:_key)?)['"]?[ \t]*[:=])""",
    re.IGNORECASE | re.ASCII,
)


class OutputBuffer:
    """Bounded stream collector keeping head (40%) and tail (60%) when truncated."""

    def __init__(self, limit: int):
        self.limit = limit
        self.total = 0
        self.head = ""
        self.tail = ""

    def append(self, chunk: str) -> None:
        self.total += len(chunk)
        remaining = self.limit - len(self.head)
        self.head += chunk[:remaining]
        self.tail = (self.tail + chunk)[-self.limit :]

    def _align_head(self, budget: int) -> int:
        if budget <= 0:
            return 0
        idx = self.head.rfind("\n", 0, budget)
        return idx + 1 if idx >= 0 else budget

    def _align_tail(self, budget: int) -> int:
        if budget <= 0:
            return 0
        if budget < len(self.tail) and self.tail[-budget - 1] == "\n":
            return budget
        tail_slice = self.tail[-budget:]
        idx = tail_slice.find("\n")
        if idx >= 0 and idx + 1 < len(tail_slice):
            return len(tail_slice) - (idx + 1)
        return budget

    def _split(self) -> tuple[int, int, str, int]:
        omitted = self.total - self.limit
        # Iterate to a fixed point because formatting the omitted digit count changes marker length.
        while True:
            marker = f"\n[... {omitted} characters omitted ...]\n"
            kept = max(0, self.limit - len(marker))
            if omitted == self.total - kept:
                break
            omitted = self.total - kept
        head_budget = kept * 2 // 5
        tail_budget = kept - head_budget
        head_size = self._align_head(head_budget)
        tail_size = self._align_tail(tail_budget)
        omitted = self.total - head_size - tail_size
        marker = f"\n[... {omitted} characters omitted ...]\n"
        while head_size + len(marker) + tail_size > self.limit and (
            head_size or tail_size
        ):
            overflow = head_size + len(marker) + tail_size - self.limit
            if tail_size >= overflow:
                tail_size = self._align_tail(tail_size - overflow)
            elif head_size >= overflow:
                head_size = self._align_head(head_size - overflow)
            else:
                head_size = 0
                tail_size = 0
            omitted = self.total - head_size - tail_size
            marker = f"\n[... {omitted} characters omitted ...]\n"
        return head_size, omitted, marker, tail_size

    def omitted_range(self) -> tuple[int, int] | None:
        if self.total <= self.limit:
            return None
        head_size, omitted, _, _ = self._split()
        return head_size, head_size + omitted

    def display(self) -> str:
        if self.total <= self.limit:
            return self.head
        head_size, _, marker, tail_size = self._split()
        tail_text = self.tail[-tail_size:] if tail_size else ""
        return self.head[:head_size] + marker + tail_text


class RedactedOutputBuffer(OutputBuffer):
    """Filter private key blocks and credential lines before collecting output."""

    def __init__(self, limit: int):
        super().__init__(limit)
        self._pending = ""
        self._key_end = ""
        self._context: str | None = "\n"
        self._hide_line = False
        self._escape: str = ""

    def _plain_text(self, chunk: str) -> str:
        # Strip ANSI CSI/OSC/ESC sequences across chunk boundaries so escape codes cannot disguise secrets.
        if not self._escape and not re.search(r"[\x1b\x07\x08\x9b\x9d]", chunk):
            return chunk
        visible: list[str] = []
        for char in chunk:
            if char in "\r\n":
                self._escape = ""
            elif self._escape in ("osc", "osc-esc"):
                if char in "\a\x9c" or (self._escape == "osc-esc" and char == "\\"):
                    self._escape = ""
                else:
                    self._escape = "osc-esc" if char == "\x1b" else "osc"
                continue
            elif char == "\x1b":
                self._escape = "esc"
                continue
            elif char == "\x9b" or (self._escape == "esc" and char == "["):
                self._escape = "csi"
                continue
            elif char == "\x9d" or (self._escape == "esc" and char == "]"):
                self._escape = "osc"
                continue
            elif self._escape in ("esc", "intermediate") and " " <= char <= "~":
                self._escape = "intermediate" if char <= "/" else ""
                continue
            elif self._escape == "csi" and " " <= char <= "~":
                if char >= "@":
                    self._escape = ""
                continue
            else:
                self._escape = ""
                if char in "\a\b":
                    continue
            visible.append(char)
        return "".join(visible)

    def _append_visible(self, text: str) -> None:
        super().append(text)

    def _filter_credentials(self, text: str) -> None:
        visible: list[str] = []
        for part in re.finditer(r"[^\r\n]+|[\r\n]+", text):
            segment = part[0]
            if segment[0] in "\r\n":
                visible.append(segment)
                self._context = "\n"
                self._hide_line = False
                continue
            if self._hide_line:
                continue
            if self._context is not None:
                data = self._context + segment
                match = _CREDENTIAL_PREFIX.search(data)
                if match is None:
                    visible.append(segment)
                    # Keep a full field name and its boundary, even across runs of spaces.
                    compact = re.sub(r"[ \t]+", " ", data)
                    self._context = compact[-32:]
                    continue
                prefix_end = match.end() - len(self._context)
                visible.append(segment[:prefix_end])
                segment = segment[prefix_end:]
                self._context = None  # The prefix is complete; wait for a value.
            value = segment.lstrip()
            visible.append(segment[: len(segment) - len(value)])
            if value:
                visible.append("[REDACTED]")
                self._hide_line = True
        self._append_visible("".join(visible))

    def append(self, chunk: str, *, final: bool = False) -> None:
        data = self._pending + self._plain_text(chunk)
        start = 0
        while start < len(data):
            if self._key_end:
                end = data.find(self._key_end, start)
                if end < 0:
                    break
                start = end + len(self._key_end)
                self._key_end = ""
            else:
                match = _PRIVATE_KEY_BEGIN.search(data, start)
                if match is None:
                    break
                self._filter_credentials(
                    data[start : match.start()] + "[REDACTED PRIVATE KEY]"
                )
                # Suppress everything until the matching PEM END banner so multiline private keys never leak.
                self._key_end = f"-----END {match[1]}-----"
                start = match.end()

        # Retain enough characters to recognize an armor marker split across reads.
        end = len(data) if final else max(start, len(data) - 100)
        if not self._key_end:
            self._filter_credentials(data[start:end])
        self._pending = data[end:]


class TerminalOutputBuffer(RedactedOutputBuffer):
    """Collapse CR redraws after redaction so discarded frames cannot hide a key header."""

    def __init__(self, limit: int):
        super().__init__(limit)
        self._frame: io.StringIO = io.StringIO()
        self._cr: bool = False
        self._streaming: bool = False

    def _emit(self, text: str) -> None:
        super()._append_visible(text)

    def _append_visible(self, text: str) -> None:
        committed: list[str] = []
        # Buffer each line until '\n'; a standalone '\r' discards the uncommitted frame (progress-bar redraw).
        for match in re.finditer(r"[^\r\n]+|[\r\n]", text):
            part = match[0]
            if part == "\n":
                committed.extend((self._frame.getvalue(), "\r\n" if self._cr else "\n"))
                self._frame = io.StringIO()
                self._streaming = self._cr = False
            elif part == "\r":
                self._cr = True
            else:
                if self._cr:
                    if self._streaming:
                        committed.append("\n")
                    self._frame = io.StringIO()
                    self._streaming = self._cr = False
                # shortcut: stream oversized frames intact, increase the bound for larger redraws.
                if (
                    not self._streaming
                    and self._frame.tell() + len(part) > _FRAME_LIMIT
                ):
                    committed.append(self._frame.getvalue())
                    self._frame = io.StringIO()
                    self._streaming = True
                if self._streaming:
                    committed.append(part)
                else:
                    self._frame.write(part)
        self._emit("".join(committed))

    def append(self, chunk: str, *, final: bool = False) -> None:
        super().append(chunk, final=final)
        if final:
            self._emit(self._frame.getvalue())
            self._frame = io.StringIO()


class PagedOutputBuffer(TerminalOutputBuffer):
    """TerminalOutputBuffer that also captures up to 200k redacted chars for ssh_output paging."""

    def __init__(self, limit: int):
        super().__init__(limit)
        self.capture = io.StringIO()

    def _emit(self, text: str) -> None:
        super()._emit(text)
        remaining = _OUTPUT_CAPTURE_CHARS - self.capture.tell()
        self.capture.write(text[:remaining])


def _is_peer_closed_pipe(exc: BaseException) -> bool:
    if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
        return True
    return isinstance(exc, OSError) and (
        exc.errno in (errno.EPIPE, errno.ECONNRESET)
        or getattr(exc, "winerror", None) in (109, 232)
    )


async def drain_stream(stream: Any) -> None:
    """Await stream.drain() when provided by the backend writer (AsyncSSH / WSL)."""
    drain = getattr(stream, "drain", None)
    if callable(drain):
        awaited = drain()
        if inspect.isawaitable(awaited):
            await awaited


async def collect_streams(
    process,
    stdout: OutputBuffer,
    stderr: OutputBuffer,
    *,
    stdin_data: str | None = None,
) -> int | None:
    # Drain stdout/stderr (and optionally feed stdin) concurrently to avoid pipe deadlocks before process exit.
    async def drain(reader, output):
        while chunk := await reader.read(8192):
            output.append(chunk)

    async def feed(data: str) -> None:
        # Ignore peer pipe close if the remote command exits without consuming all of stdin.
        try:
            for offset in range(0, len(data), _STDIN_CHUNK_CHARS):
                process.stdin.write(data[offset : offset + _STDIN_CHUNK_CHARS])
                await drain_stream(process.stdin)
            process.stdin.write_eof()
        except OSError as exc:
            if not _is_peer_closed_pipe(exc):
                raise

    tasks: list[asyncio.Task[Any]] = [
        asyncio.create_task(drain(process.stdout, stdout)),
        asyncio.create_task(drain(process.stderr, stderr)),
    ]
    if stdin_data is not None:
        tasks.append(asyncio.create_task(feed(stdin_data)))
    try:
        await asyncio.gather(*tasks)
        await process.wait_closed()
        return process.returncode
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class OutputCache:
    """In-memory FIFO cache of recent oversized ssh_exec outputs for paginated ssh_output reads."""

    def __init__(self):
        self._entries: dict[
            str, dict[str, tuple[str, int, tuple[int, int] | None]]
        ] = {}

    def store(self, streams: dict[str, PagedOutputBuffer]) -> str:
        # shortcut: fixed 8-entry in-memory FIFO cache, switch to LRU or disk-backed storage if long-lived sessions need deeper history.
        if len(self._entries) >= _OUTPUT_CACHE_SIZE:
            del self._entries[next(iter(self._entries))]
        output_id = uuid4().hex
        self._entries[output_id] = {
            name: (stream.capture.getvalue(), stream.total, stream.omitted_range())
            for name, stream in streams.items()
        }
        return output_id

    def page(
        self,
        output_id: str,
        stream: Literal["stdout", "stderr"],
        offset: int,
        length: int,
        limit: int,
        *,
        omitted_only: bool = False,
    ) -> dict[str, Any]:
        if offset < 0 or length < 1:
            raise GhosthandError(
                "INVALID_ARGUMENT", "Expected offset >= 0 and length >= 1"
            )
        entry = self._entries.get(output_id)
        if entry is None:
            raise GhosthandError(
                "OUTPUT_NOT_FOUND", "Output ID is unknown or no longer cached"
            )
        content, total, omitted_range = entry[stream]
        if omitted_only:
            if omitted_range is None:
                return {
                    "stream": stream,
                    "offset": offset,
                    "content": "",
                    "next_offset": None,
                    "cached_chars": len(content),
                    "total_chars": total,
                    "omitted_only": True,
                }
            omitted_start, omitted_end = omitted_range
            start = max(offset, omitted_start)
            stop = min(len(content), omitted_end)
        else:
            start = offset
            stop = len(content)

        page_chars = min(length, limit)
        if start >= stop:
            chunk = ""
            next_offset: int | None = None
        else:
            raw_end = min(start + page_chars, stop)
            if raw_end < stop:
                last_nl = content.rfind("\n", start, raw_end)
                end = last_nl + 1 if last_nl >= start else raw_end
            else:
                end = raw_end
            chunk = content[start:end]
            next_offset = end if end < stop else None

        payload: dict[str, Any] = {
            "stream": stream,
            "offset": start,
            "content": chunk,
            "next_offset": next_offset,
            "cached_chars": len(content),
            "total_chars": total,
        }
        if omitted_range is not None:
            payload["omitted_start"] = omitted_range[0]
            payload["omitted_end"] = omitted_range[1]
        if omitted_only:
            payload["omitted_only"] = True
        return payload
