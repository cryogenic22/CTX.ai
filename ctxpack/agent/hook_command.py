"""Is this hook command one of ctxpack's own?

The installers replace and remove what :func:`is_ctxpack_command` accepts,
and the ledger root rules treat a directory with such a hook as a project.
So it must know the ways a hook is really started, and must never accept a
user's command that only mentions ctxpack. Anything unknown (another
launcher, an option not listed here) counts as the user's and is kept.
:func:`kept_mentions` names those, so a missed hook is visible, and
:func:`removed_work` names a hook that did more than call ctxpack.
"""

from __future__ import annotations

import json
import re
from typing import NamedTuple, Optional

_HOOK_EVENTS = frozenset(
    ("pre-compact", "session-start", "session-end", "stop"))
# How every hook from ``ctxpack onboard --portable`` begins (written by
# ``_portable_search`` in cli/main.py). It runs ctxpack through a shell
# function, so it is known by its first words and not by a plain call.
_PORTABLE_HOOK_START = 'ctx_try() { "$@" identity '

_SHELL_TOKEN = re.compile(r"""
    (?P<join>\\\r?\n)
  | (?<![^\s;&|()`])(?P<comment>\#[^\n]*)
  | (?P<open>\$\(|\$\{|[<>]\(|\(|")
  | (?P<redirect>(?:(?<![^\s;&|()`])\d+)?(?:&>>?|<<<|<<-?|<>|>>|>\||[<>]&?))
  | (?P<space>[ \t\r])
  | (?P<end>;;&?|;&|[;&|\n])
  | `(?P<tick>(?:\\.|[^`\\])*)`
  | \$'(?P<ansi>(?:\\.|[^'\\])*)'
  | '(?P<single>[^']*)'
  | (?P<plain>\\.|.)
""", re.VERBOSE | re.DOTALL)
# Inside double quotes only these characters are special.
_QUOTED_TOKEN = re.compile(r"""
    (?P<join>\\\r?\n)
  | (?P<open>\$\(|\$\{|")
  | `(?P<tick>(?:\\.|[^`\\])*)`
  | (?P<plain>\\.|.)
""", re.VERBOSE | re.DOTALL)
_KEYWORDS = ("{", "!", "if", "then", "else", "elif", "while", "until", "do")


def _after_keywords(words: "list[str]") -> "list[str]":
    at = 0
    while at < len(words) and words[at] in _KEYWORDS:
        at += 1
    return words[at:]


class _Quoted(str):
    """A word that was quoted, at least in part."""


class _Script:
    """What :func:`_simple_commands` read."""

    def __init__(self) -> None:
        self.commands: "list[list[str]]" = []
        # It writes a file through a redirection, or has a here-document,
        # after which nothing is read.
        self.more = False


class _Part:
    """Text with its own end: the whole command, or a nested ``kind``.

    ``runs`` parts hold commands: ``$(`` (also ``<(``) and a subshell ``(``.
    The others hold text: double quotes, ``${``, an ``array`` value and a
    ``text`` bracket (arithmetic, a Windows folder such as ``(x86)``).
    """

    def __init__(self, kind: str, quoted: bool = False):
        self.kind = kind
        self.quoted = quoted
        self.runs = kind in ("top", "$(", "(")
        self.close = {"top": "", "${": "}", '"': '"'}.get(kind, ")")
        self.words: "list[str]" = []
        self.word: "str | None" = None
        self.quotes = False   # the word has a quoted piece
        self.target = ""      # the redirection that the next word belongs to
        self.writes = False   # a redirection writes a file
        self.cases = 0        # open ``case`` statements
        self.pattern = False  # between ``in`` or ``;;`` and its ``)``

    def add(self, text: str) -> None:
        self.word = (self.word or "") + text

    def end_word(self) -> None:
        if self.word is None:
            return
        word, self.word = self.word, None
        if self.quotes:
            word, self.quotes = _Quoted(word), False
        if self.target:
            self.writes = self.writes or (
                ">" in self.target
                and not re.fullmatch(r"/dev/(?:null|stdout|stderr)", word)
                and not (self.target.endswith("&")
                         and re.fullmatch(r"\d*-?", word)))
            self.target = ""
            return
        self.words.append(word)
        words = _after_keywords(self.words)
        if words == ["esac"] and self.cases:
            self.cases -= 1
            self.pattern = False
        elif len(words) == 3 and words[0] == "case" and word == "in":
            self.cases += 1
            self.pattern = True

    def starts_comment(self, before: str) -> bool:
        """Whether a ``#`` here starts a comment and is not part of a word.
        ``before`` is the kind of the last token: the words of an array are
        not split, so a space there does not end ``word``."""
        return (self.word is None and self.kind != "${"
                or self.kind == "array" and before in ("space", "end"))

    def starts_command(self) -> bool:
        return self.word is None and all(
            w in _KEYWORDS or w in ("time", "-p") for w in self.words)


