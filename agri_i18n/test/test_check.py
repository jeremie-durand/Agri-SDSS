"""Tests for the i18n CI gate, ``python -m agri_i18n.check``.

Each test points the gate at a throwaway tree (its own ``babel.cfg``, sources
and ``fr`` catalog), so the cfg parsing, the file walk, the real
``pybabel extract`` call and the ``.po`` reader all run as they do in CI.
"""

from __future__ import annotations

import shutil
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from agri_i18n.test.support import import_or_skip, require

check = import_or_skip("agri_i18n.check", "Babel not installed")

PO_HEADER = 'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'


class I18nTree:
    """A minimal repository root that the gate scans instead of the real one."""

    def __init__(self, root: Path) -> None:
        """Create the fr catalog folder, ``src/`` and a ``babel.cfg`` that scans it."""
        self.root = root
        self.catalog = root / "agri_i18n" / "locales" / "fr" / "LC_MESSAGES"
        self.catalog.mkdir(parents=True)
        (root / "agri_i18n" / "babel.cfg").write_text("[python: src/**.py]\n")
        (root / "src").mkdir()

    def source(self, name: str, code: str) -> None:
        """Write ``code``, dedented, to ``src/<name>``."""
        (self.root / "src" / name).write_text(textwrap.dedent(code))

    def po(self, *entries: tuple[str, str, bool]) -> None:
        """Write the fr catalog from ``(msgid, msgstr, fuzzy)`` entries."""
        blocks = [
            ("#, fuzzy\n" if fuzzy else "") + f'msgid "{msgid}"\nmsgstr "{msgstr}"\n'
            for msgid, msgstr, fuzzy in entries
        ]
        (self.catalog / "messages.po").write_text(PO_HEADER + "\n".join(blocks))


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> I18nTree:
    """Point the gate at a fresh throwaway tree."""
    require(shutil.which("pybabel") is not None, "pybabel CLI not installed")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "BABEL_CFG", tmp_path / "agri_i18n" / "babel.cfg")
    monkeypatch.setattr(check, "LOCALES", tmp_path / "agri_i18n" / "locales")
    return I18nTree(tmp_path)


# --- Rule 1: no dynamic msgids ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "call,kind",
    [
        ('_(f"Invalid geometry: {exc}")', "f-string"),
        ('_("Invalid " + reason)', "BinOp"),
        ("_(message)", "Name"),
    ],
)
def test_dynamic_msgid_is_reported_with_file_and_line(
    tree: I18nTree, call: str, kind: str
) -> None:
    """A non-literal ``_()`` argument is reported with its file, line and kind."""
    tree.source("bad.py", f"from agri_i18n import _\n\n{call}\n")

    errors = check.check_no_dynamic_msgids()

    assert len(errors) == 1
    assert errors[0].startswith("src/bad.py:3: _() argument 1")
    assert kind in errors[0]


@pytest.mark.unit
def test_non_literal_plural_msgid_is_reported(tree: I18nTree) -> None:
    """A non-literal plural msgid is reported as argument 2."""
    tree.source("bad.py", 'ngettext("one field", plural, n)\n')

    errors = check.check_no_dynamic_msgids()

    assert len(errors) == 1
    assert errors[0].startswith("src/bad.py:1: ngettext() argument 2")


@pytest.mark.unit
def test_literal_msgids_are_not_reported(tree: I18nTree) -> None:
    """Literal msgids, formatted after lookup or not, pass."""
    tree.source(
        "good.py",
        """\
        from agri_i18n import _

        _("Invalid geometry")
        _("Invalid geometry: {error}").format(error=exc)
        ngettext("{n} field", "{n} fields", n)
        """,
    )

    assert check.check_no_dynamic_msgids() == []


@pytest.mark.unit
def test_every_file_under_the_cfg_roots_is_walked(tree: I18nTree) -> None:
    """Nested files under a cfg root are scanned; files outside are not."""
    (tree.root / "src" / "nested").mkdir()
    (tree.root / "src" / "nested" / "deep.py").write_text("_(name)\n")
    (tree.root / "elsewhere.py").write_text("_(name)\n")

    errors = check.check_no_dynamic_msgids()

    assert [error.split(":")[0] for error in errors] == ["src/nested/deep.py"]


# --- Rule 2: catalogs cover the source ---


