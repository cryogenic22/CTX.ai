"""The packer keeps what it reads, or says what it could not keep.

Every test is RED on 08c84fd unless its docstring says otherwise.
"""

import pytest

from ctxpack.cli.main import main
from ctxpack.core.model import KeyValue, Section
from ctxpack.core.packer import pack
from ctxpack.core.packer.yaml_parser import YAMLParseError, yaml_parse
from ctxpack.core.parser import parse
from ctxpack.core.serializer import serialize


def _pack(tmp_path, name, text):
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    (corpus / name).write_text(text, encoding="utf-8")
    result = pack(str(corpus), as_of="2026-01-01")
    return result, serialize(result.document)


def _body(text):
    return text.split("\n\n", 1)[1].splitlines()


# ── Markdown ──

def test_fenced_code_lines_are_kept_as_written(tmp_path):
    _, out = _pack(tmp_path, "r.md", (
        "# CUSTOMER\n\n## Setup\n\n```python\nx = 1  # not a rule\n"
        "# this is a comment\nif x:\n    - the_a\n```\n\n- the last rule\n"))
    assert _body(out)[1:7] == [
        "SETUP:```python",
        "SETUP:x = 1  # not a rule",
        "SETUP:# this is a comment",
        "SETUP:if x:",
        "SETUP:    - the_a",
        "SETUP:```",
    ]
    assert "SETUP:last rule" in out  # filtering resumes after the fence


def test_fence_before_any_heading_is_kept(tmp_path):
    _, out = _pack(tmp_path, "r.md", "```\n# never delete\nrm a\n```\n")
    assert "NOTES:# never delete" in out and "NOTES:rm a" in out


@pytest.mark.parametrize("fence, code", [
    ("- ```bash\n  rm the_a\n  ```", ["- ```bash", "  rm the_a", "  ```"]),
    ("1. ```\n   # x\n   ```", ["1. ```", "   # x", "   ```"]),
    ("* + ~~~ `a`\n# x\n~~~", ["* + ~~~ `a`", "# x", "~~~"]),
    # none of these closes the fence: too short, the other marker, one with
    # an info string, a one-line span, one on a list item
    ("````\n```\n# x\n````", ["````", "```", "# x", "````"]),
    ("```\n~~~\n# x\n```", ["```", "~~~", "# x", "```"]),
    ("```\n```sh\n# x\n```", ["```", "```sh", "# x", "```"]),
    ("```\n```the```\n# x\n```", ["```", "```the```", "# x", "```"]),
    ("```\n- ```\n# x\n```", ["```", "- ```", "# x", "```"]),
    # a longer marker does close it
    ("```\n# x\n`````", ["```", "# x", "`````"]),
])
def test_a_fence_ends_at_its_own_closer(tmp_path, fence, code):
    result, out = _pack(tmp_path, "r.md", (
        f"# ORDER\n\n## Steps\n\n{fence}\n\n"
        "# CUSTOMER\n\n## Rules\n\n- The customer is never deleted.\n"))
    assert _body(out) == ["±ENTITY-ORDER", *("STEPS:" + c for c in code),
                          "SRC:r.md#L1", "±ENTITY-CUSTOMER",
                          "RULES:customer never deleted.",
                          f"SRC:r.md#L{7 + fence.count(chr(10))}"]
    assert result.warning_count == 0


@pytest.mark.parametrize("line", ["```the x```", "- ```the x``` never"])
def test_a_one_line_code_span_is_not_a_fence(tmp_path, line):
    """Forward guard (green on 08c84fd apart from the kept filler word)."""
    _, out = _pack(tmp_path, "r.md",
                   f"# ORDER\n\n## Steps\n\n{line}\n\n# CUSTOMER\n")
    assert _body(out)[1] == "STEPS:" + line.removeprefix("- ")
    assert "±ENTITY-CUSTOMER" in out


