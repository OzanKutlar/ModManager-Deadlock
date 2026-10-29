"""Table rows, colours and summary lines for mod screens (shared by the pickers and `list`)."""

import zlib
from dataclasses import replace

from rich import box
from rich.table import Table

from . import heroes, units
from .fsutil import format_age, format_size
from .manifest import InstalledMod
from .picker import Cell, Column, PickItem, to_rich

PALETTE = (
    'ansicyan', 'ansimagenta', 'ansiyellow', 'ansiblue', 'ansigreen', 'ansired',
    'ansibrightcyan', 'ansibrightmagenta', 'ansibrightyellow', 'ansibrightblue',
)
DIM = 'ansibrightblack'
TYPE_STYLE = 'italic ansibrightblack'
ON = ('● ON', 'bold ansigreen')
OFF = ('○ off', 'ansibrightblack')
NOTE_STYLES = {'violet-fixed': 'ansimagenta', 'packed': 'ansiblue', 'shared': 'ansiyellow'}
SIMILAR_NOTE = (('similar', 'ansicyan'),)
STATUS_STYLES = {
    'current': 'ansigreen', 'stale': 'bold ansiyellow', 'split': DIM, 'changed': 'ansired', 'error': 'ansired',
}
NO_VALUE = '—'
DIR_SUFFIX = '_dir.vpk'

MOD_COLUMNS = (
    Column('State', min_width=6, max_width=6),
    Column('Character', min_width=8, max_width=16),
    Column('Mod', min_width=12, max_width=60, flex=True),
    Column('Slot', min_width=5, max_width=12, drop_order=2),
    Column('Notes', min_width=5, max_width=24, drop_order=1),
    Column('Downloaded', min_width=8, max_width=12, drop_order=3),
)
MERGE_COLUMNS = (Column('Merge', min_width=6, max_width=6), *MOD_COLUMNS)
MERGE_KEEP = ('★ keep', 'bold ansicyan')
MERGE_ADD = ('☑ add', 'bold ansigreen')
MERGE_SKIP = ('☐', DIM)
ARCHIVE_COLUMNS = (
    Column('Archive', min_width=12, max_width=70, flex=True),
    Column('Size', min_width=7, max_width=9, drop_order=1),
    Column('Downloaded', min_width=8, max_width=12, drop_order=2),
    Column('Installed', min_width=9, max_width=9),
)


def hero_style(name) -> str:
    """A fixed colour per character (stable across runs); grey italic for non-characters."""
    if not heroes.is_hero(name):
        return TYPE_STYLE
    index = zlib.crc32(name.casefold().encode('utf-8')) % len(PALETTE)
    return f'bold {PALETTE[index]}'


def rich_style(name) -> str:
    return to_rich(hero_style(name))


def character_text(mod: InstalledMod) -> str:
    if heroes.is_hero(mod.hero):
        return mod.hero
    return mod.hero.strip('()') if mod.hero else NO_VALUE


def _short_slot(slot: str) -> str:
    return slot[:-len(DIR_SUFFIX)] if slot.lower().endswith(DIR_SUFFIX) else slot


def slot_text(mod: InstalledMod) -> str:
    if not mod.enabled:
        return NO_VALUE
    mains = units.mains(mod.files)
    if not mains:
        return NO_VALUE
    extra = f' +{len(mains) - 1}' if len(mains) > 1 else ''
    return _short_slot(mains[0].slot) + extra


def notes_of(mod: InstalledMod) -> list[tuple[str, str]]:
    notes = []
    if any(f.healed_from for f in mod.files):
        notes.append('violet-fixed')
    if mod.packed_from:
        notes.append('packed')
    if heroes.is_hero(mod.hero) and not mod.exclusive:
        notes.append('shared')
    return [(note, NOTE_STYLES[note]) for note in notes]


def _joined(notes) -> tuple:
    parts = []
    for index, (text, style) in enumerate(notes):
        if index:
            parts.append((', ', DIM))
        parts.append((text, style))
    return tuple(parts)