def _simple_commands(text: str) -> _Script:
    """The words of each simple command in ``text``, without quotes and
    redirections.

    Enough shell to tell a word that is run from one that is quoted, in a
    comment or an argument. The commands inside a substitution are listed on
    their own, and the outer word holds ``$`` in its place (``$python`` when
    the substitution ends in the name of an interpreter). Backslashes
    outside double quotes are kept, because Windows paths are written with
    them. A single quote that never closes is an ordinary character: the
    installer does not quote an interpreter path that has an apostrophe.
    Reading stops at the end of a line that opens a here-document, so its
    text is never a command.
    """
    script = _Script()
    texts = [text]
    while texts:
        _read_commands(texts.pop(), script, texts)
    return script


def _stand_in(words: "list[str]") -> str:
    """What the outer word holds for a substitution that ends in ``words``."""
    python = words and _PYTHON_NAME.fullmatch(_program(words[-1]))
    return "$python" if python else "$"


def _read_commands(text: str, script: _Script, ticks: "list[str]") -> None:
    """Add the commands of ``text`` to ``script``, and the text of each
    backtick substitution, which is read afterwards, to ``ticks``."""
    commands = script.commands
    parts = [_Part("top")]
    heredoc = False
    before = kind = ""
    at = 0
    while at < len(text):
        part = parts[-1]
        match = (_QUOTED_TOKEN if part.quoted else _SHELL_TOKEN).match(text, at)
        assert match is not None  # ``plain`` takes any character
        before = before if kind == "join" else kind
        kind = match.lastgroup or ""
        value = match.group(kind)
        if kind == "comment" and not part.starts_comment(before):
            kind = value = "#"  # inside a word
            at += 1
        else:
            at = match.end()

        if value == part.close and kind in ("plain", "open"):
            if part.runs:
                part.end_word()
            if not part.pattern:
                parts.pop()
                if part.runs:
                    commands.append(part.words)
                    script.more = script.more or part.writes
                outer = parts[-1]
                if part.kind == "name":
                    outer.words, outer.word = [], None
                elif part.kind == '"':
                    outer.add(part.word or "")
                elif part.kind == "$(":
                    outer.add(_stand_in(part.words))
                elif part.kind == "${":
                    name = re.match(r"\w*", part.word or "")
                    outer.add("$" + (name.group() if name else ""))
                else:
                    outer.add("()")
                continue
        if kind == "join":
            continue
        if kind == "tick":
            ticks.append(re.sub(r'\\([$`\\"])' if part.quoted
                                else r"\\([$`\\])", r"\1", value))
            part.add(_stand_in(value.split()))
        elif kind == "open":
            _open(parts, value, text[at:at + 1])
        elif kind in ("single", "ansi"):
            part.add(value)
            part.quotes = True
        elif not part.runs:
            if part.quoted:
                value = re.sub(r'^\\(["$`\\])$', r"\1", value)
            part.add(value)
        elif value == ")" and part.pattern:
            part.end_word()
            part.words, part.pattern = [], False
        elif kind in ("plain", "#"):
            part.add(value)
        else:
            part.end_word()
            if kind == "redirect":
                part.target = value.lstrip("0123456789")
                heredoc = heredoc or part.target in ("<<", "<<-")
            elif kind == "end":
                if value == "\n" and heredoc:
                    break
                part.target = ""
                if not part.pattern:
                    commands.append(part.words)
                part.words = []
                part.pattern = part.pattern or (
                    part.cases > 0 and value in (";;", ";&", ";;&"))
    for part in parts:
        if part.runs:
            part.end_word()
            commands.append(part.words)
            script.more = script.more or part.writes
    script.more = script.more or heredoc