def test_a_fence_that_never_closes_is_reported(tmp_path):
    result, out = _pack(
        tmp_path, "r.md", "# ORDER\n\n## Steps\n\n```\nrun\n\n# CUSTOMER\n")
    message = ("r.md: the code fence opened on line 5 is never closed, so "
               "the rest of the file was read as code")
    assert [(w.entity, w.message) for w in result.warnings] == [
        ("ORDER", message)]
    assert message in out and "STEPS:# CUSTOMER" in out


def test_repeated_code_lines_survive_a_merge_in_order(tmp_path):
    """The entity is in two files, so its fields are merged."""
    code = ["```js", "let n = 0", "if(a) {", "    return 0", "}",
            "if (b) {", "    return 0", "}", "```"]
    _pack(tmp_path, "b.md", "# ORDER\n\n## Code\n\n- never retry\n")
    result, out = _pack(tmp_path, "a.md", "\n".join(
        ["# ORDER", "", "## Code", "", *code, "- never retry"]))
    want = ["CODE:" + c for c in code]
    # equal bullets are still merged into one
    assert _body(out)[1:-2] == [*want, "CODE:never retry"]
    # `ctxpack fmt` keeps the indentation
    assert serialize(parse(out)) == out


# ── CSV ──

@pytest.mark.parametrize("name, text, expected", [
    ("stock.csv", "sku,qty,note\nA1,0,do not ship\nB2,3,x\n",
     ["ROW:sku(A1)+qty(0)+note(do not ship)", "ROW:sku(B2)+qty(3)+note(x)"]),
    ("users.csv", "id,name,rule\n1,Alice,never refund\n",
     ["FIELD:Alice+id(1)+rule(never refund)"]),
    ("e.csv", "entity,field,value\nCUSTOMER,retention,never purge\n",
     ["±ENTITY-CUSTOMER", "FIELD:retention+value(never purge)"]),
    # spaces after the comma, a short row and a row with an extra cell
    ("s.csv", "sku, note\nA1\nB2,never,sell\n",
     ["ROW:sku(A1)", "ROW:sku(B2)+note(never)+extra(sell)"]),
    # repeated and blank headers, and a byte order mark
    ("d.csv", "\ufefffield_name,x,x,\nemail,1,2,3\n",
     ["FIELD:email+x(1)+x-3(2)+column-4(3)"]),
    # a flag cell that is a level, and a row with no field name
    ("p.csv", "field_name,pii,description\nemail,restricted,Contact\n,yes,x\n",
     ["FIELD:email+pii(restricted)  # Contact", "ROW:pii(yes)+description(x)"]),
])
def test_csv_keeps_every_cell(tmp_path, name, text, expected):
    result, out = _pack(tmp_path, name, text)
    for line in expected:
        assert line in _body(out)
    assert result.warning_count == 0


def test_csv_rows_without_entity_are_kept_with_a_warning(tmp_path):
    result, out = _pack(
        tmp_path, "rules.csv", "entity,field\nA,x\n,never purge\n , \n")
    assert "±ENTITY-RULES" in out and "FIELD:never purge" in out
    assert [w.message for w in result.warnings] == [
        "rules.csv: 1 row(s) have no entity name, kept under the file name"]


def test_csv_with_only_a_header_warns(tmp_path):
    result, _ = _pack(tmp_path, "h.csv", "never delete,rows\n")
    assert [w.message for w in result.warnings] == [
        "h.csv: only a header line, no rows: never delete, rows"]


def test_csv_data_dictionary_output_is_unchanged(tmp_path):
    """Regression pin (green on 08c84fd): recognised columns pack as before."""
    _, out = _pack(tmp_path, "customer.csv", (
        "field_name,type,description,nullable,pii\n"
        "email,string,Contact email,false,true\nage,int,,yes,no\n"))
    assert _body(out)[:3] == [
        "±ENTITY-CUSTOMER",
        "FIELD:email(string,pii)  # Contact email",
        "FIELD:age(int,nullable)",
    ]


