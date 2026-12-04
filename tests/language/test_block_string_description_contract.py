"""Contract tests for multi-line GraphQL block-string descriptions.

A GraphQL block string (``\"\"\"...\"\"\"``) has two distinct
representations that must be kept on opposite sides of the normalization
boundary:

* the **source text form** -- the exact lexical token spanned by
  ``StringValueNode.loc``.  It retains the original common indentation,
  CRLF/LF line endings, whitespace on blank lines and the ``\\\"\"\"``
  escape spelling;
* the **parsed semantic value** -- ``StringValueNode.value`` after the
  BlockStringValue algorithm: common indentation is removed (the first raw
  line is exempt), leading/trailing blank lines are trimmed, CRLF is
  folded to LF, and the only block-string escape ``\\\"\"\"`` decodes to
  ``\"\"\"`` while its introducing backslash is dropped.

``print_ast`` turns a semantic value back into canonical block-string
source and re-indents every line to fit its SDL context.  The tests below
pin both sides of the contract for the reversible cases (canonical source
is reproduced, modulo the trailing newline the printer never emits) and
the irreversible cases (the original source morphology cannot be
reconstructed, but the semantic value survives print/re-parse and the
canonical form is stable).
"""

from graphql.language import parse, print_ast

from ..utils import dedent

Q = '"""'
BS = "\\"


def field_description(sdl):
    """Parse an SDL document and return (document, first field description)."""
    document = parse(sdl)
    description = document.definitions[0].fields[0].description
    assert description is not None
    return document, description


def source_text(node):
    """Return the exact source text covered by a node's location."""
    location = node.loc
    assert location is not None
    return location.source.body[location.start : location.end]


def print_reparse_field(sdl):
    """Parse SDL, print the AST and parse the printed document again."""
    document, description = field_description(sdl)
    printed = print_ast(document)
    reparsed = parse(printed)
    re_description = reparsed.definitions[0].fields[0].description
    assert re_description is not None
    return description, printed, re_description


def assert_canonical_print_is_stable(printed):
    """Printing a printed document yields exactly the same text again."""
    assert print_ast(parse(printed)) == printed


def type_document(lines):
    """Wrap already-indented body lines in a minimal ``type Foo`` document."""
    return "\n".join(["type Foo {", *lines, "}"])


