"""Lecture JSON tolérante : chemins Windows et blocs Markdown (mission 01/12/2026)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.json_utils import loads_lenient, repair_invalid_escapes


def test_windows_path_with_invalid_escape_is_repaired():
    raw = '{"path": "C:\\Users\\CHRISTIAN\\Documents"}'
    assert loads_lenient(raw) == {"path": r"C:\Users\CHRISTIAN\Documents"}


def test_windows_lowercase_user_profile_is_repaired():
    # `\u` ne vaut échappement unicode que suivi de 4 hexadécimaux.
    raw = '{"path": "c:\\users\\christian\\tmp"}'
    assert loads_lenient(raw) == {"path": r"c:\users\christian\tmp"}


def test_valid_json_escapes_are_preserved():
    assert loads_lenient('{"text": "ligne\\nsuivante"}') == {
        "text": "ligne\nsuivante"
    }
    assert loads_lenient('{"text": "\\u00e9t\\u00e9"}') == {"text": "été"}


def test_markdown_fenced_block_is_accepted():
    raw = '```json\n{"ok": true, "n": 2}\n```'
    assert loads_lenient(raw) == {"ok": True, "n": 2}


def test_invalid_escape_repaired_inside_fenced_block():
    raw = '```json\n{"path": "D:\\tools\\bin"}\n```'
    assert loads_lenient(raw) == {"path": r"D:\tools\bin"}


def test_repair_leaves_valid_sequences_untouched():
    text = '{"a": "quote\\" slash\\\\ newline\\n"}'
    assert repair_invalid_escapes(text) == text


def test_still_raises_on_genuinely_broken_json():
    with pytest.raises(Exception):
        loads_lenient('{"a": }')


def test_empty_input_raises():
    import json
    with pytest.raises(json.JSONDecodeError):
        loads_lenient("   ")