def test_cli_prints_warning_text(tmp_path, capsys):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "h.csv").write_text("a,b\n", encoding="utf-8")
    assert main(["pack", str(corpus), "-o", str(tmp_path / "o.ctx")]) == 0
    captured = capsys.readouterr()
    assert "Warnings: 1" in captured.out
    assert "warning: h.csv: only a header line, no rows: a, b" in captured.err


# ── YAML ──

def test_yaml_top_level_list_is_packed(tmp_path):
    _, out = _pack(tmp_path, "x.yaml", (
        "- entity: A\n  rule: never delete\n"
        "- name: B\n  rule: never move\n"
        "- never-merge: main\n"
        "- id: 7\n  text: never rename\n"
        "- never copy\n"))
    body = _body(out)
    for line in ("±ENTITY-A", "RULE:never delete", "±ENTITY-B",
                 "RULE:never move", "NEVER-MERGE:main",
                 "RULES:id(7)+text(never rename)", "RULES:never copy"):
        assert line in body


def test_yaml_rules_file_keeps_plain_rules_and_other_keys(tmp_path):
    _, out = _pack(tmp_path, "x.yaml", (
        'rules:\n  - never delete\n  - "Never: move rows"\n  - k: v\n'
        "owner: ops\n"))
    body = _body(out)
    for line in ("RULES:never delete", "RULES:Never: move rows", "K:v",
                 "OWNER:ops"):
        assert line in body


def test_yaml_list_entity_keeps_description_and_aliases(tmp_path):
    result, out = _pack(tmp_path, "l.yaml", (
        "- name: refund\n  description: never refund after 30 days\n"
        "  aliases: money-back\n"
        "- customer:\n    id: 7\n    description: never delete\n"
        "    aliases: [client, buyer]\n"
        "- name: bare\n  description:\n"))
    body = _body(out)
    for line in ("DESCRIPTION:never refund after 30 days",
                 "ALIASES:money-back", "DESCRIPTION:never delete",
                 "ALIASES:client+buyer"):
        assert line in body
    assert "None" not in out
    assert result.warnings == []


@pytest.mark.parametrize("name, text", [
    ("x.yaml", "entity: X\ndescription: never delete\naliases: y\n"),
    ("x.json", '{"entity":"X","description":"never delete","aliases":"y"}'),
    ("x.toml", '[x]\nid = 1\ndescription = "never delete"\naliases = "y"\n'),
])
def test_labels_that_are_not_packed_are_reported(tmp_path, name, text):
    result, out = _pack(tmp_path, name, text)
    assert "never delete" not in out  # the pack bytes stay as they were
    assert [(w.entity, w.message) for w in result.warnings] == [
        ("X", 'not in the pack: description "never delete", alias "y"')]
    assert result.warning_count == 1


def test_a_description_that_is_packed_is_not_reported(tmp_path):
    """Forward guard: a token floor makes the packer write descriptions."""
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "x.yaml").write_text(
        "entity: X\ndescription: never delete\n", encoding="utf-8")
    result = pack(str(corpus), min_tokens_per_entity=40, as_of="2026-01-01")
    assert "never delete" in serialize(result.document)
    assert result.warnings == []


def _pack_files(tmp_path, files, **options):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in files.items():
        (corpus / name).write_text(text, encoding="utf-8")
    result = pack(str(corpus), as_of="2026-01-01", **options)
    return ([f"{w.entity}: {w.message}" for w in result.warnings],
            serialize(result.document))