def describe_source_text_and_semantic_value():
    def pins_lexical_slice_and_normalized_value_for_common_indent():
        source = dedent("""
            type Foo {
              \"\"\"
              A description
              with two lines
              \"\"\"
              bar: String
            }
            """)

        _document, description = field_description(source)

        # The semantic value has the common two-space indentation removed.
        assert description.block is True
        assert description.value == "A description\nwith two lines"
        # The source token slice keeps the original indented morphology.
        assert source_text(description) == (
            Q + "\n  A description\n  with two lines\n  " + Q
        )

    def keeps_deeper_indentation_in_source_slice_but_dedents_value():
        source = type_document(
            [
                "    " + Q,
                "    A description",
                "    with two lines",
                "    " + Q,
                "    bar: String",
            ]
        )

        _document, description = field_description(source)

        assert description.value == "A description\nwith two lines"
        assert source_text(description) == (
            Q + "\n    A description\n    with two lines\n    " + Q
        )

    def normalizes_crlf_to_lf_only_in_the_semantic_value():
        source = (
            "type Foo {\r\n"
            "  " + Q + "\r\n"
            "  A\r\n"
            "  B\r\n"
            "  " + Q + "\r\n"
            "  bar: String\r\n"
            "}\r\n"
        )

        _document, description = field_description(source)

        # The lexer joins block lines with LF.
        assert description.value == "A\nB"
        # The lexical slice still contains the original CRLF bytes.
        assert source_text(description) == Q + "\r\n  A\r\n  B\r\n  " + Q

    def strips_leading_blank_lines_during_normalization():
        source = dedent("""
            type Foo {
              \"\"\"

              A description after blanks
              \"\"\"
              bar: String
            }
            """)

        _document, description = field_description(source)

        assert description.value == "A description after blanks"
        assert source_text(description) == (
            Q + "\n\n  A description after blanks\n  " + Q
        )

    def strips_trailing_blank_lines_during_normalization():
        source = dedent("""
            type Foo {
              \"\"\"
              A description

              \"\"\"
              bar: String
            }
            """)

        _document, description = field_description(source)

        assert description.value == "A description"
        assert source_text(description) == Q + "\n  A description\n\n  " + Q

    def preserves_internal_blank_lines_and_normalizes_their_whitespace():
        # An entirely empty internal blank line stays an empty line in value.
        empty_blank_source = type_document(
            ["  " + Q, "  A", "", "  B", "  " + Q, "  bar: String"]
        )
        _doc, empty_blank_desc = field_description(empty_blank_source)
        assert empty_blank_desc.value == "A\n\nB"
        assert source_text(empty_blank_desc) == Q + "\n  A\n\n  B\n  " + Q

        # A blank line carrying common indentation is normalized to empty too.
        spaced_blank_source = type_document(
            ["  " + Q, "  A", "  ", "  B", "  " + Q, "  bar: String"]
        )
        _doc, spaced_blank_desc = field_description(spaced_blank_source)
        assert spaced_blank_desc.value == "A\n\nB"
        assert source_text(spaced_blank_desc) == Q + "\n  A\n  \n  B\n  " + Q

    def exempts_first_content_line_from_dedent_when_it_follows_opening_quotes():
        # The first content line shares the opening delimiter line; per the
        # BlockStringValue algorithm the first raw line is never dedented, so
        # its two leading spaces are semantic content.  The two spaces before
        # the second line are common indentation and are removed.
        source = type_document(
            [
                "  " + Q + "  hello",
                "  world" + Q,
                "  bar: String",
            ]
        )

        _document, description = field_description(source)

        assert description.value == "  hello\nworld"
        assert source_text(description) == Q + "  hello\n  world" + Q

    def treats_tabs_as_indentation_characters():
        source = "type Foo {\n\t" + Q + "\n\tA\n\tB\n\t" + Q + "\n\tbar: String\n}\n"

        _document, description = field_description(source)

        assert description.value == "A\nB"
        assert source_text(description) == Q + "\n\tA\n\tB\n\t" + Q

    def decodes_the_triple_quote_escape_and_drops_its_backslash():
        # Source spelling:  triple \"""   (backslash introduces the escape).
        source = type_document(
            ["  " + Q, "  triple " + BS + Q, "  " + Q, "  bar: String"]
        )

        _document, description = field_description(source)

        # The value contains the three quotes but no escape backslash.
        assert description.value == "triple " + Q
        assert BS not in description.value
        # The source slice preserves the escaped spelling verbatim.
        assert source_text(description) == (Q + "\n  triple " + BS + Q + "\n  " + Q)

    def treats_all_other_backslash_sequences_as_literal_text():
        # Inside block strings there are no \n / \t / \" / \\ escapes; only
        # \"\"\" is decoded.  The spellings below are backslash + letter and
        # must survive as literal characters in the semantic value.
        source = type_document(
            [
                "  " + Q,
                "  path C:" + BS + "temp" + BS + "nfile",
                "  " + Q,
                "  bar: String",
            ]
        )

        _document, description = field_description(source)

        expected_value = "path C:" + BS + "temp" + BS + "nfile"
        assert description.value == expected_value
        # The backslash-n spelling is not folded into a real newline.
        assert "\n" not in description.value
        assert BS + "nfile" in description.value


