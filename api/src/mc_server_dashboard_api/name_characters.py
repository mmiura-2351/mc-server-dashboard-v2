"""The characters no name may carry (issues #3957, #3988), the ones no name
may be made of alone (issue #4002), and how long a name may be (issue #3915).

A display name, a server name, an uploaded file's name, and a community's, a
role's or a group's name are each shown on one line of a list, a log or a
terminal, and stored as UTF-8. Each rule refuses the characters
:func:`is_refused_name_character` names, and may refuse more of its own. A
display, server, community, role or group name must also be one
:func:`has_visible_character` admits. A server, community, role, group or
schedule name is at most :data:`MAX_NAME_LENGTH` characters (issue #4521).

It is a neutral root-level module that imports only the standard library, so
every context's inward layers may import it. That is the ``rfc3339`` precedent
in the root-level import contract.
"""

from __future__ import annotations

import unicodedata

# The longest server, community, role, group or schedule name a write accepts,
# in characters (code points) once trimmed (issues #3915, #4521). A name past a
# few thousand bytes would also overflow its unique index.
MAX_NAME_LENGTH = 100

# The characters that show nothing on their own (issue #4002): the format
# characters (Unicode ``Cf``), such as U+200B ZERO WIDTH SPACE, and the spaces
# and separators (``Zs``, ``Zl`` and ``Zp``).
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Zs", "Zl", "Zp"})


def is_refused_name_character(c: str) -> bool:
    """Whether no name may carry ``c``.

    A control character (Unicode ``Cc``: C0, DEL and C1) would break the line the
    name is shown on or drive the terminal showing it, and so would the line and
    paragraph separators (``Zl`` and ``Zp``: U+2028 and U+2029). A lone surrogate
    (``Cs``) has no UTF-8 encoding, so could not be stored.
    """

    return unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp")


def has_visible_character(name: str) -> bool:
    """Whether ``name`` has a character outside ``Cf``, ``Zs``, ``Zl`` and ``Zp``.

    A name made only of format characters and spaces, a lone U+200B say, shows
    as empty wherever it is shown, so it names nothing (issue #4002). A format
    character beside a visible one stays: a ZERO WIDTH JOINER joins the emoji
    of a sequence.
    """

    return any(unicodedata.category(c) not in _INVISIBLE_CATEGORIES for c in name)