@pytest.mark.unit
def test_source_msgid_missing_from_catalog_is_reported(tree: I18nTree) -> None:
    """A source msgid the catalog lacks is reported; a known one is not."""
    tree.source("api.py", '_("Known message")\n_("New message")\n')
    tree.po(("Known message", "Message connu", False))

    errors = check.check_catalogs_cover_source()

    assert any("missing msgid from source: 'New message'" in error for error in errors)
    assert not any("Known message" in error for error in errors)


@pytest.mark.unit
def test_stale_catalog_msgid_is_reported(tree: I18nTree) -> None:
    """A catalog msgid no source uses is reported as stale."""
    tree.source("api.py", '_("Known message")\n')
    tree.po(("Known message", "Message connu", False), ("Gone", "Parti", False))

    errors = check.check_catalogs_cover_source()

    assert any("stale msgid no longer in source: 'Gone'" in error for error in errors)


@pytest.mark.unit
def test_catalog_in_sync_with_source_reports_nothing(tree: I18nTree) -> None:
    """Matching source and catalog msgids pass."""
    tree.source("api.py", '_("Known message")\n')
    tree.po(("Known message", "Message connu", False))

    assert check.check_catalogs_cover_source() == []


@pytest.mark.unit
def test_missing_catalogs_are_reported(tree: I18nTree) -> None:
    """A tree with no catalog under ``locales`` gives a single error."""
    tree.source("api.py", '_("Known message")\n')

    errors = check.check_catalogs_cover_source()

    assert len(errors) == 1
    assert "no catalogs found under agri_i18n/locales" in errors[0]


# --- Rule 3: catalogs fully translated ---


@pytest.mark.unit
def test_empty_msgstr_is_reported(tree: I18nTree) -> None:
    """An empty ``msgstr`` is reported as untranslated."""
    tree.po(("Known message", "Message connu", False), ("New message", "", False))

    errors = check.check_catalogs_complete()

    assert len(errors) == 1
    assert "untranslated msgid 'New message'" in errors[0]


@pytest.mark.unit
def test_fuzzy_entry_is_reported(tree: I18nTree) -> None:
    """A ``#, fuzzy`` entry is reported for review."""
    tree.po(("Known message", "Message connu", False), ("Guess", "Devine", True))

    errors = check.check_catalogs_complete()

    assert len(errors) == 1
    assert "fuzzy msgid 'Guess'" in errors[0]


@pytest.mark.unit
def test_translated_catalog_reports_nothing(tree: I18nTree) -> None:
    """A fully translated catalog passes."""
    tree.po(("Known message", "Message connu", False))

    assert check.check_catalogs_complete() == []


# --- main(): the exit code CI relies on ---


def _break_dynamic_msgid(tree: I18nTree) -> None:
    """Break only the no-dynamic-msgids rule."""
    tree.source("api.py", '_("Known message")\n_(f"Hi {name}")\n')
    tree.po(("Known message", "Message connu", False))


def _break_catalog_coverage(tree: I18nTree) -> None:
    """Break only the catalogs-cover-the-source rule."""
    tree.source("api.py", '_("Known message")\n_("New message")\n')
    tree.po(("Known message", "Message connu", False))


def _break_translation(tree: I18nTree) -> None:
    """Break only the catalogs-fully-translated rule."""
    tree.source("api.py", '_("Known message")\n')
    tree.po(("Known message", "", False))


@pytest.mark.unit
@pytest.mark.parametrize(
    "break_rule,label",
    [
        (_break_dynamic_msgid, "no dynamic msgids"),
        (_break_catalog_coverage, "catalogs cover the source"),
        (_break_translation, "catalogs fully translated"),
    ],
)
def test_main_fails_when_one_rule_fails(
    tree: I18nTree,
    capsys: pytest.CaptureFixture[str],
    break_rule: Callable[[I18nTree], None],
    label: str,
) -> None:
    """One broken rule exits 1 and prints exactly one ``FAIL`` line."""
    break_rule(tree)

    assert check.main() == 1
    err = capsys.readouterr().err
    assert f"FAIL  {label}" in err
    assert err.count("FAIL  ") == 1


@pytest.mark.unit
def test_main_passes_when_every_rule_passes(
    tree: I18nTree, capsys: pytest.CaptureFixture[str]
) -> None:
    """A clean tree exits 0 and prints three ``ok`` lines."""
    tree.source("api.py", '_("Known message")\n')
    tree.po(("Known message", "Message connu", False))

    assert check.main() == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert out.out.count("ok    ") == 3
