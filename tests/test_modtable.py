from dataclasses import replace

from dlmm import modtable, picker
from dlmm.manifest import InstalledFile, InstalledMod
from dlmm.picker import Cell, Column, PickItem, SpaceResult


def _mod(name: str, hero=None, enabled: bool = True, installed: float = 1.0) -> InstalledMod:
    return InstalledMod(
        mod_id=name, name=name, source='', addons_dir='/x', installed=installed,
        files=(InstalledFile('pak03_dir.vpk', 'a.vpk', 'h', 1),), hero=hero, enabled=enabled,
    )


COLUMNS = (
    Column('State', 6, 6),
    Column('Mod', 8, 60, flex=True),
    Column('Notes', 5, 20, drop_order=1),
    Column('Age', 5, 8, drop_order=2),
)
ITEMS = [PickItem('x', cells=(
    Cell('● ON'), Cell('A very long mod name that keeps going and going'), Cell('packed'), Cell('2d ago'),
))]


def test_hero_colours_are_stable():
    assert modtable.hero_style('Paige') == modtable.hero_style('PAIGE')
    assert modtable.hero_style('Paige').startswith('bold ansi')
    assert modtable.hero_style('(sound mod)') == modtable.TYPE_STYLE
    assert modtable.hero_style(None) == modtable.TYPE_STYLE
    assert modtable.rich_style('Paige').startswith('bold ')


def test_to_rich_converts_styles():
    assert picker.to_rich('bold ansibrightblack') == 'bold bright_black'
    assert picker.to_rich('class:selected-row fg:ansigreen') == 'green'


def test_mod_row_cells():
    row = modtable.mod_row(_mod('Rabbit Paige', 'Paige'))
    assert [c.plain for c in row.cells][:4] == ['● ON', 'Paige', 'Rabbit Paige', 'pak03']
    off = modtable.mod_row(_mod('Old', '(sound mod)', enabled=False))
    assert [c.plain for c in off.cells][:4] == ['○ off', 'sound mod', 'Old', '—']


def test_notes_show_shared_and_extra():
    shared = replace(_mod('Skin', 'Paige'), exclusive=False)
    row = modtable.mod_row(shared, modtable.SIMILAR_NOTE)
    assert row.cells[4].plain == 'similar, shared'


def test_layout_fits_wide_terminal():
    layout = picker.layout_columns(COLUMNS, ITEMS, 200)
    assert [i for i, _w in layout] == [0, 1, 2, 3]


def test_layout_drops_columns_in_order():
    narrow = picker.layout_columns(COLUMNS, ITEMS, 26)
    assert [i for i, _w in narrow] == [0, 1]
    assert dict(narrow)[1] == 15
    medium = picker.layout_columns(COLUMNS, ITEMS, 30)
    assert [i for i, _w in medium] == [0, 1, 2]


def test_fit_segments_truncates_and_pads():
    cut = picker.fit_segments((('abcdefgh', 'x'),), 5)
    assert ''.join(text for _style, text in cut) == 'abcd…'
    padded = picker.fit_segments((('ab', ''),), 5)
    assert ''.join(text for _style, text in padded) == 'ab   '


def test_filter_keeps_pinned_and_selection():
    mods = [_mod('Rabbit Paige', 'Paige'), _mod('Haze Witch', 'Haze'), _mod('Paige Old', 'Paige')]
    items = [PickItem('Done', pinned=True), *modtable.mod_rows(mods)]
    sorter = picker._Sorter(items, columns=modtable.MOD_COLUMNS)
    state = picker._MenuState(len(items))
    state.jump(3)
    selected = sorter.items[3]
    sorter.start_filter()
    for char in 'PAIGE':
        picker._resort(state, sorter, lambda char=char: sorter.type_text(char))
    assert [i.label for i in sorter.items] == ['Done', '✔ Rabbit Paige', '✔ Paige Old']
    assert sorter.items[state.index] is selected
    picker._resort(state, sorter, sorter.clear_filter)
    assert len(sorter.items) == 4 and sorter.items[state.index] is selected


def test_space_result_replaces_items():
    sorter = picker._Sorter(modtable.mod_rows([_mod('A'), _mod('B')]), columns=modtable.MOD_COLUMNS)
    state = picker._MenuState(2)
    state.jump(1)
    new_rows = modtable.mod_rows([_mod('A'), _mod('B', enabled=False)])
    picker._resort(state, sorter, lambda: sorter.replace(SpaceResult(new_rows, 'Disabled B', '2 mods')))
    assert sorter.status == 'Disabled B' and sorter.summary == '2 mods'
    assert sorter.items[state.index].key == 'B'
    assert sorter.items[state.index].cells[0].plain == '○ off'


def test_summary_and_rich_table():
    mods = [_mod('A', 'Paige'), _mod('B', 'Paige', enabled=False), _mod('C', '(sound mod)')]
    assert modtable.summary(mods) == '3 mods · 2 on · 1 off · 1 character'
    assert modtable.rich_table(mods).row_count == 3
