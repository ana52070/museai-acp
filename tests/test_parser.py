"""Streaming parser tests: chunk boundaries, tag leakage, JSON repair."""

from __future__ import annotations

import json

import pytest

from museai_acp.parser import (
    TextEvent,
    ToolCall,
    ToolCallParser,
    ToolParseError,
    parse_all,
    repair_json_body,
)


def _texts(events) -> str:
    return "".join(e.text for e in events if isinstance(e, TextEvent))


def _calls(events) -> list[ToolCall]:
    return [e for e in events if isinstance(e, ToolCall)]


# --------------------------------------------------------------------------- #
# plain text
# --------------------------------------------------------------------------- #


def test_plain_text_passes_through():
    events = parse_all("hello there, no tools here")
    assert _texts(events) == "hello there, no tools here"
    assert _calls(events) == []


def test_plain_text_streams_incrementally():
    """Text must not be held back waiting for a tag that never comes."""
    parser = ToolCallParser()
    first = parser.feed("The answer is ")
    assert _texts(first) == "The answer is "
    second = parser.feed("42.")
    assert _texts(second) == "42."


def test_empty_feed_is_harmless():
    parser = ToolCallParser()
    assert parser.feed("") == []
    assert parser.flush() == []


def test_lone_angle_bracket_is_text():
    events = parse_all("2 < 3 and 4 > 1")
    assert _texts(events) == "2 < 3 and 4 > 1"
    assert _calls(events) == []


def test_angle_bracket_at_end_of_stream_is_released():
    """A trailing '<' that never became a tag must still be shown."""
    parser = ToolCallParser()
    events = parser.feed("compare: a <") + parser.flush()
    assert _texts(events) == "compare: a <"


def test_partial_tag_prefix_is_held_then_released():
    """'<muse_t' must be held, because it could still become <muse_tool."""
    parser = ToolCallParser()
    held = parser.feed("output: <muse_t")
    assert _texts(held) == "output: "
    assert parser.pending is True

    # It turns out to be ordinary text.
    released = parser.feed("ime is 3pm") + parser.flush()
    assert _texts(released) == "<muse_time is 3pm"


# --------------------------------------------------------------------------- #
# tool tags
# --------------------------------------------------------------------------- #


def test_simple_tool_call():
    events = parse_all(
        'before <muse_tool name="read_file">{"path": "a.py"}</muse_tool> after'
    )
    calls = _calls(events)
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "a.py"}
    assert _texts(events) == "before  after"


def test_tool_tag_markup_never_leaks_into_text():
    events = parse_all(
        'Sure.\n<muse_tool name="edit_file">{"path": "x.py", "new_text": "y"}</muse_tool>'
    )
    text = _texts(events)
    assert "<muse_tool" not in text
    assert "</muse_tool>" not in text
    assert "edit_file" not in text
    assert text == "Sure.\n"


@pytest.mark.parametrize(
    "chunks",
    [
        ['<muse_tool name="read_file">{"path": "a.py"}</muse_tool>'],
        ['<muse_to', 'ol name="read_file">{"path": "a.py"}</muse_tool>'],
        ['<muse_tool', ' name="read_file">', '{"path":', ' "a.py"}', '</muse_tool>'],
        ['<muse_tool name="read_file">{"path": "a.p', 'y"}</muse', '_tool>'],
        ['<', 'muse_tool', ' name=', '"read_file"', '>', '{"path":"a.py"}', '</muse_tool>'],
    ],
)
def test_tag_survives_arbitrary_chunking(chunks):
    """Whatever the chunk boundaries, one call comes out and no markup leaks."""
    parser = ToolCallParser()
    events = []
    for chunk in chunks:
        events.extend(parser.feed(chunk))
    events.extend(parser.flush())

    calls = _calls(events)
    assert len(calls) == 1, f"expected 1 call, got {calls}"
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "a.py"}
    assert "<muse_tool" not in _texts(events)


