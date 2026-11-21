# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations


def escape_text(text: str):
    """Escapes characters that are problematic in Qt widgets."""
    return text.replace("&", "&&")
