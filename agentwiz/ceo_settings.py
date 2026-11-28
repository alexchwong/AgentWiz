"""CEO model settings: six role rows and two limits, kept in the private `.env` file.

The file holds two namespaces of literal `NAME=value` lines (never evaluated):

    AGENTWIZ_CEO_DEFAULT_<ROLE>_<SOURCE|MODEL|CLASS>, AGENTWIZ_CEO_DEFAULT_<ATTEMPTS|SECONDS>   owner-edited
    AGENTWIZ_CEO_SAVED_<ROLE>_<SOURCE|MODEL|CLASS>,   AGENTWIZ_CEO_SAVED_<ATTEMPTS|SECONDS>     written by Save

Save rewrites only the SAVED lines. Every other line, including the OpenRouter key, comments and the DEFAULT
lines, is kept byte for byte. Messages and codes name a line or a setting, never a value.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import roles, server_config

CLASSES = ("Limited", "Standard", "Strong", "Unknown")
SOURCES = ("openrouter", "lmstudio", "openai_compat")
SOURCE_LABELS = {"openrouter": "OpenRouter", "lmstudio": "LM Studio", "openai_compat": "llama-server"}
ROLES = tuple(roles.CHAT_MODELS)
ROLE_LABELS = {"fast": "Fast", "chat_reader": "Reader", "chat_writer": "Writer", "reasoning": "Reasoning",
               "chat_code": "Code", "chat_verifier": "Verifier"}
ATTEMPTS = (1, 20, 12)          # low, high, shipped default
SECONDS = (1, 1800, 300)
MODEL_LIMIT = 200
PREFIX = "AGENTWIZ_CEO_"
FIELDS = ("SOURCE", "MODEL", "CLASS")
HEADER = "# CEO settings saved by AgentWiz; this block is rewritten on Save. Owner defaults go in their own lines (see .env.example)."
_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)")
_PLAIN = re.compile(r"[A-Za-z0-9._:/@+\-]+")


class EnvError(Exception):
    """A problem with the settings file. `code` is a fixed word; no message carries a value."""

    def __init__(self, code, detail=""):
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Row:
    role: str
    source: str
    model: str
    cls: str

    def public(self):
        return {"role": self.role, "label": ROLE_LABELS[self.role], "source": self.source, "model": self.model,
                "class": self.cls}


@dataclass(frozen=True)
class Config:
    rows: tuple
    attempts: int
    seconds: int

    def public(self):
        return {"rows": [row.public() for row in self.rows], "attempts": self.attempts, "seconds": self.seconds}


@dataclass
class Loaded:
    revision: str
    problem: str | None = None
    detail: str = ""
    lines: list = field(default_factory=list)
    saved: dict = field(default_factory=dict)       # role -> (source, model, class) / "attempts" / "seconds"
    defaults: dict = field(default_factory=dict)
    exists: bool = False


def revision_of(raw: bytes) -> str:
    return "ceo-" + hashlib.sha256(raw).hexdigest()[:24]


def key_names():
    for scope in ("DEFAULT", "SAVED"):
        for role in ROLES:
            for name in FIELDS:
                yield f"{PREFIX}{scope}_{role.upper()}_{name}"
        yield f"{PREFIX}{scope}_ATTEMPTS"
        yield f"{PREFIX}{scope}_SECONDS"


KNOWN = frozenset(key_names())


def encode_value(value: str) -> str:
    return value if _PLAIN.fullmatch(value) else '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def decode_value(text: str) -> str:
    text = text.rstrip()
    if not text.startswith('"'):
        if text != text.strip() or '"' in text:
            raise ValueError
        return text
    out, index = [], 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 1
            if index >= len(text) or text[index] not in '\\"':
                raise ValueError
            out.append(text[index])
        elif char == '"':
            if text[index + 1:].strip():
                raise ValueError
            return "".join(out)
        else:
            out.append(char)
        index += 1
    raise ValueError


def valid_model(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MODEL_LIMIT and value == value.strip()
            and value.isprintable())


def valid_integer(value, limits) -> bool:
    return type(value) is int and limits[0] <= value <= limits[1]


def validate_rows(rows, attempts, seconds):
    """The Config for a complete draft, or EnvError("invalid_settings") naming the field."""
    if not isinstance(rows, list) or len(rows) != len(ROLES):
        raise EnvError("invalid_settings", "rows")
    out = {}
    for item in rows:
        if not isinstance(item, dict) or set(item) != {"role", "source", "model", "class"}:
            raise EnvError("invalid_settings", "rows")
        role = item["role"]
        if role not in ROLES or role in out:
            raise EnvError("invalid_settings", "role")
        if item["source"] not in SOURCES:
            raise EnvError("invalid_settings", f"{role} source")
        if not valid_model(item["model"]):
            raise EnvError("invalid_settings", f"{role} model")
        if item["class"] not in CLASSES:
            raise EnvError("invalid_settings", f"{role} class")
        out[role] = Row(role, item["source"], item["model"], item["class"])
    if not valid_integer(attempts, ATTEMPTS):
        raise EnvError("invalid_settings", "attempts")
    if not valid_integer(seconds, SECONDS):
        raise EnvError("invalid_settings", "seconds")
    ordered = tuple(out[role] for role in ROLES)
    identity = {}
    for row in ordered:
        if identity.setdefault((row.source, row.model), row.cls) != row.cls:
            raise EnvError("class_conflict", row.role)
    return Config(ordered, attempts, seconds)


def parse(raw: bytes) -> Loaded:
    """Read the lines of the file. A malformed line or recognised key makes the CEO settings unusable."""
    loaded = Loaded(revision_of(raw), exists=True)
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        loaded.problem = "env_invalid"
        loaded.detail = "not UTF-8 text"
        return loaded
    loaded.lines = text.splitlines(keepends=True)
    seen = {}
    for number, line in enumerate(loaded.lines, 1):
        body = line.rstrip("\r\n")
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        match = _LINE.fullmatch(body)
        if match is None:
            return _invalid(loaded, f"line {number} is not NAME=value")
        name = match.group(1)
        if not name.startswith(PREFIX):
            continue
        if name not in KNOWN:
            return _invalid(loaded, f"line {number} names an unknown CEO setting")
        if name in seen:
            return _invalid(loaded, f"line {number} repeats {name}")
        try:
            seen[name] = decode_value(match.group(2))
        except ValueError:
            return _invalid(loaded, f"line {number} has an invalid value for {name}")
    for scope, target in (("DEFAULT", loaded.defaults), ("SAVED", loaded.saved)):
        try:
            _collect(scope, seen, target)
        except EnvError as exc:
            return _invalid(loaded, exc.detail)
    return loaded


def _invalid(loaded, detail):
    loaded.problem, loaded.detail = "env_invalid", detail
    loaded.saved, loaded.defaults = {}, {}
    return loaded


def _collect(scope, seen, target):
    for role in ROLES:
        names = [f"{PREFIX}{scope}_{role.upper()}_{name}" for name in FIELDS]
        present = [name for name in names if name in seen]
        if not present:
            continue
        for name in present:
            value = seen[name]
            if (name.endswith("_SOURCE") and value not in SOURCES
                    or name.endswith("_MODEL") and not valid_model(value)
                    or name.endswith("_CLASS") and value not in CLASSES):
                raise EnvError("env_invalid", f"{name} has an invalid value")
        if len(present) == len(names):
            target[role] = tuple(seen[name] for name in names)
    for name, limits in (("ATTEMPTS", ATTEMPTS), ("SECONDS", SECONDS)):
        key = f"{PREFIX}{scope}_{name}"
        if key in seen:
            text = seen[key]
            if not (text.isascii() and text.isdigit() and valid_integer(int(text), limits)):
                raise EnvError("env_invalid", f"{key} has an invalid value")
            target[name.lower()] = int(text)


def render(loaded: Loaded, config: Config) -> bytes:
    """The new file: SAVED lines replaced in place or appended; every other line is kept as it was."""
    wanted = {}
    for row in config.rows:
        for name, value in zip(FIELDS, (row.source, row.model, row.cls)):
            wanted[f"{PREFIX}SAVED_{row.role.upper()}_{name}"] = value
    wanted[f"{PREFIX}SAVED_ATTEMPTS"] = str(config.attempts)
    wanted[f"{PREFIX}SAVED_SECONDS"] = str(config.seconds)
    out, done = [], set()
    for line in loaded.lines:
        match = _LINE.fullmatch(line.rstrip("\r\n"))
        name = match.group(1) if match else None
        if name in wanted:
            ending = line[len(line.rstrip("\r\n")):] or "\n"
            out.append(f"{name}={encode_value(wanted[name])}{ending}")
            done.add(name)
        else:
            out.append(line)
    missing = [name for name in wanted if name not in done]
    if missing:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        if not done and HEADER not in "".join(out):
            out.append(HEADER + "\n")
        out.extend(f"{name}={encode_value(wanted[name])}\n" for name in missing)
    return "".join(out).encode("utf-8")


def resolve(loaded: Loaded, shipped: dict, hint=lambda source, model: "Unknown") -> tuple[Config, Config]:
    """(saved-or-default Config, default Config). Saved beats default beats shipped, per role and per limit."""
    def build(layers):
        rows = []
        for role in ROLES:
            for layer in layers:
                if role in layer:
                    source, model, cls = layer[role]
                    break
            else:
                source, model = shipped[role]
                cls = hint(source, model)
            rows.append(Row(role, source, model, cls))
        limits = []
        for name, limit in (("attempts", ATTEMPTS), ("seconds", SECONDS)):
            limits.append(next((layer[name] for layer in layers if name in layer), limit[2]))
        return Config(tuple(rows), *limits)
    return build((loaded.saved, loaded.defaults)), build((loaded.defaults,))


class Store:
    """The canonical settings file. Reads never raise; writes raise EnvError with a fixed code."""

    def __init__(self, path: Path | None = None, forbidden_roots=()):
        self.path = Path(path) if path is not None else None
        self.forbidden = tuple(forbidden_roots)
        self.lock = threading.Lock()

    def _path(self) -> Path:
        return self.path or server_config.default_env_path()

    def read(self) -> Loaded:
        path = self._path()
        try:
            resolved = path.resolve()
            if any(resolved.is_relative_to(root.resolve()) for root in self.forbidden):
                return Loaded(revision_of(b""), "env_forbidden_location")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return Loaded(revision_of(b""))
        except (OSError, RuntimeError, ValueError):
            return Loaded(revision_of(b""), "env_not_private")
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
                return Loaded(revision_of(b""), "env_not_private")
            if info.st_size > server_config.ENV_LIMIT:
                return Loaded(revision_of(b""), "env_too_large")
            raw = stream.read(server_config.ENV_LIMIT + 1)
        if len(raw) > server_config.ENV_LIMIT:
            return Loaded(revision_of(b""), "env_too_large")
        return parse(raw)

    def write(self, config: Config, expected_revision: str) -> str:
        """Replace the file atomically with `config` as the SAVED block. Returns the new revision."""
        with self.lock:
            loaded = self.read()
            if loaded.problem:
                raise EnvError(loaded.problem, loaded.detail)
            if loaded.revision != expected_revision:
                raise EnvError("ceo_settings_changed")
            data = render(loaded, config)
            if len(data) > server_config.ENV_LIMIT:
                raise EnvError("env_too_large")
            self._replace(data, loaded)
            return revision_of(data)

    def _replace(self, data: bytes, loaded: Loaded):
        path = self._path()
        folder = path.parent
        temporary = folder / f".env-{secrets.token_hex(8)}.tmp"
        try:
            if not folder.exists():
                folder.mkdir(parents=True, mode=0o700)
            info = folder.lstat()
            if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022):
                raise EnvError("env_not_private")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if self.read().revision != loaded.revision:      # compare and swap against external edits
                raise EnvError("ceo_settings_changed")
            os.replace(temporary, path)
            try:
                directory = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        except EnvError:
            raise
        except OSError:
            raise EnvError("env_write_failed") from None
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