def test_multiple_tool_calls_in_one_reply():
    events = parse_all(
        '<muse_tool name="list_files">{"path": "."}</muse_tool>'
        "middle"
        '<muse_tool name="read_file">{"path": "b.py"}</muse_tool>'
    )
    calls = _calls(events)
    assert [c.name for c in calls] == ["list_files", "read_file"]
    assert _texts(events) == "middle"


def test_single_quoted_name_attribute():
    events = parse_all("<muse_tool name='read_file'>{\"path\": \"a\"}</muse_tool>")
    assert _calls(events)[0].name == "read_file"


def test_unquoted_name_attribute():
    events = parse_all("<muse_tool name=list_files>{}</muse_tool>")
    assert _calls(events)[0].name == "list_files"


def test_attribute_order_and_extra_attributes():
    events = parse_all(
        '<muse_tool id="9" name="run_shell" note="x">{"command": "ls"}</muse_tool>'
    )
    call = _calls(events)[0]
    assert call.name == "run_shell"
    assert call.arguments == {"command": "ls"}


def test_whitespace_inside_closing_tag():
    events = parse_all('<muse_tool name="read_file">{"path": "a"}</muse_tool  >')
    assert _calls(events)[0].name == "read_file"


def test_nested_angle_brackets_in_json_string():
    events = parse_all(
        '<muse_tool name="edit_file">{"path": "a", "new_text": "if x < 3: pass"}</muse_tool>'
    )
    assert _calls(events)[0].arguments["new_text"] == "if x < 3: pass"


def test_multiline_json_body():
    events = parse_all(
        '<muse_tool name="edit_file">{\n  "path": "a.py",\n  "new_text": "x\\ny"\n}'
        "</muse_tool>"
    )
    call = _calls(events)[0]
    assert call.arguments == {"path": "a.py", "new_text": "x\ny"}


# --------------------------------------------------------------------------- #
# malformed input
# --------------------------------------------------------------------------- #


def test_truncated_tag_reports_error():
    parser = ToolCallParser()
    events = parser.feed('<muse_tool name="read_file">{"path": "a"') + parser.flush()
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert "truncated" in errors[0].message.lower()
    assert errors[0].name == "read_file"


def test_unclosed_open_tag_reports_error():
    parser = ToolCallParser()
    events = parser.feed("<muse_tool name=\"read_file\"") + parser.flush()
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert ">" in errors[0].message


def test_missing_name_reports_error():
    events = parse_all("<muse_tool>{\"path\": \"a\"}</muse_tool>")
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert "name" in errors[0].message.lower()


def test_invalid_json_reports_actionable_error():
    events = parse_all('<muse_tool name="read_file">not json at all</muse_tool>')
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert "json" in errors[0].message.lower()


def test_non_object_json_reports_error():
    events = parse_all('<muse_tool name="read_file">[1, 2, 3]</muse_tool>')
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert "object" in errors[0].message.lower()


def test_oversized_tag_is_discarded_not_buffered_forever():
    parser = ToolCallParser()
    big = "x" * (1 << 20)
    payload = '<muse_tool name="edit_file">{"path": "' + big
    events = parser.feed(payload) + parser.flush()
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert errors, "oversized tag should be reported"
    assert any("1 MiB" in e.message or "limit" in e.message.lower() for e in errors)
    assert parser.pending is False


# --------------------------------------------------------------------------- #
# JSON repair
# --------------------------------------------------------------------------- #


def test_repair_strips_markdown_fence():
    payload, repaired, notes = repair_json_body('```json\n{"path": "a.py"}\n```')
    assert payload == {"path": "a.py"}
    assert repaired is True
    assert notes


def test_repair_strips_trailing_comma():
    payload, repaired, _ = repair_json_body('{"path": "a.py", "n": 1,}')
    assert payload == {"path": "a.py", "n": 1}
    assert repaired is True


def test_repair_extracts_embedded_object():
    payload, repaired, _ = repair_json_body('here you go: {"path": "a.py"} thanks')
    assert payload == {"path": "a.py"}
    assert repaired is True


def test_repair_strips_stray_backticks():
    payload, _repaired, _ = repair_json_body('`{"path": "a.py"}`')
    assert payload == {"path": "a.py"}


