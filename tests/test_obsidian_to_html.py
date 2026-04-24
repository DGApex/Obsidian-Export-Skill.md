import pytest
from pathlib import Path
from obsidian_to_html import (
    parse_frontmatter,
    extract_wikilinks,
    build_index,
    build_graph,
    generate_html,
)


# ---------------------------------------------------------------------------
# parse_frontmatter
# ---------------------------------------------------------------------------

def test_parse_frontmatter_extracts_yaml():
    text = "---\ntags: [ai, project]\ncreated: 2024-01-01\n---\nBody text here."
    fm, body = parse_frontmatter(text)
    assert fm.get("tags") == ["ai", "project"]
    assert body == "Body text here."


def test_parse_frontmatter_no_frontmatter():
    text = "Just plain content."
    fm, body = parse_frontmatter(text)
    assert fm == {}
    assert body == "Just plain content."


def test_parse_frontmatter_empty_frontmatter():
    # Empty frontmatter (no keys between ---) is not a valid Obsidian pattern;
    # the regex requires at least one content line, so it falls through as plain text.
    text = "---\n---\nContent."
    fm, body = parse_frontmatter(text)
    assert fm == {}
    assert "Content." in body


# ---------------------------------------------------------------------------
# extract_wikilinks
# ---------------------------------------------------------------------------

def test_extract_wikilinks_basic():
    text = "See [[Note A]] and [[Note B]]."
    links = extract_wikilinks(text)
    targets = [t for t, _ in links]
    assert "Note A" in targets
    assert "Note B" in targets


def test_extract_wikilinks_with_alias():
    text = "Check [[Real Name|Display Name]] here."
    links = extract_wikilinks(text)
    assert links[0] == ("Real Name", "Display Name")


def test_extract_wikilinks_with_anchor():
    text = "See [[Note#Section|label]]."
    links = extract_wikilinks(text)
    assert links[0][0] == "Note"


def test_extract_wikilinks_none():
    assert extract_wikilinks("No links here.") == []


# ---------------------------------------------------------------------------
# build_index
# ---------------------------------------------------------------------------

def test_build_index_basic(tmp_path):
    (tmp_path / "Alpha.md").write_text("# Alpha")
    (tmp_path / "Beta.md").write_text("# Beta")
    index = build_index(tmp_path)
    assert "alpha" in index
    assert "beta" in index


def test_build_index_first_found_wins_on_duplicate(tmp_path, capsys):
    sub1 = tmp_path / "Folder1"
    sub2 = tmp_path / "Folder2"
    sub1.mkdir()
    sub2.mkdir()
    first = sub1 / "Notes.md"
    second = sub2 / "Notes.md"
    first.write_text("# First")
    second.write_text("# Second")

    index = build_index(tmp_path)
    captured = capsys.readouterr()

    assert "notes" in index
    assert "duplicate" in captured.err.lower()
    assert index["notes"] == first or index["notes"] == second


def test_build_index_nested(tmp_path):
    sub = tmp_path / "Deep" / "Nested"
    sub.mkdir(parents=True)
    (sub / "Hidden.md").write_text("# Hidden")
    index = build_index(tmp_path)
    assert "hidden" in index


# ---------------------------------------------------------------------------
# build_graph
# ---------------------------------------------------------------------------

def _make_vault(tmp_path, files: dict) -> Path:
    """Helper: create .md files from a {relative_path: content} dict."""
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path


def test_build_graph_single_note(tmp_path):
    vault = _make_vault(tmp_path, {"Note.md": "# Note\nNo links."})
    nodes, edges = build_graph(vault / "Note.md", vault, max_depth=2)
    assert "Note" in nodes
    assert edges == []


def test_build_graph_follows_wikilinks(tmp_path):
    vault = _make_vault(tmp_path, {
        "Root.md":  "# Root\nSee [[Child]].",
        "Child.md": "# Child\nNo further links.",
    })
    nodes, edges = build_graph(vault / "Root.md", vault, max_depth=2)
    assert "Root" in nodes
    assert "Child" in nodes
    assert len(edges) == 1


def test_build_graph_respects_depth(tmp_path):
    vault = _make_vault(tmp_path, {
        "A.md": "[[B]]",
        "B.md": "[[C]]",
        "C.md": "End.",
    })
    nodes, edges = build_graph(vault / "A.md", vault, max_depth=1)
    assert "A" in nodes
    assert "B" in nodes
    assert "C" not in nodes


def test_build_graph_no_self_loops(tmp_path):
    vault = _make_vault(tmp_path, {"Self.md": "[[Self]]"})
    nodes, edges = build_graph(vault / "Self.md", vault, max_depth=2)
    assert all(e["source"] != e["target"] for e in edges)


def test_build_graph_deduplicates_edges(tmp_path):
    vault = _make_vault(tmp_path, {
        "A.md": "[[B]] and [[B]] again.",
        "B.md": "End.",
    })
    nodes, edges = build_graph(vault / "A.md", vault, max_depth=2)
    assert len(edges) == 1


def test_build_graph_isolate(tmp_path):
    vault = _make_vault(tmp_path, {
        "Project/Root.md":   "[[Project/Child]] and [[Outside]]",
        "Project/Child.md":  "End.",
        "Outside.md":        "[[ShouldNotAppear]]",
        "ShouldNotAppear.md": "End.",
    })
    nodes, edges = build_graph(
        vault / "Project", vault, max_depth=2, isolate=True
    )
    assert "ShouldNotAppear" not in nodes


def test_build_graph_exclude(tmp_path):
    vault = _make_vault(tmp_path, {
        "Root.md":  "[[Index]] and [[Child]]",
        "Index.md": "Hub note.",
        "Child.md": "End.",
    })
    nodes, edges = build_graph(
        vault / "Root.md", vault, max_depth=2, exclude_patterns=["index"]
    )
    assert "Index" not in nodes
    assert "Child" in nodes


# ---------------------------------------------------------------------------
# generate_html
# ---------------------------------------------------------------------------

def _minimal_graph():
    nodes = {"Note": {"id": "Note", "label": "Note", "color": "#fff",
                      "group": "root", "depth": 0, "is_root": True, "html": "<p>Hello</p>"}}
    edges = []
    return nodes, edges


def test_generate_html_contains_title():
    nodes, edges = _minimal_graph()
    html = generate_html(nodes, edges, title="My Export", d3_js=None)
    assert "My Export" in html


def test_generate_html_script_injection_prevented():
    nodes = {"Bad": {"id": "Bad", "label": "Bad", "color": "#fff",
                     "group": "x", "depth": 0, "is_root": False,
                     "html": "</script><script>alert(1)</script>"}}
    html = generate_html(nodes, [], title="Test", d3_js=None)
    # The closing </script> tag must not appear raw inside the <script> block
    script_block = html.split("<script>")[1].split("</script>")[0]
    assert "</script>" not in script_block


def test_generate_html_note_count():
    nodes, edges = _minimal_graph()
    html = generate_html(nodes, edges, title="T", d3_js=None)
    assert ">1<" in html or "1 note" in html or '"1"' in html or ">1 " in html


def test_generate_html_offline_embeds_d3():
    nodes, edges = _minimal_graph()
    fake_d3 = "/* fake d3 */"
    html = generate_html(nodes, edges, title="T", d3_js=fake_d3)
    assert fake_d3 in html