def _open(parts: "list[_Part]", value: str, following: str) -> None:
    """Enter the nested part that ``value`` begins."""
    part = parts[-1]
    if value == '"':
        part.add("")
        part.quotes = True
        parts.append(_Part('"', quoted=True))
    elif value == "${":
        parts.append(_Part("${", quoted=part.quoted))
    elif value != "(":
        # ``$((`` is arithmetic.
        parts.append(_Part("text" if value + following == "$((" else "$("))
    elif part.kind == "${":
        part.add(value)
    elif not part.runs:
        parts.append(_Part("text"))
    elif part.pattern:
        pass  # ``case x in (a)``
    elif following == ")" and re.fullmatch(r"[\w-]+", " ".join(
            [*_after_keywords(part.words), part.word or ""]).strip()):
        # ``name()`` defines a function; its body comes next.
        parts.append(_Part("name"))
    elif part.starts_command() and following != "(":
        parts.append(_Part("("))
    else:
        parts.append(_Part(
            "array" if _ASSIGNMENT.fullmatch(part.word or "") else "text"))


def _options(flags: str, valued: str = "", module: str = "") -> "dict[str, str]":
    """Option name to kind. Names of one letter are short options."""
    return {**dict.fromkeys(flags.split(), "flag"),
            **dict.fromkeys(valued.split(), "value"),
            **dict.fromkeys(module.split(), "module")}


class _Launcher(NamedTuple):
    options: "dict[str, str]"
    # The subcommands that run a program. Empty: the program comes at once.
    runs: "tuple[tuple[str, ...], ...]" = ((),)
    # Arguments of its own before the program.
    arguments: int = 0


# Only options that still run the program are listed: ``command -v`` and
# ``sudo -l`` do not. The ``uv`` lists are from ``uv run --help`` and
# ``uvx --help`` of 0.11.
_UV = _options(
    "active all-extras all-groups all-packages compile-bytecode exact frozen "
    "isolated lfs locked managed-python n no-binary no-build "
    "no-build-isolation no-cache no-config no-default-groups no-dev "
    "no-editable no-env-file no-index no-managed-python no-progress "
    "no-project no-python-downloads no-sources no-sync offline only-dev dev q "
    "quiet refresh reinstall system-certs native-tls U upgrade v verbose",
    "allow-insecure-host b build-constraints C config-setting "
    "config-settings-package c constraints cache-dir color config-file "
    "default-index directory env-file exclude-newer exclude-newer-package "
    "extra extra-index-url f find-links fork-strategy from group i index "
    "index-strategy index-url keyring-provider link-mode no-binary-package "
    "no-build-isolation-package no-build-package no-editable-package "
    "no-extra no-group no-sources-package only-group overrides p P package "
    "prerelease project python python-platform refresh-package "
    "reinstall-package resolution torch-backend upgrade-group "
    "upgrade-package w with with-editable with-requirements",
    "m module")
_CONDA = _Launcher(_options(
    "clean-env debug-wrapper-scripts dev live-stream no-capture-output q "
    "quiet v verbose", "cwd n name p prefix r root-prefix"), (("run",),))
