from dlmm import cli, modtable, sorting
from dlmm.manifest import InstalledFile, InstalledMod

SKIN = 'engineer_as_mcginnis_red_df21b'
VOICE = 'voicelines_engineer_as_mcginnis_d5e01'


def _mod(name: str, hero=None, enabled: bool = True) -> InstalledMod:
    return InstalledMod(
        mod_id=name, name=name, source='', addons_dir='/x', installed=1.0,
        files=(InstalledFile('pak01_dir.vpk', 'a.vpk', 'h', 1),), hero=hero, enabled=enabled,
    )


MODS = [_mod(SKIN, 'McGinnis'), _mod('Rabbit Paige', 'Paige'), _mod(VOICE, '(sound mod)', enabled=False)]


def test_merge_row_roles():
    keep = modtable.merge_row(MODS[0], 'keep')
    assert keep.pinned and keep.cells[0].plain == '★ keep'
    assert modtable.merge_row(MODS[1], 'add').cells[0].plain == '☑ add'
    plain = modtable.merge_row(MODS[1], '', similar=True)
    assert plain.cells[0].plain == '☐' and not plain.pinned
    assert 'similar' in plain.cells[5].plain


def test_merge_items_done_label():
    candidates = [(MODS[1], False), (MODS[2], True)]
    empty = cli._merge_items(MODS[0], candidates, [])
    assert empty[0].value is MODS[0] and empty[1].value is cli.DONE
    assert 'mark mods first' in empty[1].label
    marked = cli._merge_items(MODS[0], candidates, [VOICE])
    assert marked[1].label.startswith('✔ Combine 1 mod(s)')
    assert [r.cells[0].plain for r in marked[2:]] == ['☐', '☑ add']


def test_space_marks_and_unmarks():
    candidates = [(MODS[1], False), (MODS[2], True)]
    chosen: list[str] = []
    on_space = cli._merge_marker(MODS[0], candidates, chosen, {m.mod_id: m for m, _h in candidates})
    voice_row = modtable.merge_row(MODS[2])
    result = on_space(voice_row)
    assert chosen == [VOICE] and result.status == f'Marked {VOICE}'
    assert any(text == VOICE for text, _style in result.summary)
    on_space(voice_row)
    assert chosen == []
    assert on_space(modtable.merge_row(MODS[0], 'keep')) is None


def test_enter_marks_then_combine(monkeypatch):
    picks = iter([VOICE, 'done'])

    def fake_pick(title, items, kind='mods', default_index=0, summary='', on_space=None):
        wanted = next(picks)
        if wanted == 'done':
            return next(i for i in items if i.value is cli.DONE)
        return next(i for i in items if i.key == wanted)

    monkeypatch.setattr(sorting, 'pick_sorted', fake_pick)
    assert [m.mod_id for m in cli._pick_merge_sources(MODS, MODS[0])] == [VOICE]


def test_combine_with_nothing_marked_keeps_asking(monkeypatch):
    answers = iter(['done', None])

    def fake_pick(title, items, kind='mods', default_index=0, summary='', on_space=None):
        if next(answers) == 'done':
            return next(i for i in items if i.value is cli.DONE)
        return None

    monkeypatch.setattr(sorting, 'pick_sorted', fake_pick)
    assert cli._pick_merge_sources(MODS, MODS[0]) == []


def test_merge_warnings_and_preview():
    notes = cli._merge_warnings(MODS[0], [MODS[1], MODS[2]])
    assert any('Rabbit Paige is for Paige' in n for n in notes)
    assert any(f'{VOICE} will be enabled' in n for n in notes)
    assert modtable.merge_preview_table(MODS[0], [MODS[1], MODS[2]]).row_count == 3
