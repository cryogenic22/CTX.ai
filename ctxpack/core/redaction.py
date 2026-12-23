"""Secret redaction — the E-6 ingest/egress security boundary.

Applied in two places (PF-12/PF-14): between transcript normalization
and extraction, so no secret ever reaches a fact value, a literal, a
gist or a persistent write; and again on the final serialized context
before any emission, as defense in depth.

Replacements are TYPE-ONLY by policy: ``[REDACTED:<type>]``, never
``[REDACTED:type:hash8]`` — low-entropy secrets can be recovered from
short unsalted fingerprints by enumeration. If correlation across
occurrences is ever genuinely required, it must use a repo-scoped keyed
HMAC whose key is never committed; that is deliberately NOT implemented
here so it cannot be reached by accident.

Fail-closed contract: callers must treat an exception from ``scan``/
``redact`` as "do not persist, do not emit" — never as "clean". The
functions themselves are pure and deterministic (stdlib ``re`` only).

Documented limitations (disclosed, not hidden): detection is
pattern-based. Novel token formats, secrets split across lines, and
secrets in encodings we do not decode are not caught, nor is a name held
in one field and its value in another (``{"name": ..., "value": ...}``).
Prose *about* a secret is not a secret and is deliberately not matched. The
``secret-assignment`` pattern rejects short pure-alphabetic values to
bound false positives ("auth: optional" is prose, not a credential);
the residual risk — a short alphabetic password in an assignment — is
accepted and documented rather than silently over-matched. Letters-only
values under 16 characters stay readable with punctuation after them too,
and so do hyphenated words after a name such as ``auth``. An unquoted
value under 8 characters is caught only for the strongest names (password,
passwd, pwd, secret) and only when it holds a digit; ``--password VALUE``
likewise needs a digit, a symbol or 16 letters. An unquoted value ends at
the first quote, and one that starts with ``$``, ``<``, ``{`` or ``%`` after
``NAME=`` is read as a placeholder. Past 256 characters the rest of an
unquoted ``NAME=`` value is left. A curl command is read to the end of its
line, so ``-u`` after a quoted argument that spans lines is not caught.
Known over-matches: a password policy or scheme that holds a digit
("password: argon2id", ``"password": "minimum 8 characters"``),
``"auth_scheme": "client_secret_basic"``, and ``-u a:b`` of a later command
on a line where curl had a quoted argument.
"""

from __future__ import annotations

import re

# redact/v2 (2026-08-09): TM-1 corpus amendments — uppercase
# environment-style *_KEY names, benign-span rescan, nested quoted
# tails. Scanner output changed, so the version moves with it and is
# stamped into every checkpoint receipt.
# redact/v3 (2026-12-23): quoted keys (JSON, dict, escaped JSON), names
# that end in password/passwd/secret, short values for strong names,
# --password VALUE, Basic auth, curl -u, URLs with no user, and the
# Stripe, npm, Hugging Face and Slack webhook formats.
REDACTION_VERSION = "redact/v3"

_MARK = "[REDACTED:{}]"