def mod_row(mod: InstalledMod, extra_notes=()) -> PickItem:
    """A table row for one mod; `extra_notes` are (text, style) pairs shown first in Notes."""
    notes = _joined([*extra_notes, *notes_of(mod)])
    cells = (
        Cell(*(ON if mod.enabled else OFF)),
        Cell(character_text(mod), hero_style(mod.hero)),
        Cell(mod.name, '' if mod.enabled else DIM),
        Cell(slot_text(mod), DIM),
        Cell(parts=notes) if notes else Cell(),
        Cell(format_age(mod.installed), DIM),
    )
    return PickItem(f'{mod.mark} {mod.name}', mod.hint, mod, cells=cells, key=mod.mod_id)


def mod_rows(mods: list[InstalledMod]) -> list[PickItem]:
    return [mod_row(mod) for mod in mods]


def merge_row(mod: InstalledMod, role: str = '', similar: bool = False) -> PickItem:
    """A combine-screen row; role is 'keep' (pinned target), 'add' (marked) or '' (not marked)."""
    base = mod_row(mod, SIMILAR_NOTE if similar else ())
    mark = {'keep': MERGE_KEEP, 'add': MERGE_ADD}.get(role, MERGE_SKIP)
    return replace(base, cells=(Cell(*mark), *base.cells), pinned=role == 'keep')


def merge_summary(target: InstalledMod, sources: list[InstalledMod]) -> tuple:
    """(text, style) parts: what is kept and what is added."""
    parts = [('Keep ', DIM), (target.name, 'bold ansicyan')]
    if not sources:
        parts.append(('  ←  nothing marked yet (Space marks a mod)', DIM))
        return tuple(parts)
    names = ', '.join(s.name for s in sources)
    files = len(target.files) + sum(len(s.files) for s in sources)
    parts.extend([('  ←  add ', DIM), (names, 'bold ansigreen'), (f'  ({files} files in total)', DIM)])
    return tuple(parts)


def merge_preview_table(target: InstalledMod, sources: list[InstalledMod]) -> Table:
    table = Table(box=box.SIMPLE_HEAD, header_style='bold', pad_edge=False,
                  title='Combine into one mod', title_justify='left')
    for column in MERGE_COLUMNS:
        table.add_column(column.title, no_wrap=True, overflow='ellipsis', max_width=column.max_width)
    for row in (merge_row(target, 'keep'), *(merge_row(s, 'add') for s in sources)):
        table.add_row(*(cell.rich_text() for cell in row.cells))
    return table


def archive_row(info, installed: bool) -> PickItem:
    """A table row for a Downloads archive (archives.ArchiveInfo)."""
    cells = (
        Cell(info.name),
        Cell(format_size(info.size), DIM),
        Cell(format_age(info.downloaded), DIM),
        Cell('✔', 'bold ansigreen') if installed else Cell(),
    )
    return PickItem(info.name, info.hint, info, cells=cells, key=str(info.path))


def _count(number: int, word: str) -> str:
    return f'{number} {word}' + ('' if number == 1 else 's')


def summary(mods: list[InstalledMod]) -> str:
    """e.g. '12 mods · 9 on · 3 off · 7 characters'"""
    enabled = sum(1 for m in mods if m.enabled)
    characters = len({m.hero.casefold() for m in mods if heroes.is_hero(m.hero)})
    total = _count(len(mods), 'mod')
    chars = _count(characters, 'character')
    return f'{total} · {enabled} on · {len(mods) - enabled} off · {chars}'


def rich_table(mods: list[InstalledMod]) -> Table:
    """The same columns and colours as the pickers, for printing (`list`)."""
    table = Table(box=box.SIMPLE_HEAD, header_style='bold', pad_edge=False)
    for column in MOD_COLUMNS:
        table.add_column(column.title, no_wrap=True, overflow='ellipsis', max_width=column.max_width)
    for mod in mods:
        table.add_row(*(cell.rich_text() for cell in mod_row(mod).cells))
    return table