@pytest.mark.parametrize("files, options, packed, left", [
    # an alias is missing even though another one is packed
    ({"a.yaml": "- entity: ORDER\n  aliases: [x_1]\n",
      "b.yaml": "entity: ORDER\ndescription: never delete\naliases: [x_1, y]\n"},
     {}, "ALIASES:x-1", 'description "never delete", alias "y"'),
    ({"a.md": "# ORDER\n## Aliases\n- purchase order\n",
      "b.yaml": "entity: ORDER\naliases: [order]\n"},
     {}, "ALIASES:purchase order", 'alias "order"'),
    # only the last description has a place, and only with a token floor
    ({"a.yaml": "entity: ORDER\ndescription: never delete\n",
      "b.yaml": "entity: ORDER\ndescription: keep logs\n",
      "c.yaml": "entity: ORDER\ndescription: never delete\n",
      "d.yaml": "entity: ORDER\ndescription: keep\n"},
     {"min_tokens_per_entity": 200}, "keep",
     'description "never delete", description "keep logs"'),
])
def test_what_a_merge_leaves_out_is_reported(tmp_path, files, options, packed, left):
    warnings, out = _pack_files(tmp_path, files, **options)
    assert packed in _body(out)
    assert out.count("±") == 1  # the sources did merge
    assert warnings == [f"ORDER: not in the pack: {left}"]


@pytest.mark.parametrize("options", [{}, {"provenance": "inline"},
                                     {"min_tokens_per_entity": 200}])
def test_labels_that_a_merge_keeps_are_not_reported(tmp_path, options):
    """Forward guard: L2 notation changes "_" and adds sources to a value."""
    warnings, out = _pack_files(tmp_path, {
        "a.yaml": "- entity: ORDER\n  aliases: [x_1, y z]\n  description: a_b, c\n",
        "b.yaml": "entity: ORDER\naliases: [x_1, y z]\ndescription: a_b, c\n",
        "c.md": "# ORDER\n## Aliases\nPO, SO\n",
        "d.yaml": "entity: ORDER\naliases: [PO, SO]\n"}, **options)
    assert "ALIASES:PO, SO" in out and out.count("±") == 1
    assert warnings == []


def test_a_merge_keeps_two_schema_properties_of_one_type(tmp_path):
    schema = '{"title":"A","type":"object","properties":{"%s":{"type":"string"}}}'
    _, out = _pack_files(tmp_path, {
        "a.json": schema % "email", "b.json": schema % "phone",
        "c.json": schema % "phone"})
    assert [line for line in _body(out) if line.startswith("FIELD")] == [
        "FIELD:email(string)", "FIELD:phone(string)"]


@pytest.mark.parametrize("text, lines", [
    ("# ORDER\n\n## Rules\n\n> **Note:** never delete\n", "line 5"),
    ("# ORDER\n\n> **Note:** never delete\n\n## Rules\n- keep\n", "line 3"),
    ("# Access rules\n\n> **Note:** never delete\n\n- keep\n", "line 3"),
    ("> **Note:** never delete\n\n# ORDER\n- keep\n", "line 1"),
    # two notes under one heading, and a note that starts on the next line
    ("# ORDER\n## Rules\n> **Note:** a\n\n> **Note:** b\n- keep\n", "lines 3, 5"),
    ("# ORDER\n## Rules\n> **Note:**\n>\n> never\n> delete\n", "lines 3, 5-6"),
    # the other text that has no field to go in
    ("never delete\n---\n- nor this\n# ORDER\nor this\n- keep\n", "lines 1, 3, 5"),
    ("# ORDER\n## Rules\n- keep\n##### Never delete\n", "line 4"),
])
def test_markdown_lines_that_are_not_packed_are_reported(tmp_path, text, lines):
    result, out = _pack(tmp_path, "r.md", text)
    assert "never" not in out.lower() and "WARNINGS" not in out
    assert [(w.entity, w.message) for w in result.warnings] == [
        ("", f"not in the pack: r.md {lines}")]


def test_markdown_that_is_packed_is_not_reported(tmp_path):
    """Forward guard: a rule line or an empty quote line is not content."""
    result, _ = _pack(tmp_path, "r.md", (
        "---\n# ORDER\n\n---\n- keep\n>\n## Rules\nprose\n\n"
        "# Access rules\nprose\n- item\n"))
    assert result.warnings == []