# Order matters: multi-line/private-key first (largest span), then
# specific token formats, then the generic assignment sweep. A pattern's
# "keep" group is not secret and stays in front of the marker.
_PATTERNS: "tuple[tuple[str, re.Pattern], ...]" = (
    ("private-key-block", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
        r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*\Z)")),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}\b")),
    ("gcp-api-key", re.compile(r"\bAIza[A-Za-z0-9_-]{30,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("sk-api-key", re.compile(
        r"\bsk-(?:[A-Za-z0-9_-]+-)?[A-Za-z0-9]{20,}\b")),
    ("jwt", re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}")),
    ("bearer-token", re.compile(
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("url-credentials", re.compile(
        r"(?<=://)[^/\s:@]{1,64}:[^/\s@]{1,256}(?=@)")),
)
# The formats added in redact/v3 run LAST. A marker put inside a value stops
# the assignment sweep from reading the rest of it, so a format added above
# could expose text that the sweep used to take whole.
_LATE_PATTERNS: "tuple[tuple[str, re.Pattern], ...]" = (
    ("stripe-key", re.compile(
        r"(?<![A-Za-z0-9])[sr]k_live_(?!X+\b)[A-Za-z0-9]{8,}")),
    ("npm-token", re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{20,}")),
    ("huggingface-token", re.compile(
        r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}")),
    ("slack-webhook", re.compile(
        r"(?P<keep>hooks\.slack\.com\\?/(?:services|workflows|triggers))"
        r"(?:\\?/[A-Za-z0-9]+){2,}")),
    # all-lowercase text after "Basic" is prose, not base64
    ("basic-auth", re.compile(
        r"""(?P<keep>(?i:authorization\\*["']?[ \t]*[:=][ \t]*\\*["']?"""
        r"""basic)[ \t]+)(?![a-z]+\b)[A-Za-z0-9+/_=-]{8,}""")),
    ("url-credentials", re.compile(r"(?<=://):[^/\s@]{1,256}(?=@)")),
)

# TM-1 (PF-11 v2.1): the assignment matcher must catch PREFIXED names
# (AWS_SECRET_ACCESS_KEY, DATABASE_PASSWORD, npm's _authToken) and
# QUOTED values containing whitespace. The name is matched loosely and
# then judged by its SEGMENTS (split on _ - . and camelCase) so that
# "oauth" does not trigger on the "auth" substring.
# separator whitespace is SAME-LINE only: with \s* a benign "config:"
# line ending would swallow the secret assignment on the next line as
# its "value", consuming the span so the real match never fires
# the unquoted alternative may carry a quoted TAIL: in
# `SECRETISH_NAME: X_KEY="quoted ws"` the value is the whole nested
# assignment — stopping at the quote redacted `X_KEY=` and left the
# quoted payload behind; the spaced form (`... PASSWORD: "quoted"`)
# only attaches when the run ends in the separator itself, so plain
# prose quotes never get swallowed (TC-1 position matrix, 2026-08-09)
# a value that is only a marker is done; text joined to one is still judged
_ASSIGNMENT = re.compile(
    r"""\b([A-Za-z0-9_.\-]{1,64})[ \t]*[:=][ \t]*"""
    r"""(?!\[REDACTED:[a-z-]+\][^\w\s"']*(?:[\s"']|\Z))(?x:
        ( "(?:\\.|[^"\\\n]){4,256}" | "[^"\n]{4,256}"
        | '(?:\\.|[^'\\\n]){4,256}' | '[^'\n]{4,256}'
        | [^\s"']{8,256}
          (?:(?:(?<=[:=])[ \t]*)?
             (?: "(?:\\.|[^"\\\n]){0,256}" | "[^"\n]{0,256}"
             | '(?:\\.|[^'\\\n]){0,256}' | '[^'\n]{0,256}' ))? ))""")

_SECRET_SEGMENTS = frozenset({
    "password", "passwd", "pwd", "secret", "token", "apikey",
    "credential", "credentials", "auth"})
# run-together names: PGPASSWORD, dbpassword, clientsecret
_SECRET_SUFFIXES = ("password", "passwd", "secret")
# "key" alone is too common ("sort key"); it counts only next to one of
# these qualifying segments (AWS_SECRET_ACCESS_KEY, AccountKey, ...)
_KEY_QUALIFIERS = frozenset({
    "api", "access", "account", "private", "secret", "client", "app"})

_CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# TM-1 (2026-08-09 re-review): an UPPERCASE environment-style name
# ending in _KEY (DATA_KEY=..., SIGNING_KEY: ...) is a credential slot
# per the §6 corpus rule `*_(KEY|...)` even without a qualifying
# segment. Uppercase-only on purpose: the lowercase false-positive
# bound stays (sort_key = created_at_desc is code, not a credential).
_ENV_KEY_STYLE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_KEY")


# A quoted key (JSON or a dict, escaped or not) and its separator, or a bare
# name whose value has escaped quotes (bash -c "PGPASSWORD=\"x\" psql"). The
# value is read separately, so a benign key never consumes its value.
_QUOTED_KEY = re.compile(
    r"""(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{1,64})"""
    r"""(?:\\*["']|(?=[ \t]*[:=][ \t]*\\+["']))[ \t]*(?::|=>?)[ \t]*""")
_OPEN_QUOTE = re.compile(r"""(\\*)(["'])""")
_BARE_VALUE = re.compile(r"""(?P<v>[^\s"',;{}()\[\]]+)(?![(\[])""")

# The names below are only ever secrets, so a short value counts too.
_STRONG = r"password|passwd|pwd|secret"
_STRONG_NAME = re.compile(rf"(?i).*(?:{_STRONG})")
_SHORT_ASSIGNMENT = re.compile(
    r"""(?i)\b([A-Za-z0-9_.\-]{3,64})(?:(?<=password)|(?<=passwd)|(?<=pwd)"""
    r"""|(?<=secret))[ \t]*[:=][ \t]*"""
    r"""([^\s"'\\]{4,7})(?![^\s"'\\])""")
_FLAG = re.compile(
    rf"""(?i)(?<![\w-])--?[a-z0-9_-]{{0,56}}?"""
    rf"""(?P<name>{_STRONG}|token|api-?key)[ \t]+""")
_FLAG_VALUE = re.compile(r"""(?P<v>[^\s"'\\]{4,})""")
# One curl command line, which may continue after a backslash, then each
# credential flag in it. Never uid:gid ("-u 1000:1000").
_CURL = re.compile(r"\bcurl\b(?:\\\n|(?!\bcurl\b)[^\n])*")
_CURL_USER = re.compile(
    r"""\s(?:-[A-Za-z]*[uU]|--(?:proxy-)?user)(?:[ \t=]|\\\n)*"""
    r"""(?P<q>\\*["'])?(?!\d+:\d+(?![^\s"']))"""
    # "token:x y" is "token=[REDACTED:...] y" by now: read on from the marker
    r"""(?:[^\s:"'=]{0,64}=(?=\[REDACTED:)"""
    # "sk_live_...:", a key as the user name, is a marker by now
    r"""|(?:\[REDACTED:[a-z-]+\]|(?!\[REDACTED:)[^\s:"']){0,64}:)""")
_CURL_VALUE = re.compile(r"""(?P<v>[^\s"']+)""")
# A separator ends the curl command only while no quote has been opened. Text
# after a quoted argument is read on, since a separator may be inside quotes.
_CURL_STOP = re.compile(r"""[^"']*?(?<!\\)(?:[;|]|&[&\s])""")
_WORD_CHARS = re.compile(r"[\w\-./,;:()\[\]`]*")
_MARKED = re.compile(r"\[REDACTED:[a-z-]+\]")
# $NAME, ${NAME}, $(command), %NAME%, %s, {name}, <words>, and the first
# word of one that holds a space ("<your password>")
_PLACEHOLDER = re.compile(
    r"""\$\{+[^{}]*\}+|\$\([^()]*\)*"""
    r"""|\$(?:env:)?(?:[A-Z_][A-Z0-9_]*|[a-z_][a-z0-9_]*"""
    r"""|[a-z]+(?:[A-Z][a-z]+)+)(?!\w)"""
    r"""|%[A-Za-z_]\w*%|%(?:\(\w+\))?[sdr](?!\w)"""
    r"""|\{+[^{}]*\}+|<[^<>]+>"""
    r"""|\$?[{<]+[A-Za-z_. \-]*""")
# names that describe a secret without holding one ("token_url")
_DESCRIPTORS = ("url", "uri", "endpoint", "name", "method", "type")


def _name_is_secretlike(name: str) -> bool:
    segments = _name_segments(name)
    if segments & _SECRET_SEGMENTS or any(
            s.endswith(_SECRET_SUFFIXES) for s in segments):
        return True
    if "key" in segments and segments & _KEY_QUALIFIERS:
        return True
    return bool(_ENV_KEY_STYLE.fullmatch(name))


def _name_segments(name: str) -> "set[str]":
    parts: "list[str]" = []
    for chunk in re.split(r"[_.\-]+", name):
        parts.extend(_CAMEL_SPLIT.split(chunk))
    return {p.lower() for p in parts if p}


def _read_value(text: str, at: int, bare: "re.Pattern",
                opened: int = -1) -> "tuple[int, int, bool]":
    """(start, end, quoted) of the value at ``at``; ``opened`` is where its
    quote stands when that comes earlier (``'user:password'``)."""
    opening = _OPEN_QUOTE.match(text, at if opened < 0 else opened)
    if not opening:
        found = bare.match(text, at)
        return (*(found.span("v") if found else (at, at)), False)
    start = opening.end() if opened < 0 else at
    # The same quote with the same escaping closes the value. An escaped
    # backslash before it adds two (or four, ...) backslashes, an escaped
    # quote does not. Cut short, the value ends with the line. The lookbehind
    # reads each run of backslashes once, which keeps this linear.
    depth, quote = len(opening[1]), opening[2]
    for m in re.compile(rf"(?<!\\)(\\*){quote}|\n").finditer(text, start):
        if m[0] == "\n":
            return start, m.start(), True
        if len(m[1]) % (2 * depth + 2) == depth:
            return start, m.end() - depth - 1, True
    return start, len(text), True


def _short_value_is_secretlike(value: str) -> bool:
    """A value too short for the main sweep, after a strong name. A digit
    is required, which leaves "str", "None" and "field" readable."""
    value = value.rstrip(",;:.)]}")
    if len(value) < 4 or value[0] in "$<{%[/~." or "(" in value:
        return False
    return value.isdigit() or (any(c.isdigit() for c in value)
                               and any(c.isalpha() for c in value))


def _flag_value_is_secretlike(name: str, value: str) -> bool:
    """``--password VALUE`` with no quotes. Flags are also named in prose
    ("the --password flag"), so words and paths are left alone."""
    core = value.rstrip(",;:.)]}`")
    if name.lower() == "secret" and core.startswith(("id=", "type=")):
        return False                    # docker build --secret id=...
    if len(core) < 4 or core[0] == "-" or not (
            _assignment_value_is_secretlike(core, whole=True)):
        return False
    if not _STRONG_NAME.fullmatch(name) and len(core) < 8:
        return False
    return (any(c.isdigit() for c in core) or core.isalpha()
            or not _WORD_CHARS.fullmatch(core))


def _is_placeholder(value: str) -> bool:
    """A placeholder, alone or joined to others or to plain words. A word
    with a digit in what is left can be a password."""
    return bool(_PLACEHOLDER.match(value)) and not any(
        len(w) >= 4 and any(c.isdigit() for c in w)
        for w in re.findall(r"\w+", _PLACEHOLDER.sub(" ", value)))


def _assignment_value_is_secretlike(value: str, whole: bool = False) -> bool:
    """Bound false positives: placeholders, env references and short
    plain words are prose, not credentials. A quoted multi-word value
    (a passphrase) IS secret-like — TM-1's reviewer bypass. ``whole`` says
    the value's end is known, so a placeholder can be read in full."""
    # $ENV, <placeholder>, {template}, %VAR%
    if _is_placeholder(value) if whole else value and value[0] in "$<{%":
        return False
    word = value.rstrip(",;:.)")
    if word.isalpha() and len(word) < 16:
        return False
    if re.fullmatch(r"[A-Za-z_.]+\(\)[,;:.)]*", value):  # get_password()
        return False
    return True


def _is_auth_scheme(name: str, value: str) -> bool:
    """``auth: cookie-based`` names a scheme: OAuth2 or hyphenated words
    after a name whose only secret-like part is "auth"."""
    word = value.rstrip(",;:.)").replace("-", "")
    return _name_segments(name) & _SECRET_SEGMENTS == {"auth"} and (
        word.lower() == "oauth2" or (word.isalpha() and len(word) < 16))


def _is_quoted_prose(name: str, value: str) -> bool:
    """A quoted key's value that is an environment variable's NAME, a
    descriptor ("token_url", "secret_name"), a working directory, or a
    phrase. Tokens hold no spaces, so only a strong name's phrase is a
    passphrase; a long word with a digit in it still counts as a token."""
    if re.fullmatch(r"[A-Z]+(?:_[A-Z]+)+", value):
        return True
    if name.lower() == "pwd" and re.fullmatch(r"~?(?:/[\w.\-]+)+/?", value):
        return True
    if name.lower().endswith(_DESCRIPTORS) and (
            re.fullmatch(r"https?://[^\s?#@]+", value)
            or not any(c.isdigit() for c in value)):
        return True
    words = value.split()
    return (len(words) > 1 and not _STRONG_NAME.fullmatch(name)
            and not any(len(w) >= 8 and any(c.isdigit() for c in w)
                        for w in words))


def _redact_quoted_keys(text: str) -> "tuple[str, int]":
    """``{"password": "x"}`` and kin; quotes stay, so JSON stays JSON."""
    out: "list[str]" = []
    done = hits = 0
    for m in _QUOTED_KEY.finditer(text):
        name, at = m.group(1), m.end()
        if m.start() < done or not _name_is_secretlike(name):
            continue
        start, end, quoted = _read_value(text, at, _BARE_VALUE)
        value = text[start:end]
        if quoted:
            secret = (len(value) >= 4 and not _MARKED.fullmatch(value)
                      and _assignment_value_is_secretlike(value, whole=True)
                      and not _is_auth_scheme(name, value)
                      and not _is_quoted_prose(name, value))
        else:
            # no quotes: a number or code, so ask for a digit
            secret = _short_value_is_secretlike(value) and (
                bool(_STRONG_NAME.fullmatch(name))
                or (len(value) >= 8 and not value.isdigit()))
        if secret:
            out += (text[done:start], _MARK.format("secret-assignment"))
            done = end
            hits += 1
    out.append(text[done:])
    return "".join(out), hits


def _redact_flags(text: str) -> "tuple[str, int]":
    """``--password VALUE``, with or without quotes, which stay."""
    out: "list[str]" = []
    done = hits = 0
    for m in _FLAG.finditer(text):
        name = m["name"]
        if m.start() < done:
            continue
        start, end, quoted = _read_value(text, m.end(), _FLAG_VALUE)
        value = text[start:end]
        # 'cmd --password ' + value: that quote closes a string in code
        if (len(value) >= 4 and not value[0].isspace()
                and not _MARKED.fullmatch(value)
                and _assignment_value_is_secretlike(value, whole=True)
                and not _is_quoted_prose(name, value) if quoted
                else _flag_value_is_secretlike(name, value)):
            out += (text[done:start], _MARK.format("secret-assignment"))
            done = end
            hits += 1
    out.append(text[done:])
    return "".join(out), hits


def _redact_curl(text: str) -> "tuple[str, int]":
    """``curl -u user:password``; the user name stays."""
    out: "list[str]" = []
    done = hits = 0
    for command in _CURL.finditer(text):
        stop = _CURL_STOP.match(text, command.start(), command.end())
        last = stop.end() if stop else command.end()
        for m in _CURL_USER.finditer(text, command.start(), last):
            if m.start() < done:
                continue
            start, end, _ = _read_value(
                text, m.end(), _CURL_VALUE, m.start("q"))
            value = text[start:end]
            if value and not _MARKED.fullmatch(value) and (
                    not _is_placeholder(value)):
                out += (text[done:start], _MARK.format("curl-credentials"))
                done = end
                hits += 1
    out.append(text[done:])
    return "".join(out), hits


def _redact_assignments(text: str) -> "tuple[str, int]":
    """``NAME=value``. Each value is also searched for a name of its own, so
    a label never hides what follows it ("Decision: password: x",
    "credentials: (password: x"). Finds that overlap become one marker."""
    out: "list[str]" = []
    at = done = hits = 0
    while m := _ASSIGNMENT.search(text, at):
        name, value = m.groups()
        at = m.start(2)
        quoted = value[0] in "\"'"
        if quoted:
            value = value[1:-1]
        if (not _name_is_secretlike(name)
                or not _assignment_value_is_secretlike(value, quoted)
                or _is_auth_scheme(name, value)):
            continue
        if not out or m.end(1) >= done:
            out += (text[done:m.end(1)], "=",
                    _MARK.format("secret-assignment"))
            # a marker inside the value is counted already
            hits += not _MARKED.search(value)
        done = max(done, m.end(2))
    out.append(text[done:])
    return "".join(out), hits


def redact(text: str) -> "tuple[str, dict[str, int]]":
    """Redact ``text``; returns (redacted, counts-by-type). Pure."""
    counts: dict[str, int] = {}
    out = str(text)

    def _apply(patterns: "tuple[tuple[str, re.Pattern], ...]") -> None:
        nonlocal out
        for label, pattern in patterns:
            keep = r"\g<keep>" if "keep" in pattern.groupindex else ""
            out, n = pattern.subn(keep + _MARK.format(label), out)
            if n:
                counts[label] = counts.get(label, 0) + n

    def _sub_short(m: "re.Match") -> str:
        if not _short_value_is_secretlike(m.group(2)):
            return m.group(0)
        counts["secret-assignment"] = counts.get("secret-assignment", 0) + 1
        return f"{m.group(1)}={_MARK.format('secret-assignment')}"

    # The redact/v2 steps come first: a later step only sees what they left,
    # so it cannot expose a value that they catch.
    _apply(_PATTERNS)
    for label, step in (("secret-assignment", _redact_assignments),
                        ("curl-credentials", _redact_curl),
                        ("secret-assignment", _redact_quoted_keys),
                        ("secret-assignment", _redact_flags)):
        out, n = step(out)
        if n:
            counts[label] = counts.get(label, 0) + n
    out = _SHORT_ASSIGNMENT.sub(_sub_short, out)
    _apply(_LATE_PATTERNS)
    return out, counts


def scan(text: str) -> "list[str]":
    """Sorted type labels present in ``text`` without altering it."""
    _, counts = redact(text)
    return sorted(counts)


def redact_tree(obj, _counts: "dict[str, int] | None" = None):
    """Deep-redact every string in a JSON-shaped structure.

    Returns ``(redacted_obj, counts)``. Dict KEYS are left alone (they
    are schema, not payload); every string value, list element and
    nested structure is covered — this is what makes "between
    normalization and extraction" a single choke point instead of one
    call per extractor.
    """
    counts: dict[str, int] = {} if _counts is None else _counts
    if isinstance(obj, str):
        out, found = redact(obj)
        for k, v in found.items():
            counts[k] = counts.get(k, 0) + v
        return out, counts
    if isinstance(obj, list):
        return [redact_tree(x, counts)[0] for x in obj], counts
    if isinstance(obj, dict):
        return {k: redact_tree(v, counts)[0] for k, v in obj.items()}, counts
    return obj, counts
