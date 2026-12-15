"""The whole command with each Windows-suffixed program word read as Windows runs it.

Windows runs ``curl.exe`` as ``curl``; :mod:`kiro_crew.security.deny_gate` matches this
view after the raw command, for the rows that span a separator. On Windows it also judges
:func:`script_block_view` first, the command as PowerShell reads a script block's braces.
Every submodule a function reads, other than ``shell_normalizer``, is imported when the
function runs, so importing this module loads none of them.
"""

from __future__ import annotations

import logging

from .shell_normalizer import _WIN_PROGRAM_SUFFIXES, _strip_win_program_suffix

logger = logging.getLogger("kiro_crew.security")


def _suffixed_program_words(text: str) -> set[str]:
    """The program words of *text* that end in ``.exe``, ``.cmd`` or ``.bat``.

    The program word of every command (``argv_rules._win_program_index``), at the top level
    and in every nested literal shell payload, as the parser reads it.
    """
    from . import argv_floor, argv_rules
    from . import shell_normalizer as shell

    words: set[str] = set()
    for source in {text, *argv_floor._shell_payload_sources(text)}:
        for piece in shell._CMD_SPLIT_RE.split(source):
            tokens = shell._shell_tokens(piece)
            at = argv_rules._win_program_index(tokens)
            if at is not None and _strip_win_program_suffix(tokens[at]) != tokens[at]:
                words.add(tokens[at])
    return words


def _unsuffixed_whole_views(lower: str) -> list[str]:
    """*lower*, already lowercase, with each Windows-suffixed program word read bare: a
    one-view list, empty when that view is *lower*.

    Each suffixed program word ``_suffixed_program_words`` finds (top level and nested
    literal payloads) is read bare wherever it is written and not followed by a letter,
    digit or ``_``, an argument spelled the same (``curl.exe … -o curl.exe``) included, so
    a nested script's spelling (``bash -c "curl.exe \\"…\\"" | sh``) and a pipe outside it
    read as their bare twins. Where the word goes on (``os.execvp(`` under a program word
    ``os.exe``) it stays as written. The view is matched after the raw string, so it adds
    refusals and never an allow. It is of the whole command because a row that spans a
    separator (``curl .* \\| sh``) is in no segment's view. A failure returns ``[]``: this
    runs in the permission gate, so it costs the view, never the call.
    """
    if not any(s in lower for s in _WIN_PROGRAM_SUFFIXES):
        return []
    view = lower
    try:
        # Longest word first; an occurrence a word character follows keeps its suffix.
        for word in sorted(_suffixed_program_words(lower), key=lambda w: (-len(w), w)):
            bare, parts = _strip_win_program_suffix(word), view.split(word)
            view = parts[0]
            for part in parts[1:]:
                view += (word if part[:1].isalnum() or part[:1] == "_" else bare) + part
    except Exception:
        logger.debug("unsuffixed view failed; raw text only", exc_info=True)
        return []
    return [view] if view != lower else []


#: Where a PowerShell ``#`` comment may start, and where each verbatim span ends.
_TOKEN_ENDS = ("", " ", "\t", "\r", "\n", ";", "|", "&", "(", ")", "{", "}")
_VERBATIM_ENDS = {"@'": "\n'@", '@"': '\n"@', "<#": "#>"}
#: PowerShell's other quotation marks, each as the ASCII quote of its family.
_QUOTE_FAMILY = str.maketrans("\u2018\u2019\u201a\u201b\u201c\u201d\u201e", "''''\"\"\"")


def _here_string_at(text: str, i: int) -> bool:
    """Whether *text*[i] opens a here-string: ``@'`` or ``@"``, then only blanks to the line end."""
    if not text.startswith(("@'", '@"'), i):
        return False
    j = i + 2
    while j < len(text) and text[j] not in "\r\n" and text[j].isspace():
        j += 1
    return text[j : j + 1] in ("\n", "\r")


def script_block_view(text: str) -> str:
    """*text* with each script-block brace that touches a word spaced from it.

    PowerShell opens a script block at ``{`` and closes it at ``}`` with or without a space,
    so ``&{x}`` runs ``x`` while the shared reader takes ``{x`` for a program word. Outside
    PowerShell's quotes (its Unicode quotation marks count, ``'...'`` is literal, a backtick
    escapes, ``\\`` is literal), comments and here-strings, and in a ``$( )`` body inside
    double quotes, a ``{`` followed by anything but a space or ``}`` gets a space after it
    and a ``}`` preceded by anything but a space or ``{`` a space before it; ``{}`` and
    ``${...}`` stay as written.
    """
    out: list[str] = []
    # One frame per open reading: code with its open ``(`` count, or a ``"`` / ``'`` string.
    frames: list[tuple[str, int]] = [("code", 0)]
    plain = text.translate(_QUOTE_FAMILY)  # read for quotes only; the output keeps text's
    i, n = 0, len(text)
    while i < n:
        ch, quote, (kind, depth) = text[i], plain[i], frames[-1]
        if ch == "`" and kind != "'":
            out.append(text[i : i + 2])
            i += 2
            continue
        if kind != "code":
            if quote == kind and plain[i + 1 : i + 2] == kind:
                ch, i = text[i : i + 2], i + 1  # a doubled quote is the quote character itself
            elif quote == kind:
                frames.pop()
            elif kind == '"' and text.startswith("$(", i):
                frames.append(("code", 0))
                out.append("$(")
                i += 2
                continue
        elif (
            _here_string_at(plain, i)
            or text.startswith("<#", i)
            or (ch == "#" and text[i - 1 : i] in _TOKEN_ENDS)
        ):
            mark = _VERBATIM_ENDS.get(plain[i : i + 2], "\n")  # a here-string or a comment
            end = plain.find(mark, i + (1 if mark == "\n" else 2))
            end = n if end < 0 else end + len(mark)
            out.append(text[i:end])
            i = end
            continue
        elif quote in "'\"":
            frames.append((quote, 0))
        elif text.startswith("${", i):
            end = text.find("}", i) + 1 or n
            out.append(text[i:end])
            i = end
            continue
        elif ch in "()" and (depth or ch == "("):
            frames[-1] = (kind, depth + (1 if ch == "(" else -1))
        elif ch == ")" and len(frames) > 1:
            frames.pop()  # the end of a ``$( )`` body inside double quotes
        elif ch == "{" and text[i + 1 : i + 2] not in ("", "}") and not text[i + 1].isspace():
            ch = "{ "
        elif ch == "}" and text[i - 1 : i] not in ("", "{") and not text[i - 1].isspace():
            ch = " }"
        out.append(ch)
        i += 1
    return "".join(out)
