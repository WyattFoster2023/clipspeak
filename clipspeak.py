#!/usr/bin/env python3
"""clipspeak: clean the clipboard and read it aloud through an OpenAI-compatible TTS server.

Audio is requested as raw 24 kHz PCM with streaming on, and handed to the player as each
sentence arrives, so speech starts as soon as the server has the first sentence ready.
Only the Python standard library is required; python-ftfy is used when installed.
"""

from __future__ import annotations

import argparse
import copy
import getpass
import html
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import unicodedata
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

__version__ = "0.1.1"

PROG = "clipspeak"
RATE = 24000  # Kokoro outputs 24 kHz mono s16le
BYTES_PER_SEC = RATE * 2

# --------------------------------------------------------------------------- paths


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / PROG
CONFIG_FILE = CONFIG_DIR / "config.toml"
# The key lives outside ~/.config so a dotfiles manager that owns config.toml never picks it up.
KEY_FILE = _xdg("XDG_DATA_HOME", ".local/share") / PROG / "api-key"
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/{PROG}-{os.getuid()}")
STATE_FILE = RUNTIME_DIR / f"{PROG}.state"

# --------------------------------------------------------------------------- config

DEFAULTS: dict = {
    "url": "http://localhost:8880/v1",
    "model": "kokoro",
    "voice": "af_heart",
    "speed": 1.0,
    "lang": None,
    "volume": None,
    "player": "auto",  # auto | pw-cat | mpv | paplay | a full command reading s16le 24k mono on stdin
    "prebuffer": 0.0,  # seconds of audio to collect before the player starts
    "fast_start": True,  # synthesize the first sentence on its own so audio starts sooner
    "notify": True,
    "timeout": 30.0,
    "api_key": None,
    "api_key_cmd": None,  # e.g. "secret-tool lookup service clipspeak"
    "api_key_file": None,
    "voices": {},  # aliases: name = "voice" or "af_bella(2)+af_sky(1)"
    "server": {  # sent as normalization_options (Kokoro-FastAPI)
        "normalization_options": {"unit_normalization": True, "remove_emoji": True},
    },
    "clean": {},
}


@dataclass
class CleanOptions:
    enabled: bool = True
    urls: str = "drop"  # drop | domain | keep
    footnotes: bool = True  # [1], [citation needed], superscripts
    markdown: bool = True  # **bold**, [text](url), # headings, > quotes, tables
    boilerplate: bool = True  # "Share", "Advertisement", "5 min read", photo credits...
    join_lines: bool = True  # rejoin hard-wrapped lines and split words
    headings: str = "pause"  # pause (add a full stop) | keep | drop
    drop_short: int = 2  # drop unpunctuated lines with fewer words than this (0 = off)
    abbreviations: bool = True  # e.g. / i.e. / etc. / vs.
    max_chars: int = 0  # 0 = no limit; otherwise cut at a sentence boundary
    drop_lines: list[str] = field(default_factory=list)  # extra full-line regexes to drop
    replace: dict[str, str] = field(default_factory=dict)  # regex -> replacement (pronunciations)

    @classmethod
    def from_dict(cls, d: dict) -> "CleanOptions":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        unknown = set(d) - set(known)
        if unknown:
            warn(f"ignoring unknown [clean] keys: {', '.join(sorted(unknown))}")
        return cls(**known)


def warn(msg: str) -> None:
    print(f"{PROG}: {msg}", file=sys.stderr)


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None) -> dict:
    path = path or Path(os.environ.get("CLIPSPEAK_CONFIG") or CONFIG_FILE)
    cfg = copy.deepcopy(DEFAULTS)
    if path.is_file():
        try:
            cfg = deep_merge(DEFAULTS, tomllib.loads(path.read_text()))
        except tomllib.TOMLDecodeError as e:
            die(f"bad config {path}: {e}")
    env = {
        "url": "CLIPSPEAK_URL",
        "voice": "CLIPSPEAK_VOICE",
        "model": "CLIPSPEAK_MODEL",
        "player": "CLIPSPEAK_PLAYER",
    }
    for key, var in env.items():
        if os.environ.get(var):
            cfg[key] = os.environ[var]
    return cfg


# --------------------------------------------------------------------------- text cleaning

# UTF-8 bytes that were decoded as Windows-1252: "â€œ" for a quote, "Ã©" for é.
_CP1252_TAIL = "\x80-\xbf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u0192\u02c6\u02dc" \
    "\u2013\u2014\u2018-\u201e\u2020-\u2022\u2026\u2030\u2039\u203a\u20ac\u2122"
_MOJIBAKE = re.compile(f"[\xc2-\xf4][{_CP1252_TAIL}]{{1,3}}")