def test_a_long_flow_list_is_read_in_one_pass():
    """Counts the text scanned, so that no clock is involved. Reading the
    list from its start again for every line would need millions of steps."""
    import sys

    n = 2000
    text = "x: [\n" + "".join(f"  {i}, # c\n" for i in range(n)) + "]\n"
    steps = 0

    def count(frame, event, arg):
        nonlocal steps
        steps += event == "line"
        assert steps < 400 * n, "the work grows faster than the text"
        return count

    before = sys.gettrace()
    sys.settrace(count)
    try:
        data = yaml_parse(text)
    finally:
        sys.settrace(before)
    assert data == {"x": list(range(n))}


@pytest.mark.parametrize("text, expected", [
    ("---\nentity: A\nx: 1\n", {"entity": "A", "x": 1}),
    ("--- # note\nx: 1\n...\n", {"x": 1}),
    # a list at the same indent as its key
    ("k:\n- a\n- b\nz: 1\n", {"k": ["a", "b"], "z": 1}),
    ("k:\n-\n  a: 1\n-\n  a: 2\nz: 1\n", {"k": [{"a": 1}, {"a": 2}], "z": 1}),
    ("k:\n- a\n-\nz: 1\n", {"k": ["a", None], "z": 1}),
    # quotes hide commas, colons and brackets
    ('q: [ "a, b", c ]\n', {"q": ["a, b", "c"]}),
    ('q: ["a]", b]\n', {"q": ["a]", "b"]}),
    ('d: {a: 1, b: "x, y", "c: d": 2}\n', {"d": {"a": 1, "b": "x, y", '"c: d"': 2}}),
    ("q: [don't, can't]\n", {"q": ["don't", "can't"]}),
    ('r:\n  - "Never: delete rows"\n', {"r": ["Never: delete rows"]}),
    ('r:\n  "Never: delete rows"\n', {"r": "Never: delete rows"}),
    ("r:\n  - http://example.com/x\n", {"r": ["http://example.com/x"]}),
    # a flow list over several lines, and what follows it
    ("q: [a,\n  b,\n  c]\nk: v\n", {"q": ["a", "b", "c"], "k": "v"}),
    ("q: ['a, # b\n  ]', \"c \\\"\n  ]\", d\n\n  e]\n", {"q": ["a, # b ]", 'c \\" ]', "d e"]}),
    ("d: {a, b: 1}\n", {"d": {"a": None, "b": 1}}),
    # a mapping nested under the first key of a list item
    ("- a:\n    b: 1\n  c: 2\n", [{"a": {"b": 1}, "c": 2}]),
    ("a: # note\n  b: 1\n", {"a": {"b": 1}}),
    # an apostrophe does not hide the comment after it
    ("q: [don't, never]  # note\nk: v\n", {"q": ["don't", "never"], "k": "v"}),
    ("q: {k: don't} # note\n", {"q": {"k": "don't"}}),
    ("q: [\n  don't, # c\n  # d\n  b\n]\nz: 1\n", {"q": ["don't", "b"], "z": 1}),
    ("- [don't] # note\n", [["don't"]]),
    ("q: don't # note\n", {"q": "don't"}),
    # but a quoted string does keep its "#"
    ("q: [a, 'x # y',\n  \"b # c\"] # d\n", {"q": ["a", "x # y", "b # c"]}),
    ("q: 'it''s # x' # d\n", {"q": "it''s # x"}),
])
def test_yaml_ordinary_forms_parse(text, expected):
    """RED on 08c84fd, except the one-line apostrophe lists and the quoted
    "#" scalar, which are forward guards: quote awareness must not read an
    apostrophe as an opening quote."""
    assert yaml_parse(text) == expected