def describe_print_reparse_reversible_contract():
    def reproduces_canonical_indented_description_modulo_final_newline():
        source = (
            "\n".join(
                [
                    "type Foo {",
                    "  " + Q,
                    "  A description",
                    "  with two lines",
                    "  " + Q,
                    "  bar: String",
                    "}",
                ]
            )
            + "\n"
        )

        description, printed, re_description = print_reparse_field(source)

        # The printer never emits a trailing newline for the whole document.
        assert printed == source[:-1]
        assert description.value == "A description\nwith two lines"
        assert re_description.value == description.value
        assert re_description.block is True
        assert_canonical_print_is_stable(printed)

    def keeps_column_zero_top_level_description_canonical():
        source = "\n".join([Q, "A top level", "description", Q, "type Foo"]) + "\n"

        document = parse(source)
        description = document.definitions[0].description
        assert description is not None
        printed = print_ast(document)

        assert printed == source[:-1]
        assert description.value == "A top level\ndescription"
        assert source_text(description) == Q + "\nA top level\ndescription\n" + Q

        re_document = parse(printed)
        re_description = re_document.definitions[0].description
        assert re_description is not None
        assert re_description.value == description.value
        assert_canonical_print_is_stable(printed)

    def keeps_single_line_block_description_on_one_line():
        source = "type Foo {\n  " + Q + "Short." + Q + "\n  bar: String\n}\n"

        description, printed, re_description = print_reparse_field(source)

        assert printed == source[:-1]
        assert description.value == "Short."
        assert source_text(description) == Q + "Short." + Q
        assert re_description.value == "Short."
        assert_canonical_print_is_stable(printed)

    def expands_value_longer_than_seventy_characters_into_multiple_lines():
        short_value = "x" * 70
        short_source = "type Foo {\n  " + Q + short_value + Q + "\n  bar: String\n}\n"
        _desc, short_printed, short_re = print_reparse_field(short_source)
        assert short_printed == (
            "type Foo {\n  " + Q + short_value + Q + "\n  bar: String\n}"
        )
        assert short_re.value == short_value
        assert_canonical_print_is_stable(short_printed)

        long_value = "x" * 71
        long_source = "type Foo {\n  " + Q + long_value + Q + "\n  bar: String\n}\n"
        _desc, long_printed, long_re = print_reparse_field(long_source)

        assert long_printed == "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  " + long_value,
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        assert long_re.value == long_value
        assert_canonical_print_is_stable(long_printed)

    def reindents_argument_description_in_multiline_arguments():
        source = dedent("""
            type Foo {
              bar(
                \"\"\"
                Argument
                description
                \"\"\"
                baz: String
              ): String
            }
            """)

        document = parse(source)
        argument_description = (
            document.definitions[0].fields[0].arguments[0].description
        )
        assert argument_description is not None
        assert argument_description.value == "Argument\ndescription"

        printed = print_ast(document)
        # The argument list adds an extra indentation level around the
        # description block; the printer reproduces the canonical source.
        assert printed == source
        re_document = parse(printed)
        re_argument = re_document.definitions[0].fields[0].arguments[0].description
        assert re_argument is not None
        assert re_argument.value == "Argument\ndescription"
        assert_canonical_print_is_stable(printed)

    def roundtrips_enum_value_descriptions_in_both_layouts():
        source = dedent("""
            enum Color {
              \"\"\"Red color.\"\"\"
              RED
              \"\"\"
              Green color
              with lines
              \"\"\"
              GREEN
            }
            """)

        document = parse(source)
        values = document.definitions[0].values
        assert values[0].description is not None
        assert values[0].description.value == "Red color."
        assert values[1].description is not None
        assert values[1].description.value == "Green color\nwith lines"

        printed = print_ast(document)
        assert printed == source

        re_document = parse(printed)
        re_values = re_document.definitions[0].values
        assert re_values[0].description is not None
        assert re_values[0].description.value == "Red color."
        assert re_values[1].description is not None
        assert re_values[1].description.value == "Green color\nwith lines"
        assert_canonical_print_is_stable(printed)

    def reproduces_canonical_spelling_for_quote_and_slash_endings():
        # Each row is (label, source content line text, semantic value).
        # The source already uses the printer's canonical separated layout,
        # so the whole document must round-trip byte-for-byte (minus the
        # final newline).
        rows = [
            (
                "trailing single quote",
                '  He said "',
                'He said "',
            ),
            (
                "trailing double quotes",
                '  x = ""',
                'x = ""',
            ),
            (
                "trailing triple quotes escaped",
                "  triple " + BS + Q,
                "triple " + Q,
            ),
            (
                "trailing backslash",
                "  backslash " + BS,
                "backslash " + BS,
            ),
        ]

        for label, content_line, expected_value in rows:
            source = "\n".join(
                [
                    "type Foo {",
                    "  " + Q,
                    content_line,
                    "  " + Q,
                    "  bar: String",
                    "}",
                ]
            )
            description, printed, re_description = print_reparse_field(source)

            assert description.value == expected_value, label
            assert re_description.value == expected_value, label
            assert printed == source, label
            assert_canonical_print_is_stable(printed)