def _cp1252_bytes(s: str) -> bytes:
    # Like s.encode("cp1252"), but keeps the five bytes cp1252 leaves undefined (0x81, 0x8d,
    # 0x8f, 0x90, 0x9d); a right double quote's last byte is 0x9d.
    return b"".join(bytes([ord(c)]) if ord(c) < 256 else c.encode("cp1252") for c in s)


def _unmojibake(m: re.Match) -> str:
    s = m.group()
    for n in range(len(s), 1, -1):  # longest prefix that decodes cleanly
        try:
            return _cp1252_bytes(s[:n]).decode("utf-8") + s[n:]
        except UnicodeError:
            continue
    if s.startswith("\u00e2\u20ac"):  # a quote whose last byte was lost along the way
        return '"' + s[2:]
    return s
_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿᠎"), None)
_CHAR_MAP = str.maketrans(
    {
        " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
        " ": " ", " ": " ", "　": " ", "\t": " ",
        "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
        "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
        "«": '"', "»": '"',
        "‐": "-", "‑": "-", "‒": "-", "−": "-",
        "…": "...",
        "•": "\n• ",
    }
)
_LIGATURES = re.compile("[ﬀ-ﬆ]")


def fix_unicode(text: str) -> str:
    try:
        import ftfy  # type: ignore

        text = ftfy.fix_text(text, uncurl_quotes=True, fix_line_breaks=True)
    except ImportError:
        text = _MOJIBAKE.sub(_unmojibake, text)
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", "\n").replace(" ", "\n\n")
    text = unicodedata.normalize("NFC", text)
    text = _LIGATURES.sub(lambda m: unicodedata.normalize("NFKC", m.group()), text)
    text = text.translate(_INVISIBLE).translate(_CHAR_MAP)
    # superscript/subscript digits are almost always footnote marks or units handled elsewhere
    return text