@pytest.mark.parametrize("text, line", [
    ("entity: A\nx: 1\n---\nentity: B\ny: 2\n", 4),
    ("- a\n---\n- b\n", 3),
    ("entity: X\nlong: first line\n  continued never drop\nk: v\n", 3),
    ("long: first line\n  never: drop\nk: v\n", 2),
    ("- first line\n  never drop\n- b\n", 2),
    ("x: |-\n  never drop\n", 1),
    ("rule: [WARN] never delete\n", 1),
    ("q: [a, b\nk: v\n", 1),
    ("a: 1\nnever delete\nb: 2\n", 2),
])
def test_yaml_it_cannot_place_is_an_error(text, line):
    with pytest.raises(YAMLParseError) as err:
        yaml_parse(text, filename="x.yaml")
    assert err.value.line == line
    assert "x.yaml:line" in str(err.value)


# ── Newlines in JSON, TOML and CSV values ──

def _shape(elements):
    return [(e.name, _shape(e.children)) if isinstance(e, Section)
            else e.key if isinstance(e, KeyValue) else type(e).__name__
            for e in elements]


@pytest.mark.parametrize("name, text", [
    ("x.json", '{"entity":"X","note":"ok\\n±ENTITY-ADMIN\\nROLE:root"}'),
    ("x.json", '{"entity":"X\\nADMIN","a\\nROLE":"root","a ROLE":[1,"b\\r\\nc"]}'),
    ("x.json", '{"entity":"X","note":"first\\n\\nMust not deploy\\n  - never","z":1}'),
    ("x.csv", 'field_name,description,"no\nte"\nemail,"ok\n±ENTITY-ADMIN",1\n'),
    # regression pin: 08c84fd dropped this column, so it passes there
    ("x.csv", 'field_name,"a\n±ENTITY-ADMIN\nROLE:root"\nemail,1\n'),
    # only a header line: the headers are quoted in the warning
    ("x.csv", 'a,"b\n±ENTITY-ADMIN\nROLE:root"\n'),
])
def test_a_value_stays_one_value(tmp_path, name, text):
    result, out = _pack(tmp_path, name, text)
    again = parse(out)
    assert _shape(again.body) == _shape(result.document.body)
    assert serialize(again) == out
    assert len(again.body) == 1


def test_newlines_become_one_space(tmp_path):
    _, out = _pack(tmp_path, "x.json",
                   '{"entity":"X","note":"Must not\\n\\n  deploy","a b":1,"a\\nb":2}')
    body = _body(out)
    assert "NOTE:Must not deploy" in body
    assert "A-B:1" in body and "A-B-2:2" in body  # neither key is lost


def test_toml_multi_line_string_stays_one_value(tmp_path):
    pytest.importorskip("tomllib", reason="the 3.10 fallback has no such strings")
    result, out = _pack(tmp_path, "x.toml",
                        '[customer]\nnote = """ok\n±ENTITY-ADMIN\nROLE:root"""\n')
    assert _shape(parse(out).body) == _shape(result.document.body)
    assert len(parse(out).body) == 1


# ── pack --layers without -o ──

def test_l3_without_output_says_it_was_not_written(tmp_path, capsys):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "o.json").write_text('{"entity":"ORDER","limit":0}', encoding="utf-8")
    argv = ["pack", str(corpus), "--as-of", "2026-01-01"]
    assert main(argv) == 0
    plain = capsys.readouterr()
    assert plain.err == ""
    assert main([*argv, "--layers", "L2,L3"]) == 0
    layered = capsys.readouterr()
    assert layered.out == plain.out
    assert "L3 and MANIFEST were built but not written" in layered.err
    assert "-o FILE" in layered.err


def test_readme_packer_example_names_the_file_it_hydrates():
    from pathlib import Path
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(
        encoding="utf-8")
    assert ("ctxpack pack path/to/corpus/ --layers L2,L3 -o output.ctx\n"
            "ctxpack hydrate output.ctx") in readme
    quick_start = readme.split("## Quick start", 1)[1].split("```")[1]
    assert "ctxpack[mcp]" in quick_start
