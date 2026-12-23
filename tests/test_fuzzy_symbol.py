import textwrap

from acco.context_browser import browse_context
from acco.pack import build_context_pack, rank_files


def test_repo_scope_typo_normalization_can_surface_symbol_file(tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'views.py').write_text(textwrap.dedent('''
        def renderTemplate(template, context):
            return template.format(**context)
    '''))
    (src / 'template_notes.py').write_text(textwrap.dedent('''
        def describe_template(template):
            # template template template documentation helper
            return template
    '''))

    ranked = rank_files(
        tmp_path,
        'rendr template',
        changed_boost=False,
    )

    assert 'src/views.py' in {item.rel for item in ranked[:2]}


def test_within_file_fuzzy_fallback_prefers_typo_matched_identifier(tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'views.py').write_text(textwrap.dedent('''
        def templateReader(template):
            return template

        def renderTemplate(template, context):
            return template.format(**context)
    '''))

    pack = build_context_pack(
        tmp_path,
        'rendr template output',
        max_tokens=700,
        changed_boost=False,
    )

    assert any(
        label.startswith('src/views.py:renderTemplate@')
        for label in pack.selected_symbols
    )


def test_context_browser_reuses_real_ranker_and_reports_fuzzy_correction(tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'session.py').write_text(textwrap.dedent('''
        def refreshSession(token):
            return rotate_token(token)
    '''))

    report = browse_context(
        tmp_path,
        'refresh sesion token',
        max_files=3,
        changed_boost=False,
    )

    assert report['files'][0]['path'] == 'src/session.py'
    assert any('refreshSession@' in label for label in report['files'][0]['symbols'])
    assert report['files'][0]['fuzzy_corrections']['sesion']['term'] == 'session'
    assert 'rotate_token' in report['files'][0]['preview']


def test_swapped_letters_require_an_explicit_owner_and_a_unique_member(tmp_path):
    from acco.packing.query_analysis import _transposed_members
    from acco.repo_index import record_for_text

    source = "class Catalog:\n    def search(self, query):\n        return self.items\n"
    (tmp_path / "catalog_impl.py").write_text(source)
    (tmp_path / "other.py").write_text(source.replace("Catalog", "Other"))
    query = "how does Catalog serach for an item"
    defs = record_for_text("catalog.py", source).definitions
    assert _transposed_members(query, defs) == {("Catalog", "search")}
    assert not _transposed_members("how to serach for an item", defs)
    assert not _transposed_members("Catalog search", defs)
    ambiguous = source + "    def serach(self): pass\n"
    assert not _transposed_members(query, record_for_text("a.py", ambiguous).definitions)
    variants = source + "    def sreach(self): pass\n"
    assert not _transposed_members(query, record_for_text("a.py", variants).definitions)
    pack = build_context_pack(tmp_path, query, max_tokens=600, changed_boost=False)
    assert pack.selected_files[0] == "catalog_impl.py"
    assert any(label.startswith("catalog_impl.py:search@") for label in pack.selected_symbols)