_LAUNCHERS = {
    "command": _Launcher(_options("p")),
    "env": _Launcher(_options("- debug i ignore-environment v",
                              "C chdir u unset")),
    "exec": _Launcher(_options("c l", "a")),
    "nice": _Launcher(_options("0 1 2 3 4 5 6 7 8 9", "adjustment n")),
    "nohup": _Launcher({}),
    "setsid": _Launcher(_options("c ctty f fork w wait")),
    "sudo": _Launcher(_options(
        "A askpass b background E H i k login n non-interactive P "
        "preserve-env preserve-groups reset-timestamp S s set-home shell "
        "stdin", "C chdir chroot close-from command-timeout D g group p "
        "prompt R r role T t type u user")),
    "time": _Launcher(_options("a append p portability q quiet v verbose",
                               "f format o output")),
    "timeout": _Launcher(_options("f foreground p preserve-status v verbose",
                                  "k kill-after s signal"), arguments=1),
    "conda": _CONDA, "mamba": _CONDA, "micromamba": _CONDA,
    "hatch": _Launcher(_options(
        "color force-continue ignore-compat interactive no-color "
        "no-interactive q quiet v verbose",
        "cache-dir config data-dir e env exclude f filter i include p project "
        "x"), (("run",), ("env", "run"))),
    "pdm": _Launcher(_options("g global q quiet recreate s site-packages v "
                              "verbose", "c config p project venv"),
                     (("run",),)),
    "pipenv": _Launcher(_options("bare q quiet site-packages v verbose",
                                 "pypi-mirror python"), (("run",),)),
    "pipx": _Launcher(_options(
        "fetch-missing-python no-cache pypackages q quiet "
        "system-site-packages v verbose",
        "backend i index-url pip-args python spec with"), (("run",),)),
    "pixi": _Launcher(_options(
        "as-is clean-env executable force-activate frozen locked no-install "
        "no-progress q quiet revalidate skip-deps v verbose x",
        "auth-file color e environment m manifest-path p platform w "
        "workspace"), (("run",),)),
    "poetry": _Launcher(_options(
        "ansi n no-ansi no-cache no-interaction no-plugins q quiet v verbose",
        "C directory P project"), (("run",),)),
    "rye": _Launcher(_options("q quiet v verbose", "pyproject"), (("run",),)),
    "uv": _Launcher(_UV, (("run",), ("tool", "run"))),
    "uvx": _Launcher(_UV),
}
_PYTHON = _options("b B d E i I O P q R s S u v x",
                   "W X check-hash-based-pycs", "m")
_PYTHON_NAME = re.compile(
    r"(?:i|b)?(?:python|pypy|py)w?[\d.]*[dmtuw]*(?:-(?:dbg|intel64|arm64))?",
    re.IGNORECASE)
# A variable or a substitution that holds the interpreter: ``$PYTHON``,
# ``$VENV_PYTHON``, ``$(command -v python3)``. Any other name may hold any
# program, so its hook is kept.
_PYTHON_VARIABLE = re.compile(
    r"\$(?:(?:\w+_)?PYTHON|PY)\d*(?:_(?:BIN|CMD|EXE|PATH))?", re.IGNORECASE)
_SHELL_NAMES = ("sh", "bash", "dash", "zsh", "ksh", "ash")
_ASSIGNMENT = re.compile(r"\w+\+?=")
# ``uvx ctxpack@1.2`` and ``pipx run ctxpack==1.2`` name a version.
_PACKAGE = re.compile(r"ctxpack(?:\[[^\]]*\])?(?:(?:@|[=~!<>]=).+)?")


def _program(word: str) -> str:
    """The file name of a program, without ``.exe``."""
    name = re.split(r"[\\/]", word)[-1]
    return name[:-4] if name.lower().endswith(".exe") else name


def _after_options(words: "list[str]", options: "dict[str, str]"
                   ) -> "tuple[list[str], bool] | None":
    """The words after the leading options, and whether an option says that
    they name a module. None when an option is not in ``options``: whether
    it takes the next word is then unknown."""
    while words and words[0].startswith("-"):
        word, words = words[0], words[1:]
        if word == "--":
            break
        if word == "-" and word not in options:
            return None
        if word.startswith("--"):
            name, equals, _ = word[2:].partition("=")
            kind = options.get(name)
            if kind is None:
                return None
            if kind == "module":
                return words, True
            if kind == "value" and not equals:
                words = words[1:]
            continue
        for at, letter in enumerate(word[1:], 2):
            kind = options.get(letter)
            if kind is None:
                return None
            if kind == "module":
                return ([word[at:]] if word[at:] else []) + words, True
            if kind == "value":
                if not word[at:]:
                    words = words[1:]
                break
    return words, False