_BOILERPLATE = re.compile(
    r"""^(?:
        share(?:\s+(?:this|on\s+\w+|article|story))?|tweet|pin\s+it|copy\s+link|email|print|save|
        (?:facebook|twitter|x|linkedin|reddit|whatsapp|bluesky|threads|mastodon)|
        advertisement(?:\s*[-–—]\s*scroll\s+to\s+continue)?|sponsored(?:\s+content)?|ad|
        (?:subscribe|sign\s+up|log\s*in|sign\s+in|register)(?:\b.{0,60})?|
        (?:read|see|show|load)\s+(?:more|less|full\s+(?:article|story))\b.{0,40}|
        related(?:\s+(?:articles?|stories|posts|reading|content|topics))?|more\s+from\b.{0,40}|
        recommended(?:\s+for\s+you)?|trending(?:\s+now)?|most\s+(?:popular|read)|
        \d+\s*(?:min(?:ute)?s?|hr|hours?)\s+(?:read|listen)|
        listen\s+to\s+(?:this\s+)?(?:article|story)\b.{0,40}|
        (?:photo|image|picture|illustration|video|graphic)s?(?:\s+(?:credit|by|courtesy))?\s*[:|].{0,120}|
        (?:getty\s+images|reuters|ap\s+photo|afp|shutterstock|unsplash).{0,40}|
        skip\s+to\s+(?:main\s+)?content|jump\s+to\b.{0,40}|back\s+to\s+top|table\s+of\s+contents|
        (?:accept|reject|manage)(?:\s+all)?\s+cookies.{0,60}|we\s+use\s+cookies\b.{0,200}|
        follow\s+(?:us|me)\b.{0,60}|(?:\d+\s+)?(?:comments?|replies|responses)|
        (?:story|article)\s+continues\s+below.{0,40}|loading\.{0,3}|
        (?:updated|published|posted)\s*:?\s*.{0,40}\d{4}.{0,20}|
        (?:last\s+)?(?:updated|edited)\s+.{0,30}\s+ago|
        (?:\d+\s+)?(?:likes?|views?|shares?|claps?)|
        by\s+[\w.'’-]+(?:\s+[\w.'’-]+){0,4}(?:\s*(?:[|·•,]|and)\s*.{0,60})?|
        (?:menu|home|search|close|open|next|previous|prev|top|newsletter|podcasts?|video)
    )\s*[.!:]?$""",
    re.IGNORECASE | re.VERBOSE,
)
_ONLY_SYMBOLS = re.compile(r"^[\W\d_]*$")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+[^\s<>\"')\].,;:!?]", re.IGNORECASE)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)")
_MD_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_REF_DEF = re.compile(r"^\s*\[[^\]]+\]:\s+\S+.*$")
_MD_HEADING = re.compile(r"^#{1,6}\s+")
_MD_QUOTE = re.compile(r"^(?:>\s?)+")
_MD_RULE = re.compile(r"^(?:[-*_=~]\s*){3,}$")
_MD_FENCE = re.compile(r"^\s*(?:```|~~~)")
_MD_EMPH = re.compile(r"(\*\*|__|~~)(?=\S)(.+?)(?<=\S)\1")
_MD_EMPH1 = re.compile(r"(?<![\w*])([*_])(?=\S)([^*_\n]+?)(?<=\S)\1(?![\w*])")
_MD_CODE = re.compile(r"`([^`]*)`")
_HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?/?>")
_FOOTNOTE = re.compile(
    r"\[(?:\d+(?:\s*[,–-]\s*\d+)*|[a-z]|note\s*\d+|citation needed|clarification needed|"
    r"according to whom\?|when\?|who\?|by whom\?|edit|update|dubious\s*[-–—]\s*discuss|"
    r"better source needed|failed verification|needs update)\]",
    re.IGNORECASE,
)
_SUPERSCRIPT = re.compile(r"(?<=[\w.,;:!?)\"'])[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
_CARET_NOTE = re.compile(r"(?<=[\w.,;:!?)\"'])\^\d+")
_BULLET = re.compile(r"^\s*(?:[-*+•◦▪▫‣⁃·●○■□►▸▶➤✓✔–—]|\(?\d{1,3}[.)]|\(?[a-zA-Z][.)])\s+")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_TERMINAL = re.compile(r"[.!?:;…\"')\]]$")
_RANGE_DASH = re.compile(r"(?<=\d)\s*[–—]\s*(?=\d)")
_SPACE = re.compile(r"[ ]{2,}")
_SPACE_BEFORE_PUNCT = re.compile(r"[ ]+([,.;:!?)](?:\s|$))")
_REPEAT_PUNCT = re.compile(r"([!?,;:])\1+")
_DOTS = re.compile(r"\.{4,}")
_EMPTY_PARENS = re.compile(r"\(\s*[,;]?\s*\)|\[\s*\]")
_ABBREVIATIONS = [
    (re.compile(r"\be\.\s?g\.(?=[\s,:]|$)", re.I), "for example"),
    (re.compile(r"\bi\.\s?e\.(?=[\s,:]|$)", re.I), "that is"),
    (re.compile(r"\betc\.(?=\s+[a-z])"), "et cetera"),
    (re.compile(r"\betc\.", re.I), "et cetera."),
    (re.compile(r"\bvs\.?(?=\s)", re.I), "versus"),
    (re.compile(r"\bcf\.(?=\s)", re.I), "compare"),
    (re.compile(r"\bapprox\.(?=\s)", re.I), "approximately"),
]


def _strip_markdown_line(line: str) -> str:
    line = _MD_HEADING.sub("", line)
    line = _MD_QUOTE.sub("", line)
    line = _MD_IMAGE.sub("", line)
    line = _MD_LINK.sub(r"\1", line)
    line = _MD_REF_LINK.sub(r"\1", line)
    line = _MD_CODE.sub(r"\1", line)
    for _ in range(2):
        line = _MD_EMPH.sub(r"\2", line)
    line = _MD_EMPH1.sub(r"\2", line)
    if line.count("|") >= 2:  # table row: read cells as a list
        line = ", ".join(c.strip() for c in line.strip().strip("|").split("|") if c.strip())
    return line


def _strip_urls(line: str, mode: str) -> str:
    if mode == "keep":
        return line
    if mode == "domain":
        def dom(m: re.Match) -> str:
            host = re.sub(r"^(?:https?://)?(?:www\.)?", "", m.group(), flags=re.I).split("/")[0]
            return f"link to {host}"
        return _URL.sub(dom, line)
    line = _URL.sub("", line)
    return re.sub(r"\(\s*(?:link|source|via)?\s*\)", "", line, flags=re.I)


@dataclass
class _Line:
    text: str
    item: bool = False  # list item / table row: never joined to the next line


def clean_text(text: str, opts: CleanOptions | None = None) -> str:
    """Turn copied, messy text into something a TTS model reads naturally."""
    opts = opts or CleanOptions()
    if not opts.enabled:
        return text.strip()

    text = fix_unicode(text)
    if opts.markdown and "<" in text and _HTML_TAG.search(text):
        text = _HTML_TAG.sub(" ", text)
    if "&" in text:
        text = html.unescape(text)

    extra_drop = [re.compile(p, re.I) for p in opts.drop_lines]
    lines: list[_Line | None] = []  # None marks a paragraph break
    in_fence = False
    for raw in text.split("\n"):
        line = raw.strip()
        if opts.markdown and _MD_FENCE.match(line):
            in_fence = not in_fence
            continue
        if not line:
            lines.append(None)
            continue
        if opts.footnotes:  # before markdown, or "[2][note]" reads as a reference link
            line = _FOOTNOTE.sub("", line)
            line = _SUPERSCRIPT.sub("", line)
            line = _CARET_NOTE.sub("", line)
        if opts.markdown and not in_fence:
            if _MD_RULE.match(line) or _TABLE_SEP.match(line) or _MD_REF_DEF.match(line):
                lines.append(None)
                continue
            line = _strip_markdown_line(line)
        line = _strip_urls(line, opts.urls)
        item = False
        m = _BULLET.match(line)
        if m:
            line, item = line[m.end():], True
        line = _EMPTY_PARENS.sub("", line)
        line = _SPACE.sub(" ", line).strip()
        if not line or _ONLY_SYMBOLS.match(line):
            lines.append(None)
            continue
        if opts.boilerplate and _BOILERPLATE.match(line):
            lines.append(None)
            continue
        if any(p.search(line) for p in extra_drop):
            lines.append(None)
            continue
        lines.append(_Line(line, item or "|" in raw))

    # Reflow: rejoin lines that were wrapped mid-sentence, keep real breaks as sentence breaks.
    paras: list[str] = []
    cur = ""
    cur_item = False
    prev_words = 0  # words on the previous physical line; long unpunctuated lines are wraps

    def flush() -> None:
        nonlocal cur
        if cur:
            paras.append(cur)
        cur = ""

    for ln in lines:
        if ln is None:
            flush()
            continue
        if not cur:
            cur, cur_item, prev_words = ln.text, ln.item, len(ln.text.split())
            continue
        continues = ln.text[0].islower() or ln.text[0].isdigit() or ln.text[0] in "(,;"
        joinable = (
            opts.join_lines
            and not ln.item
            and not cur_item
            and not _TERMINAL.search(cur)
            and (continues or prev_words >= 8)
        )
        prev_words = len(ln.text.split())
        if joinable and re.search(r"[a-zA-Z]-$", cur) and ln.text[0].islower():
            cur = cur[:-1] + ln.text  # word split across lines: "exam-" + "ple"
        elif joinable:
            cur = f"{cur} {ln.text}"
        else:
            flush()
            cur, cur_item = ln.text, ln.item
    flush()

    out: list[str] = []
    for p in paras:
        p = _RANGE_DASH.sub(" to ", p)
        if not _TERMINAL.search(p):
            words = len(p.split())
            if opts.drop_short and words < opts.drop_short:
                continue
            if opts.headings == "drop" and words <= 12:
                continue
            if opts.headings == "pause" or words > 12:
                p += "."
        out.append(p)

    text = "\n\n".join(out)
    if opts.abbreviations:
        for pat, rep in _ABBREVIATIONS:
            text = pat.sub(rep, text)
    for pat, rep in opts.replace.items():
        text = re.sub(pat, rep, text)
    text = _DOTS.sub("...", text)
    text = _REPEAT_PUNCT.sub(r"\1", text)
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    text = _SPACE.sub(" ", text)
    text = text.strip()

    if opts.max_chars and len(text) > opts.max_chars:
        cut = text[: opts.max_chars]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
        text = cut[: end + 1] if end > opts.max_chars // 2 else cut
    return text


# --------------------------------------------------------------------------- input


def read_clipboard(primary: bool) -> str:
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        base = ["wl-paste", "--no-newline"] + (["--primary"] if primary else [])
        for extra in (["--type", "text/plain;charset=utf-8"], ["--type", "text"], []):
            r = subprocess.run(base + extra, capture_output=True)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.decode("utf-8", "replace")
        return ""
    for cmd in (
        ["xclip", "-o", "-selection", "primary" if primary else "clipboard"],
        ["xsel", "--primary" if primary else "--clipboard", "--output"],
    ):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
    die("no clipboard tool found (install wl-clipboard)")


# --------------------------------------------------------------------------- notifications

_notify_on = True


def notify(summary: str, body: str = "", urgency: str = "low", ms: int = 3000) -> None:
    if not _notify_on or not shutil.which("notify-send"):
        return
    subprocess.Popen(
        [
            "notify-send", "-a", PROG, "-u", urgency, "-t", str(ms),
            "-h", f"string:x-canonical-private-synchronous:{PROG}",
            "-h", f"string:x-dunst-stack-tag:{PROG}",
            summary, body,
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def die(msg: str, code: int = 1) -> NoReturn:
    warn(msg)
    notify("clipspeak", msg, "critical", 6000)
    sys.exit(code)


# --------------------------------------------------------------------------- api key


def resolve_api_key(cfg: dict, cli_key: str | None) -> str | None:
    if cli_key:
        return cli_key
    for var in ("CLIPSPEAK_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(var):
            return os.environ[var]
    if cfg.get("api_key"):
        return cfg["api_key"]
    if cfg.get("api_key_cmd"):
        r = subprocess.run(cfg["api_key_cmd"], shell=True, capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
        warn(f"api_key_cmd failed (exit {r.returncode})")
    path = Path(os.path.expanduser(cfg["api_key_file"])) if cfg.get("api_key_file") else KEY_FILE
    if path.is_file():
        return path.read_text().strip() or None
    return None


def cmd_key(args: argparse.Namespace) -> int:
    if args.action == "set":
        if args.value == "-" or (args.value is None and not sys.stdin.isatty()):
            key = sys.stdin.readline().strip()
        elif args.value:
            key = args.value.strip()
        else:
            key = getpass.getpass("API key (input hidden): ").strip()
        if not key:
            die("empty key, nothing saved")
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
        os.chmod(KEY_FILE, 0o600)
        print(f"saved to {KEY_FILE} (mode 600)")
    elif args.action == "clear":
        KEY_FILE.unlink(missing_ok=True)
        print("key removed")
    else:
        cfg = load_config(args.config)
        key = resolve_api_key(cfg, None)
        if not key:
            print("no key set (requests are sent without Authorization)")
        else:
            print(f"key in use: {key[:3]}…{key[-3:]} ({len(key)} chars)")
    return 0


# --------------------------------------------------------------------------- http


def api_url(cfg: dict, path: str) -> str:
    base = cfg["url"].rstrip("/")
    if not re.search(r"/v\d+$", base):
        base += "/v1"
    return f"{base}/{path.lstrip('/')}"


def http(cfg: dict, path: str, body: dict | None, key: str | None, timeout: float):
    headers = {"Accept": "*/*", "User-Agent": f"{PROG}/{__version__}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(api_url(cfg, path), data=data, headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code == 401:
            die(f"server wants an API key (401). Set one with: {PROG} key set")
        die(f"server returned {e.code}: {detail}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        die(f"cannot reach {cfg['url']}: {getattr(e, 'reason', e)}")


def cmd_voices(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.url:
        cfg["url"] = args.url
    key = resolve_api_key(cfg, args.api_key)
    with http(cfg, "audio/voices", None, key, cfg["timeout"]) as r:
        data = json.load(r)
    voices = data.get("voices", data.get("data", data))
    rows = []
    for v in voices:
        vid = v if isinstance(v, str) else v.get("id") or v.get("name")
        grade = "" if isinstance(v, str) else (v.get("overall_grade") or "")
        if not args.filter or args.filter.lower() in vid.lower():
            rows.append((vid, grade))
    for alias, target in sorted(cfg.get("voices", {}).items()):
        if not args.filter or args.filter.lower() in alias.lower():
            rows.append((alias, f"alias → {target}"))
    for vid, grade in rows:
        print(f"{vid:<22} {grade}".rstrip())
    return 0


# --------------------------------------------------------------------------- playback state


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def read_state() -> dict | None:
    try:
        st = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not _alive(st.get("pid", 0)):
        STATE_FILE.unlink(missing_ok=True)
        return None
    try:
        if PROG not in Path(f"/proc/{st['pid']}/cmdline").read_bytes().decode(errors="replace"):
            STATE_FILE.unlink(missing_ok=True)
            return None
    except OSError:
        pass
    return st


def write_state(player_pid: int | None) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE_FILE.write_text(json.dumps({"pid": os.getpid(), "player": player_pid}))


def stop_running(quiet: bool = True) -> bool:
    st = read_state()
    if not st:
        return False
    for pid in (st.get("player"), st["pid"]):
        if pid:
            try:
                os.kill(pid, signal.SIGCONT)
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 1.0
    while _alive(st["pid"]) and time.monotonic() < deadline:
        time.sleep(0.02)
    STATE_FILE.unlink(missing_ok=True)
    if not quiet:
        print("stopped")
    return True


def cmd_stop(_args: argparse.Namespace) -> int:
    return 0 if stop_running(quiet=False) else 1


def _is_stopped(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T"
    except (OSError, IndexError):
        return False


def cmd_pause(_args: argparse.Namespace) -> int:
    st = read_state()
    if not st or not st.get("player"):
        warn("nothing playing")
        return 1
    pid = st["player"]
    if _is_stopped(pid):
        os.kill(pid, signal.SIGCONT)
        print("resumed")
    else:
        os.kill(pid, signal.SIGSTOP)
        print("paused")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    st = read_state()
    if not st:
        print("idle")
        return 1
    print("paused" if st.get("player") and _is_stopped(st["player"]) else "playing")
    return 0


# --------------------------------------------------------------------------- players


def player_cmd(choice: str) -> list[str]:
    raw = {
        "pw-cat": ["pw-cat", "--playback", "--raw", "--rate", str(RATE), "--channels", "1",
                   "--format", "s16", "--media-role", "Accessibility", "-"],
        "mpv": ["mpv", "--no-config", "--really-quiet", "--no-video", "--cache=no",
                "--demuxer=rawaudio", "--demuxer-rawaudio-format=s16le",
                f"--demuxer-rawaudio-rate={RATE}", "--demuxer-rawaudio-channels=1",
                "--title=clipspeak", "-"],
        "paplay": ["pacat", "--playback", "--raw", f"--rate={RATE}", "--channels=1",
                   "--format=s16le", "--client-name=clipspeak"],
    }
    if choice == "auto":
        for name in ("pw-cat", "mpv", "paplay"):
            if shutil.which(raw[name][0]):
                return raw[name]
        die("no audio player found (install pipewire-audio or mpv)")
    if choice in raw:
        if not shutil.which(raw[choice][0]):
            die(f"player {raw[choice][0]} not installed")
        return raw[choice]
    return shlex.split(choice)  # custom command reading s16le / 24 kHz / mono on stdin


# --------------------------------------------------------------------------- speak


def build_request(cfg: dict, text: str, voice: str) -> dict:
    body: dict = {
        "model": cfg["model"],
        "input": text,
        "voice": voice,
        "response_format": "pcm",
        "stream": True,
        "speed": float(cfg["speed"]),
    }
    if cfg.get("lang"):
        body["lang_code"] = cfg["lang"]
    if cfg.get("volume") is not None:
        body["volume_multiplier"] = float(cfg["volume"])
    for k, v in (cfg.get("server") or {}).items():
        body[k] = v
    return body


_SENTENCE_END = re.compile(r"(?<=[.!?…:;\"'])\s+(?=[\"'(\[]?[A-Z0-9])")


def split_fast_start(text: str, min_chars: int = 30, max_chars: int = 220) -> list[str]:
    """Split off the opening sentence so it can be synthesized (and heard) on its own.

    The server batches ~175+ tokens before its first audio chunk; one short sentence comes back
    in about a third of that time. The rest is requested as soon as the head is received, and
    since it generates far faster than realtime it is ready before the head finishes playing.
    """
    if len(text) < 2 * min_chars + 40:
        return [text]
    for m in _SENTENCE_END.finditer(text, 0, max_chars + 1):
        if m.start() >= min_chars:
            return [text[: m.start()], text[m.end():]]
    para = text.find("\n\n", min_chars, max_chars)  # heading without a full stop
    if para != -1:
        return [text[:para], text[para + 2:]]
    return [text]


def speak(cfg: dict, parts: list[str], voice: str, key: str | None, save: str | None,
          wait: bool, timing: bool) -> int:
    t0 = time.monotonic()
    t_head = None

    def responses():
        nonlocal t_head
        for part in parts:
            r = http(cfg, "audio/speech", build_request(cfg, part, voice), key, cfg["timeout"])
            t_head = t_head or time.monotonic()
            yield r

    if save:
        pcm = b""
        for resp in responses():
            pcm += resp.read()
            resp.close()
        with wave.open(save, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        print(f"wrote {save} ({len(pcm) / BYTES_PER_SEC:.1f}s)")
        return 0

    cmd = player_cmd(cfg["player"])
    prebuffer = int(float(cfg.get("prebuffer") or 0) * BYTES_PER_SEC)
    # The network side drains the response as fast as the server sends it (Kokoro on a GPU runs
    # far faster than realtime) while a writer thread feeds the player at playback speed. That
    # keeps the HTTP connection short even when playback is long or paused.
    chunks: queue.Queue[bytes | None] = queue.Queue()
    st: dict = {"player": None, "t_first": None}

    def writer() -> None:
        while (chunk := chunks.get()) is not None:
            if st["player"] is None:
                st["player"] = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                st["t_first"] = time.monotonic()
                write_state(st["player"].pid)
            try:
                st["player"].stdin.write(chunk)
                st["player"].stdin.flush()
            except (BrokenPipeError, ValueError):
                return  # player was stopped
        if st["player"]:
            try:
                st["player"].stdin.close()
            except BrokenPipeError:
                pass

    def on_term(_sig, _frm):
        p = st["player"]
        if p and p.poll() is None:
            p.kill()
        STATE_FILE.unlink(missing_ok=True)
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    write_state(None)  # a stop/toggle during the first request still finds us
    th = threading.Thread(target=writer, daemon=True)
    th.start()

    pending: list[bytes] = []
    pending_len = 0
    started = False
    total = 0
    for resp in responses():
        read = getattr(resp, "read1", resp.read)
        try:
            while chunk := read(16384):
                total += len(chunk)
                if started:
                    chunks.put(chunk)
                    continue
                pending.append(chunk)
                pending_len += len(chunk)
                if not wait and pending_len >= prebuffer:
                    chunks.put(b"".join(pending))
                    pending.clear()
                    started = True
        except (OSError, urllib.error.URLError) as e:
            warn(f"connection dropped after {total / BYTES_PER_SEC:.1f}s of audio: {e}")
            break
        finally:
            resp.close()
    if pending:
        chunks.put(b"".join(pending))
    t_done = time.monotonic()
    chunks.put(None)
    th.join()
    if st["player"]:
        st["player"].wait()
    STATE_FILE.unlink(missing_ok=True)
    t_first = st["t_first"]

    if timing:
        audio = total / BYTES_PER_SEC
        warn(
            f"{len(parts)} request(s), headers {1000 * ((t_head or t0) - t0):.0f}ms, first audio "
            f"{1000 * ((t_first or t_done) - t0):.0f}ms, all received {1000 * (t_done - t0):.0f}ms, "
            f"{audio:.1f}s of audio ({audio / max(t_done - t0, 1e-3):.0f}x realtime)"
        )
    return 0


def resolve_voice(cfg: dict, voice: str) -> str:
    aliases = {k.lower(): v for k, v in (cfg.get("voices") or {}).items()}
    return aliases.get(voice.lower(), voice)


def get_text(args: argparse.Namespace) -> tuple[str, str]:
    if args.text is not None:
        return " ".join(args.text), "text"
    if args.file:
        if args.file == "-":
            return sys.stdin.read(), "stdin"
        return Path(args.file).read_text(encoding="utf-8", errors="replace"), args.file
    return read_clipboard(args.primary), "primary selection" if args.primary else "clipboard"


def cmd_speak(args: argparse.Namespace) -> int:
    global _notify_on
    t_start = time.monotonic()
    cfg = load_config(args.config)
    for name in ("url", "model", "voice", "speed", "lang", "volume", "player", "prebuffer"):
        val = getattr(args, name)
        if val is not None:
            cfg[name] = val
    _notify_on = cfg["notify"] and not args.quiet

    if args.toggle and stop_running():
        notify("clipspeak", "Stopped", ms=1200)
        return 0
    raw, source = get_text(args)
    if args.primary and not raw.strip():
        return 0  # nothing highlighted: do nothing, and leave any current playback alone
    if not args.print_only:
        stop_running()

    copts = CleanOptions.from_dict(cfg.get("clean") or {})
    if args.no_clean:
        copts.enabled = False
    if args.urls:
        copts.urls = args.urls
    if args.max_chars is not None:
        copts.max_chars = args.max_chars
    if args.drop_short is not None:
        copts.drop_short = args.drop_short
    if args.headings:
        copts.headings = args.headings
    text = clean_text(raw, copts)
    if not text and raw.strip() and copts.enabled:
        # junk filters ate everything (e.g. a single word): fall back to the unicode/markdown fixes
        text = clean_text(raw, CleanOptions(boilerplate=False, drop_short=0, headings="keep",
                                            urls=copts.urls, replace=copts.replace))

    if args.print_only or args.echo:
        print(text)
        if args.print_only:
            return 0
    if not text:
        if args.primary:
            return 0
        die(f"nothing to read in the {source}")

    norm = (cfg.setdefault("server", {}).setdefault("normalization_options", {}))
    for kv in args.norm or []:
        k, _, v = kv.partition("=")
        norm[k.strip()] = v.strip().lower() not in ("0", "false", "no", "off")
    if args.no_server_normalize:
        norm["normalize"] = False

    voice = resolve_voice(cfg, cfg["voice"])
    key = resolve_api_key(cfg, args.api_key)
    words = len(text.split())
    preview = text[:90].replace("\n", " ") + ("…" if len(text) > 90 else "")
    notify(f"Reading {words} words (~{max(1, round(words / 170))} min) · {cfg['voice']}", preview)
    if args.timing:
        warn(f"clean {1000 * (time.monotonic() - t_start):.0f}ms, {len(raw)} → {len(text)} chars")
    fast = cfg.get("fast_start", True) and not args.no_fast_start and not args.save
    parts = split_fast_start(text) if fast else [text]
    return speak(cfg, parts, voice, key, args.save, args.wait, args.timing)


# --------------------------------------------------------------------------- cli

COMMANDS = {"speak", "stop", "pause", "status", "voices", "key"}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description="Clean the clipboard (or given text) and read it aloud via an "
        "OpenAI-compatible TTS server, streaming audio as it is generated.",
        epilog="commands: speak (default), stop, pause, status, voices [FILTER], "
        "key {set,clear,status}, clean (print cleaned text only). "
        f"Config: {CONFIG_FILE}",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", type=Path, help=f"config file (default: {CONFIG_FILE})")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("speak", help="read text aloud (default command)")
    src = sp.add_mutually_exclusive_group()
    src.add_argument("-t", "--text", nargs="+", help="read this text instead of the clipboard")
    src.add_argument("-f", "--file", help="read a file ('-' for stdin)")
    src.add_argument("-p", "--primary", action="store_true", help="use the primary selection (highlighted text)")
    sp.add_argument("-v", "--voice", help="voice id, alias, or blend like 'af_bella(2)+af_sky(1)'")
    sp.add_argument("-s", "--speed", type=float, help="0.25 to 4.0")
    sp.add_argument("--url", help="server base URL, e.g. http://tts.lan:8880/v1")
    sp.add_argument("--model")
    sp.add_argument("--lang", help="language code override (Kokoro: a, b, e, f, h, i, j, p, z)")
    sp.add_argument("--volume", type=float, help="server-side volume multiplier")
    sp.add_argument("--player", help="auto, pw-cat, mpv, paplay, or a command reading s16le/24k/mono stdin")
    sp.add_argument("--api-key", help="bearer token for this run (prefer 'clipspeak key set')")
    sp.add_argument("--toggle", action="store_true", help="stop instead if something is already playing")
    sp.add_argument("--prebuffer", type=float, help="seconds of audio to buffer before playing")
    sp.add_argument("--wait", action="store_true", help="download all audio before playing")
    sp.add_argument("--no-fast-start", action="store_true",
                    help="send everything in one request instead of splitting off the first sentence")
    sp.add_argument("--save", metavar="FILE.wav", help="write audio to a WAV file instead of playing")
    sp.add_argument("--no-clean", action="store_true", help="send the text exactly as copied")
    sp.add_argument("--urls", choices=["drop", "domain", "keep"], help="what to do with URLs")
    sp.add_argument("--headings", choices=["pause", "keep", "drop"], help="unpunctuated short lines")
    sp.add_argument("--drop-short", type=int, metavar="N", help="drop unpunctuated lines under N words (0=off)")
    sp.add_argument("--max-chars", type=int, metavar="N", help="read at most N characters")
    sp.add_argument("--norm", action="append", metavar="KEY=BOOL",
                    help="server normalization option, e.g. --norm url_normalization=false")
    sp.add_argument("--no-server-normalize", action="store_true", help="turn off server text normalization")
    sp.add_argument("--echo", action="store_true", help="also print the cleaned text")
    sp.add_argument("--print", dest="print_only", action="store_true", help="print cleaned text, do not speak")
    sp.add_argument("-q", "--quiet", action="store_true", help="no desktop notifications")
    sp.add_argument("--timing", action="store_true", help="print latency figures to stderr")
    sp.set_defaults(func=cmd_speak)

    sub.add_parser("stop", help="stop playback").set_defaults(func=cmd_stop)
    sub.add_parser("pause", help="pause / resume playback").set_defaults(func=cmd_pause)
    sub.add_parser("status", help="print idle, playing or paused").set_defaults(func=cmd_status)

    vp = sub.add_parser("voices", help="list server voices and your aliases")
    vp.add_argument("filter", nargs="?")
    vp.add_argument("--url")
    vp.add_argument("--api-key")
    vp.set_defaults(func=cmd_voices)

    kp = sub.add_parser("key", help="store, clear or check the API key")
    kp.add_argument("action", choices=["set", "clear", "status"], nargs="?", default="status")
    kp.add_argument("value", nargs="?", help="key value, or '-' to read stdin; omit to be prompted")
    kp.set_defaults(func=cmd_key)

    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # global options may come first; the command (default: speak) goes after them
    i = 0
    while i < len(argv) and (argv[i] == "--config" or argv[i].startswith("--config=")):
        i += 1 if "=" in argv[i] else 2
    if i < len(argv) and argv[i] == "clean":  # shorthand for: speak --print
        argv[i:i + 1] = ["speak", "--print"]
    elif i >= len(argv) or (argv[i] not in COMMANDS and argv[i] not in ("-h", "--help", "--version")):
        argv.insert(i, "speak")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