def test_repair_leaves_clean_json_untouched():
    payload, repaired, _ = repair_json_body('{"path": "a.py"}')
    assert payload == {"path": "a.py"}
    assert repaired is False


def test_repair_empty_body_is_empty_dict():
    payload, _repaired, notes = repair_json_body("   ")
    assert payload == {}
    assert notes


def test_repaired_call_is_flagged():
    events = parse_all(
        '<muse_tool name="list_files">```json\n{"path": ".",}\n```</muse_tool>'
    )
    call = _calls(events)[0]
    assert call.repaired is True
    assert call.arguments == {"path": "."}


# --------------------------------------------------------------------------- #
# state handling
# --------------------------------------------------------------------------- #


def test_parser_resets_between_tags():
    parser = ToolCallParser()
    events = parser.feed('<muse_tool name="a">{"x": 1}</muse_tool>')
    events += parser.feed('<muse_tool name="b">{"y": 2}</muse_tool>')
    events += parser.flush()
    calls = _calls(events)
    assert [c.name for c in calls] == ["a", "b"]
    assert calls[1].arguments == {"y": 2}


def test_inside_tool_tag_flag():
    parser = ToolCallParser()
    parser.feed('<muse_tool name="read_file">{"path":')
    assert parser.inside_tool_tag is True
    parser.feed(' "a"}</muse_tool>')
    assert parser.inside_tool_tag is False


def test_text_after_tool_tag_is_emitted():
    parser = ToolCallParser()
    events = parser.feed('<muse_tool name="a">{}</muse_tool>and then some text')
    events += parser.flush()
    assert _texts(events) == "and then some text"


def test_uppercase_tags_stream_correctly():
    parser = ToolCallParser()
    events = []
    for char in '<MUSE_TOOL name="read_file">{"path": "a.py"}</MUSE_TOOL>':
        events += parser.feed(char)
    events += parser.flush()
    assert _calls(events)[0].arguments == {"path": "a.py"}
    assert _texts(events) == ""


def test_closing_tag_inside_json_string_across_chunks():
    payload = {"new_text": 'before " </muse_tool> \\ after </MUSE_TOOL >'}
    source = '<muse_tool name="edit_file">' + json.dumps(payload) + '</muse_tool>AFTER'
    for size in (1, 3, 11, len(source)):
        parser = ToolCallParser()
        events = []
        for offset in range(0, len(source), size):
            events += parser.feed(source[offset:offset + size])
        events += parser.flush()
        assert len(_calls(events)) == 1
        assert _calls(events)[0].arguments == payload
        assert _texts(events) == "AFTER"


def test_oversized_tag_does_not_leak_remaining_json():
    parser = ToolCallParser()
    events = parser.feed('<muse_tool name="edit_file">{"new_text":"' + 'x' * (1 << 20))
    events += parser.feed('RESIDUAL </muse_tool> STILL_IN_STRING"}</muse_')
    events += parser.feed('tool>AFTER_TEXT')
    events += parser.flush()
    assert len([e for e in events if isinstance(e, ToolParseError)]) == 1
    assert _texts(events) == "AFTER_TEXT"
    assert not parser.pending


def test_complete_oversized_tag_is_rejected():
    events = parse_all('<muse_tool name="edit_file">{"text":"' + '汉' * (1 << 19)
                       + '"}</muse_tool>AFTER')
    assert len([e for e in events if isinstance(e, ToolParseError)]) == 1
    assert _calls(events) == []
    assert _texts(events) == "AFTER"


def test_unterminated_json_string_does_not_accept_embedded_closing_tag():
    events = parse_all('<muse_tool name="edit_file">{"text":"inside </muse_tool>')
    errors = [e for e in events if isinstance(e, ToolParseError)]
    assert len(errors) == 1
    assert "truncated" in errors[0].message
    assert _texts(events) == ""


def test_non_json_with_quote_still_closes():
    events = parse_all('<muse_tool name="edit_file">broken "text</muse_tool>AFTER')
    assert len([e for e in events if isinstance(e, ToolParseError)]) == 1
    assert _texts(events) == "AFTER"