def _after_launcher(words: "list[str]", launcher: _Launcher
                    ) -> "tuple[list[str], bool] | None":
    """What ``launcher`` (the first word) runs, or None when that is
    nothing or not known."""
    for path in launcher.runs:
        found = _after_options(words[1:], launcher.options)
        for step in path:
            if found is None or found[1] or found[0][:1] != [step]:
                break
            found = _after_options(found[0][1:], launcher.options)
        else:
            if found is None or found[1]:
                return found
            return found[0][launcher.arguments:], False
    return None


def _join_spaced_interpreter(words: "list[str]") -> "list[str]":
    """Early versions wrote an interpreter path with a space unquoted. Make
    it one word again when ``-m ctxpack.cli.main``, which they wrote, follows
    it. A first word from a ``bin`` directory, a quoted word and a file name
    with an extension are complete: a program with arguments."""
    if (not re.match(r"/|\\|[A-Za-z]:", words[0])
            or re.search(r"[\\/]s?bin[\\/][^\\/]*$", words[0])):
        return words
    end = 1
    while end < len(words) and re.fullmatch(r"[^-/\\:][^:]*", words[end]):
        end += 1
    if any(isinstance(word, _Quoted) or re.search(r"\.[A-Za-z]\w*$", word)
           for word in words[:end - 1]):
        return words
    module = _after_options(words[end:], _PYTHON)
    if (re.search(r"[\\/]", words[end - 1])
            and _PYTHON_NAME.fullmatch(_program(words[end - 1]))
            and module and module[1] and module[0][:1] == ["ctxpack.cli.main"]):
        return [" ".join(words[:end]), *words[end:]]
    return words


def _hook_call(words: "list[str]") -> "str | None":
    """None unless this simple command runs ``ctxpack hook <event>``. Then
    the script that a shell runs it from, or an empty string."""
    in_shell = assignments = True
    module = versions = False
    while words and not module:
        name = _program(words[0])
        if (in_shell and words[0] in _KEYWORDS
                or assignments and _ASSIGNMENT.match(words[0])):
            words = words[1:]
            continue
        if name not in _LAUNCHERS:
            break
        found = _after_launcher(words, _LAUNCHERS[name])
        if found is None:
            return None
        words, module = found
        in_shell = in_shell and name == "time"
        assignments = in_shell or name in ("env", "sudo")
        versions = name in ("uv", "uvx", "pipx")
    if not words:
        return None
    if not module:
        if _program(words[0]) in _SHELL_NAMES:
            script = _shell_script(words[1:])
            return script if script and is_ctxpack_command(script) else None
        words = _join_spaced_interpreter(words)
        python = _PYTHON_NAME.fullmatch(_program(words[0])) is not None
        if python or _PYTHON_VARIABLE.fullmatch(_program(words[0])):
            words = words[1:]
            if python and words and re.fullmatch(r"-[23][\d.]*(?:-\d\d)?",
                                                 words[0]):
                words = words[1:]  # the Windows launcher's version, py -3
            found = _after_options(words, _PYTHON)
            if found is None or not (python or found[1]):
                return None
            words, module = found
            versions = False
    if len(words) < 3 or words[1] != "hook":
        return None
    if module:
        ours = words[0] in ("ctxpack", "ctxpack.cli.main")
    else:
        ours = (_program(words[0]) == "ctxpack"
                or versions and _PACKAGE.fullmatch(words[0]) is not None)
    event = any(w in _HOOK_EVENTS or "$" in w for w in words[2:])
    return "" if ours and event else None


def _shell_script(words: "list[str]") -> "str | None":
    """The text a shell runs because of ``-c``, or None."""
    runs = False
    while words and words[0][:1] in ("-", "+"):
        word, words = words[0], words[1:]
        if word == "--":
            break
        if re.fullmatch(r"-\w*n\w*", word):
            return None  # reads the script without running it
        runs = runs or re.fullmatch(r"-\w*c\w*", word) is not None
        if re.fullmatch(r"[-+]\w*[oO]|--rcfile|--init-file", word):
            words = words[1:]
    return words[0] if runs and words else None