def describe_print_reparse_irreversible_contract():
    def canonicalizes_over_indented_source_to_two_space_indent():
        source = type_document(
            [
                "    " + Q,
                "    A description",
                "    with two lines",
                "    " + Q,
                "    bar: String",
            ]
        )

        description, printed, re_description = print_reparse_field(source)

        # The original four-space morphology is gone in the printed form...
        assert printed != source
        assert printed == "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  A description",
                "  with two lines",
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        # ...but the normalized semantic value is unchanged.
        assert description.value == "A description\nwith two lines"
        assert re_description.value == description.value
        assert source_text(re_description) == (
            Q + "\n  A description\n  with two lines\n  " + Q
        )
        assert_canonical_print_is_stable(printed)

    def canonicalizes_crlf_source_to_lf():
        source = (
            "type Foo {\r\n"
            "  " + Q + "\r\n"
            "  A\r\n"
            "  B\r\n"
            "  " + Q + "\r\n"
            "  bar: String\r\n"
            "}\r\n"
        )

        description, printed, re_description = print_reparse_field(source)

        assert printed != source
        assert "\r" not in printed
        assert printed == "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  A",
                "  B",
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        assert description.value == "A\nB"
        assert re_description.value == "A\nB"
        assert_canonical_print_is_stable(printed)

    def collapses_trimmed_blank_line_blocks_to_single_line():
        rows = [
            (
                "leading blank lines",
                [
                    "  " + Q,
                    "",
                    "  A description after blanks",
                    "  " + Q,
                    "  bar: String",
                ],
                "A description after blanks",
            ),
            (
                "trailing blank lines",
                [
                    "  " + Q,
                    "  A description",
                    "",
                    "  " + Q,
                    "  bar: String",
                ],
                "A description",
            ),
            (
                "leading and trailing blank lines",
                [
                    "  " + Q,
                    "",
                    "  A description",
                    "",
                    "  " + Q,
                    "  bar: String",
                ],
                "A description",
            ),
        ]

        for label, body_lines, expected_value in rows:
            source = type_document(body_lines)
            description, printed, re_description = print_reparse_field(source)

            assert description.value == expected_value, label
            assert re_description.value == expected_value, label
            # Edge blank lines are trimmed and the short value prints as a
            # single-line block; the original multi-line morphology is lost.
            expected_printed = "\n".join(
                [
                    "type Foo {",
                    "  " + Q + expected_value + Q,
                    "  bar: String",
                    "}",
                ]
            )
            assert printed == expected_printed, label
            assert printed != source, label
            assert_canonical_print_is_stable(printed)

    def pads_empty_internal_blank_lines_when_reindenting():
        # Source has a truly empty internal blank line.  The printer's
        # indent() re-indents every newline, so the canonical printed form
        # carries two spaces on that blank line.  Both spellings parse to the
        # same value because whitespace-only blank lines normalize to empty.
        source = type_document(["  " + Q, "  A", "", "  B", "  " + Q, "  bar: String"])

        _description, printed, re_description = print_reparse_field(source)

        expected_printed = "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  A",
                "  ",
                "  B",
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        assert printed == expected_printed
        assert printed != source
        assert re_description.value == "A\n\nB"
        assert source_text(re_description) == Q + "\n  A\n  \n  B\n  " + Q
        assert_canonical_print_is_stable(printed)

    def restructures_first_line_indentation_while_preserving_value():
        source = type_document(
            [
                "  " + Q + "  hello",
                "  world" + Q,
                "  bar: String",
            ]
        )

        description, printed, re_description = print_reparse_field(source)

        assert description.value == "  hello\nworld"
        # The canonical print moves the first content line below the opening
        # delimiter and re-indents the whole block by the field context:
        # the two semantic spaces before "hello" become four source spaces.
        assert printed == "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "    hello",
                "  world",
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        assert printed != source
        assert re_description.value == "  hello\nworld"
        assert source_text(re_description) == (Q + "\n    hello\n  world\n  " + Q)
        assert_canonical_print_is_stable(printed)

    def canonicalizes_tab_indentation_to_spaces():
        source = "type Foo {\n\t" + Q + "\n\tA\n\tB\n\t" + Q + "\n\tbar: String\n}\n"

        _description, printed, re_description = print_reparse_field(source)

        assert "\t" not in printed
        assert printed == "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  A",
                "  B",
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )
        assert re_description.value == "A\nB"
        assert_canonical_print_is_stable(printed)

    def collapses_multiline_source_with_embedded_triple_quotes_to_one_line():
        # The triple quotes are in the middle of the value (not at its end),
        # so after decoding the value is a short single line and the printer
        # chooses the one-line block layout, escaping the embedded quotes.
        source = type_document(
            [
                "  " + Q,
                "  uses " + BS + Q + " delimiter",
                "  " + Q,
                "  bar: String",
            ]
        )

        description, printed, re_description = print_reparse_field(source)

        expected_value = "uses " + Q + " delimiter"
        assert description.value == expected_value
        assert printed == "\n".join(
            [
                "type Foo {",
                "  " + Q + "uses " + BS + Q + " delimiter" + Q,
                "  bar: String",
                "}",
            ]
        )
        assert printed != source.rstrip("\n")
        assert re_description.value == expected_value
        assert_canonical_print_is_stable(printed)

    def keeps_data_backslash_distinct_from_triple_quote_escape():
        # The semantic value is one data backslash immediately followed by
        # three quote characters:  a \"""  (backslash is value content).
        # Its canonical source spelling needs TWO consecutive backslashes
        # before the quotes: the first is the literal data character, the
        # second introduces the \"\"\" escape.  Source backslash count and
        # value backslash count therefore differ by one.
        value_with_data_slash = "a " + BS + Q
        source = "\n".join(
            [
                "type Foo {",
                "  " + Q,
                "  a " + BS + BS + Q,
                "  " + Q,
                "  bar: String",
                "}",
            ]
        )

        document, description = field_description(source)
        assert description.value == value_with_data_slash
        # The lexical source slice contains both backslashes verbatim.
        assert source_text(description) == (Q + "\n  a " + BS + BS + Q + "\n  " + Q)

        printed = print_ast(document)
        # The printer emits the same canonical double-backslash spelling and
        # the document is otherwise the canonical layout (no final newline).
        assert printed == source
        re_description = parse(printed).definitions[0].fields[0].description
        assert re_description is not None
        assert re_description.value == value_with_data_slash
        # Exactly one backslash survives in the semantic value.
        assert re_description.value.count(BS) == 1
        assert_canonical_print_is_stable(printed)


def describe_end_to_end_roundtrip_invariants():
    def all_contract_sources_preserve_the_ast_after_print_and_reparse():
        sources = [
            dedent("""
                type Foo {
                  \"\"\"
                  A description
                  with two lines
                  \"\"\"
                  bar: String
                }
                """),
            type_document(
                [
                    "    " + Q,
                    "    A description",
                    "    with two lines",
                    "    " + Q,
                    "    bar: String",
                ]
            ),
            (
                "type Foo {\r\n"
                "  " + Q + "\r\n  A\r\n  B\r\n  " + Q + "\r\n"
                "  bar: String\r\n}\r\n"
            ),
            type_document(["  " + Q, "", "  A description", "  " + Q, "  bar: String"]),
            type_document(["  " + Q, "  A", "", "  B", "  " + Q, "  bar: String"]),
            type_document(["  " + Q + "  hello", "  world" + Q, "  bar: String"]),
            type_document(["  " + Q, "  triple " + BS + Q, "  " + Q, "  bar: String"]),
            type_document(
                [
                    "  " + Q,
                    "  path C:" + BS + "temp" + BS + "nfile",
                    "  " + Q,
                    "  bar: String",
                ]
            ),
            type_document(
                [
                    "  " + Q,
                    "  a " + BS + BS + Q,
                    "  " + Q,
                    "  bar: String",
                ]
            ),
        ]

        for index, source in enumerate(sources):
            original_ast = parse(source, no_location=True)
            printed = print_ast(parse(source))
            reprinted_ast = parse(printed, no_location=True)
            assert reprinted_ast == original_ast, f"AST changed for source #{index}"

    def every_printed_contract_document_is_idempotent():
        sources = [
            "type Foo {\n  " + Q + "Short." + Q + "\n  bar: String\n}\n",
            type_document(["  " + Q, "  A", "  B", "  " + Q, "  bar: String"]),
            type_document(
                [
                    "  " + Q,
                    '  He said "',
                    "  " + Q,
                    "  bar: String",
                ]
            ),
            type_document(["  " + Q, '  x = ""', "  " + Q, "  bar: String"]),
            type_document(["  " + Q, "  backslash " + BS, "  " + Q, "  bar: String"]),
        ]

        for index, source in enumerate(sources):
            printed = print_ast(parse(source))
            assert (
                print_ast(parse(printed)) == printed
            ), f"print not idempotent for source #{index}: {printed!r}"