def is_ctxpack_command(command: str) -> bool:
    """True when ``command`` runs the ctxpack hook for an event.

    A command that only mentions it (in a quoted string, a comment, or an
    argument of another program) is the user's own and must be kept: the
    installers delete what this accepts. A call wrapped in a way not known
    here therefore counts as the user's too.
    """
    return (command.startswith(_PORTABLE_HOOK_START)
            or any(_hook_call(words) is not None
                   for words in _simple_commands(command).commands))


# Shell words that only prepare or guard the call.
_NO_WORK = frozenset(
    "} () : [ [[ case cat cd date dirname done echo esac exit export "
    "false fi for printf pwd set test true".split())


_LOOK_UP = re.compile(r"-p?[vV]p?$")


def _does_more(command: str, written: "frozenset[str]") -> bool:
    """True when a ctxpack hook ``command`` may also do work of its own.
    ``written`` holds the portable hooks exactly as this version writes
    them; one that only begins like them was edited or is from another
    version."""
    if command.startswith(_PORTABLE_HOOK_START):
        return command not in written
    read = _simple_commands(command)
    if read.more:
        return True
    for words in read.commands:
        script = _hook_call(words)
        while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
            words = words[1:]
        if words[:1] == ["command"]:
            # `command -v x` only looks x up; `command x` runs it.
            words = ([] if len(words) > 1 and _LOOK_UP.match(words[1])
                     else words[1:])
        if script is None and words and words[0] not in _NO_WORK:
            return True
        if script and _does_more(script, written):
            return True
        if words and _join_spaced_interpreter(words) != words:
            return True  # or a program with an interpreter as its argument
    return False


_MENTION = re.compile(r"ctxpack[^\s\\]*[\s\\]+[\"']?hook")


def _hook_commands(path: Optional[str]) -> "list[tuple[str, str]]":
    """Event and command of each hook in the settings file at ``path``."""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return []  # missing, or the installers refuse it
    hooks = data.get("hooks") if isinstance(data, dict) else None
    found = []
    for event, entries in (hooks.items() if isinstance(hooks, dict) else ()):
        pending = [entries]
        while pending:
            value = pending.pop()
            if isinstance(value, list):
                pending.extend(reversed(value))
            elif isinstance(value, dict):
                command = value.get("command")
                if isinstance(command, str):
                    found.append((event, command))
                pending.append(value.get("hooks"))
    return found


def kept_mentions(path: Optional[str]) -> "list[str]":
    """One line for each hook in the settings file at ``path`` that names
    the ctxpack hook and is not known to be ctxpack's own. The installers
    print these: such a hook may be a second copy that they missed."""
    return [f"Kept a {event} hook that names ctxpack. Delete it "
            f"yourself if it runs ctxpack: {json.dumps(command)}"
            for event, command in _hook_commands(path)
            if _MENTION.search(command) and not is_ctxpack_command(command)]


def combined_hooks(path: Optional[str], written: "frozenset[str]"
                   ) -> "list[tuple[str, str]]":
    """The hooks in the file at ``path`` that call ctxpack and may also do
    other work. The installers read these before they write, because they
    replace or remove such a hook whole. ``written``: see ``_does_more``."""
    return [(event, command) for event, command in _hook_commands(path)
            if is_ctxpack_command(command) and _does_more(command, written)]


def removed_work(before: "list[tuple[str, str]]",
                 path: Optional[str]) -> "list[str]":
    """One line for each hook of ``before`` that is no longer in the file at
    ``path``, with its text, so that the other work is not lost unseen."""
    left = _hook_commands(path)
    lines = []
    for hook in before:
        if hook in left:
            left.remove(hook)
            continue
        lines.append(f"Removed a {hook[0]} hook that may do something besides "
                     "running ctxpack. Add that part again if you need it: "
                     f"{json.dumps(hook[1])}")
    return lines
