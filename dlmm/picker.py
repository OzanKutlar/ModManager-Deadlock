"""Interactive pickers: a prompt_toolkit pointer menu with a numbered Rich fallback.

Generalised from book_picker.py so one UI serves archives, mods, backups and menus.
Lists can offer sort orders (s cycles, r reverses) and pinned items never move. Table lists
(columns=...) add aligned coloured cells, a / filter and an optional Space action.
"""

import shutil
import sys
from dataclasses import dataclass
from typing import Any, Callable

from rich import box
from rich.cells import cell_len
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from .ui import console, rule, warn

try:
    from prompt_toolkit.application import Application
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.patch_stdout import patch_stdout
    from prompt_toolkit.styles import Style
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

MAX_NUMBERED_ATTEMPTS = 5
MAX_SORT_PRESSES = 50
MAX_FILTER_LEN = 60
VISIBLE_ROWS = 15
PAGE_JUMP = 10
COLUMN_GAP = 2
POINTER_WIDTH = 3
HEADER_ARROW_WIDTH = 2
DEFAULT_WIDTH = 100
ELLIPSIS = '…'
FOOTER = '↑/↓ move · PgUp/PgDn jump · Enter select · Esc cancel'
SORT_KEYS_HINT = 's sort · r reverse'
MENU_STYLE = {
    'title': 'bold ansicyan',
    'summary': 'ansibrightblack',
    'header': 'bold underline',
    'pointer': 'bold ansicyan',
    'selected': 'reverse bold',
    'selected-row': 'bg:#2b3240 bold',
    'item': '',
    'hint': 'ansibrightblack',
    'dim': 'ansibrightblack',
    'filter': 'bold ansiyellow',
    'status': 'ansicyan',
}


def to_rich(style: str) -> str:
    """Convert a prompt_toolkit style ('bold ansibrightblack') to a Rich one ('bold bright_black')."""
    words = []
    for token in (style or '').split():
        token = token.removeprefix('fg:')
        if token.startswith(('class:', 'bg:')):
            continue
        if token.startswith('ansibright'):
            words.append('bright_' + token[len('ansibright'):])
        elif token.startswith('ansi'):
            words.append(token[len('ansi'):])
        else:
            words.append(token)
    return ' '.join(words)


@dataclass(frozen=True)
class Cell:
    """One table cell; `parts` holds several differently styled (text, style) pieces."""
    text: str = ''
    style: str = ''
    parts: tuple = ()

    @property
    def segments(self) -> tuple:
        return self.parts or ((self.text, self.style),)

    @property
    def plain(self) -> str:
        return ''.join(text for text, _style in self.segments)

    def rich_text(self) -> Text:
        return Text.assemble(*((text, to_rich(style)) for text, style in self.segments))


@dataclass(frozen=True)
class Column:
    title: str
    min_width: int = 4
    max_width: int = 40
    flex: bool = False
    drop_order: int = 0  # 0 = always shown; higher numbers are hidden first when space runs out


@dataclass(frozen=True)
class PickItem:
    label: str
    hint: str = ''
    value: Any = None
    pinned: bool = False
    cells: tuple = ()
    key: str = ''

    @property
    def search_text(self) -> str:
        return ' '.join([self.label, *(cell.plain for cell in self.cells)]).casefold()


@dataclass(frozen=True)
class SortOption:
    """A named order; key=None keeps the given order. `column` gets the header arrow."""
    label: str
    key: Callable[[PickItem], Any] | None = None
    column: str = ''


@dataclass(frozen=True)
class SortChoice:
    label: str
    reverse: bool = False


@dataclass(frozen=True)
class SpaceResult:
    """Returned by a Space action: refreshed items, a status line and optionally a new summary."""
    items: list
    status: str = ''
    summary: Any = None


class MenuUnavailable(RuntimeError):
    pass


def apply_sort(items: list[PickItem], option: SortOption, reverse: bool = False) -> list[PickItem]:
    """Reorder the unpinned items; pinned items keep their positions."""
    movable = [item for item in items if not item.pinned]
    if option.key is not None:
        movable = sorted(movable, key=option.key)
    if reverse:
        movable.reverse()
    ordered = iter(movable)
    return [item if item.pinned else next(ordered) for item in items]


# ----------------------------------------------------------------------
# Table layout
# ----------------------------------------------------------------------

def _natural_width(column: Column, index: int, items: list[PickItem]) -> int:
    widest = cell_len(column.title) + HEADER_ARROW_WIDTH
    for item in items:
        if index < len(item.cells):
            widest = max(widest, cell_len(item.cells[index].plain))
    return max(column.min_width, min(column.max_width, widest))


def layout_columns(columns, items: list[PickItem], width: int) -> list[tuple[int, int]]:
    """(column index, width) pairs fitting `width`: hide columns by drop_order, then shrink the flex one."""
    natural = [_natural_width(c, i, items) for i, c in enumerate(columns)]
    shown = list(range(len(columns)))
    droppable = sorted((i for i, c in enumerate(columns) if c.drop_order), key=lambda i: -columns[i].drop_order)

    def needed(indices: list[int]) -> int:
        fixed = sum(columns[i].min_width if columns[i].flex else natural[i] for i in indices)
        return POINTER_WIDTH + fixed + COLUMN_GAP * max(0, len(indices) - 1)

    for index in droppable:
        if needed(shown) <= width:
            break
        shown.remove(index)
    room = max(0, width - needed(shown))
    result = []
    for i in shown:
        size = natural[i]
        if columns[i].flex:
            size = max(columns[i].min_width, min(natural[i], columns[i].min_width + room))
        result.append((i, size))
    return result


def _cut(text: str, width: int) -> str:
    out, used = [], 0
    for char in text:
        size = cell_len(char)
        if used + size > width:
            break
        out.append(char)
        used += size
    return ''.join(out)


def fit_segments(segments, width: int) -> list[tuple[str, str]]:
    """(style, text) fragments cut to `width` cells (with … when cut) and padded with spaces."""
    total = sum(cell_len(text) for text, _style in segments)
    cut = total > width
    budget = max(0, width - 1) if cut else width
    out, used = [], 0
    for text, style in segments:
        if used >= budget:
            break
        piece = _cut(text, budget - used)
        if piece:
            out.append((style, piece))
            used += cell_len(piece)
    if cut and width > 0:
        out.append(('', ELLIPSIS))
        used += 1
    out.append(('', ' ' * max(0, width - used)))
    return out


# ----------------------------------------------------------------------
# List state: sort, filter, table settings
# ----------------------------------------------------------------------

class _Sorter:
    """The list as shown (sorted, then filtered) plus its table settings and Space action."""

    def __init__(self, items: list[PickItem], sorts=None, choice: SortChoice | None = None,
                 columns=None, summary: Any = '', on_space=None):
        self.base = list(items)
        self.sorts = tuple(sorts or ())
        labels = [s.label for s in self.sorts]
        known = isinstance(choice, SortChoice) and choice.label in labels
        self.index = labels.index(choice.label) if known else 0
        self.reverse = bool(choice.reverse) if known else False
        self.columns = tuple(columns or ())
        self.summary = summary
        self.on_space = on_space
        self.status = ''
        self.filter_text = ''
        self.typing = False
        self.items = self._ordered()

    @property
    def enabled(self) -> bool:
        return bool(self.sorts)

    @property
    def current_option(self) -> SortOption | None:
        return self.sorts[self.index] if self.sorts else None

    @property
    def choice(self) -> SortChoice | None:
        if not self.sorts:
            return None
        return SortChoice(self.sorts[self.index].label, self.reverse)

    @property
    def sort_label(self) -> str:
        if not self.sorts:
            return ''
        suffix = ' (reversed)' if self.reverse else ''
        return f'sort: {self.sorts[self.index].label}{suffix}'

    @property
    def footer(self) -> str:
        parts = []
        if self.sorts:
            parts.extend([self.sort_label, SORT_KEYS_HINT])
        if self.columns:
            parts.append('/ filter')
        if self.on_space is not None:
            parts.append('Space toggle')
        parts.append(FOOTER)
        return ' · '.join(parts)

    def _ordered(self) -> list[PickItem]:
        ordered = apply_sort(self.base, self.sorts[self.index], self.reverse) if self.sorts else list(self.base)
        if not self.filter_text:
            return ordered
        needle = self.filter_text.casefold()
        return [item for item in ordered if item.pinned or needle in item.search_text]

    def cycle(self) -> None:
        if not self.sorts:
            return
        self.index = (self.index + 1) % len(self.sorts)
        self.reverse = False
        self.items = self._ordered()

    def flip(self) -> None:
        if not self.sorts:
            return
        self.reverse = not self.reverse
        self.items = self._ordered()

    def start_filter(self) -> None:
        if self.columns:
            self.typing = True

    def type_text(self, text) -> None:
        if not isinstance(text, str) or not text or not text.isprintable():
            return
        self.filter_text = (self.filter_text + text)[:MAX_FILTER_LEN]
        self.items = self._ordered()

    def set_filter(self, text: str) -> None:
        self.filter_text = text.strip()[:MAX_FILTER_LEN] if isinstance(text, str) else ''
        self.items = self._ordered()

    def backspace(self) -> None:
        if not self.filter_text:
            self.typing = False
            return
        self.filter_text = self.filter_text[:-1]
        self.items = self._ordered()

    def clear_filter(self) -> None:
        self.typing = False
        self.filter_text = ''
        self.items = self._ordered()

    def replace(self, result: SpaceResult) -> None:
        self.base = list(result.items)
        self.status = result.status or ''
        if result.summary is not None:
            self.summary = result.summary
        self.items = self._ordered()


class _MenuState:
    def __init__(self, count: int, default_index: int = 0):
        self.count = count
        self.index = default_index if 0 <= default_index < count else 0
        self.top = 0
        self._scroll()

    def move(self, delta: int, wrap: bool = True) -> None:
        if self.count <= 0:
            return
        if wrap:
            self.index = (self.index + delta) % self.count
        else:
            self.index = max(0, min(self.count - 1, self.index + delta))
        self._scroll()

    def jump(self, index: int) -> None:
        if self.count <= 0:
            self.index = self.top = 0
            return
        self.index = max(0, min(self.count - 1, index))
        self._scroll()

    def resize(self, count: int, index: int) -> None:
        self.count = max(0, count)
        self.top = min(self.top, max(0, self.count - 1))
        self.jump(index)

    def _scroll(self) -> None:
        if self.index < self.top:
            self.top = self.index
        elif self.index >= self.top + VISIBLE_ROWS:
            self.top = self.index - VISIBLE_ROWS + 1


def _position(items: list[PickItem], target: PickItem | None) -> int:
    """Index of the same item (by identity, then by key), else 0."""
    if target is None:
        return 0
    for index, item in enumerate(items):
        if item is target:
            return index
    if target.key:
        for index, item in enumerate(items):
            if item.key == target.key:
                return index
    return 0


def _current(state: _MenuState, sorter: _Sorter) -> PickItem | None:
    return sorter.items[state.index] if 0 <= state.index < len(sorter.items) else None


def _resort(state: _MenuState, sorter: _Sorter, action) -> None:
    """Apply a change to the list and keep the pointer on the same item."""
    current = _current(state, sorter)
    action()
    state.resize(len(sorter.items), _position(sorter.items, current))


# ----------------------------------------------------------------------
# Rendering (prompt_toolkit)
# ----------------------------------------------------------------------

def _terminal_width() -> int:
    return max(20, shutil.get_terminal_size((DEFAULT_WIDTH, 24)).columns - 1)


def _summary_fragments(summary) -> list:
    if not summary:
        return []
    if isinstance(summary, str):
        return [('class:summary', f' {summary}\n')]
    return [('', ' '), *((style or 'class:summary', text) for text, style in summary), ('', '\n')]


def _header_title(sorter: _Sorter, column: Column) -> str:
    option = sorter.current_option
    if option is not None and option.column == column.title:
        return column.title + (' ▼' if sorter.reverse else ' ▲')
    return column.title


def _header_fragments(sorter: _Sorter, layout) -> list:
    fragments = [('', ' ' * POINTER_WIDTH)]
    for position, (index, width) in enumerate(layout):
        if position:
            fragments.append(('', ' ' * COLUMN_GAP))
        fragments.extend(fit_segments(((_header_title(sorter, sorter.columns[index]), 'class:header'),), width))
    fragments.append(('', '\n'))
    return fragments


def _plain_segments(item: PickItem) -> tuple:
    if item.hint:
        return ((item.label, 'bold'), (f'  {item.hint}', 'class:hint'))
    return ((item.label, 'bold'),)


def _table_row(item: PickItem, selected: bool, layout, width: int) -> list:
    row_style = 'class:selected-row ' if selected else ''
    pointer = [('class:pointer ' + row_style, ' ❯ ')] if selected else [('', ' ' * POINTER_WIDTH)]
    table_width = sum(size for _i, size in layout) + COLUMN_GAP * max(0, len(layout) - 1)
    if not item.cells:
        segments = _plain_segments(item)
        natural = sum(cell_len(text) for text, _style in segments)
        body = fit_segments(segments, max(table_width, min(natural, width - POINTER_WIDTH)))
    else:
        body = []
        for position, (index, size) in enumerate(layout):
            if position:
                body.append(('', ' ' * COLUMN_GAP))
            cell = item.cells[index] if index < len(item.cells) else Cell()
            body.extend(fit_segments(cell.segments, size))
    if selected:
        body = [(row_style + style, text) for style, text in body]
    return [*pointer, *body, ('', '\n')]


def _render_row(item: PickItem, selected: bool) -> list:
    if selected:
        row = [('class:pointer', ' ❯ '), ('class:selected', item.label)]
    else:
        row = [('', '   '), ('class:item', item.label)]
    if item.hint:
        row.append(('class:hint', f'  {item.hint}'))
    row.append(('', '\n'))
    return row


def _render(title: str, sorter: _Sorter, state: _MenuState) -> list:
    items = sorter.items
    width = _terminal_width()
    layout = layout_columns(sorter.columns, sorter.base, width) if sorter.columns else None
    fragments = [('class:title', f' {title}\n'), *_summary_fragments(sorter.summary)]
    if layout is not None:
        fragments.extend(_header_fragments(sorter, layout))
    scrolling = state.count > VISIBLE_ROWS
    end = min(state.count, state.top + VISIBLE_ROWS)
    if scrolling:
        fragments.append(('class:dim', '   ↑ more\n' if state.top > 0 else '\n'))
    if not items:
        fragments.append(('class:dim', '   (nothing matches the filter)\n'))
    for idx in range(state.top, end):
        selected = idx == state.index
        if layout is None:
            fragments.extend(_render_row(items[idx], selected))
        else:
            fragments.extend(_table_row(items[idx], selected, layout, width))
    if scrolling:
        fragments.append(('class:dim', '   ↓ more\n' if end < state.count else '\n'))
    if sorter.typing or sorter.filter_text:
        cursor = '▏' if sorter.typing else ''
        fragments.append(('class:filter', f' / {sorter.filter_text}{cursor}\n'))
    if sorter.status:
        fragments.append(('class:status', f' {sorter.status}\n'))
    position = f'{state.index + 1}/{state.count}' if state.count else '0/0'
    fragments.append(('class:dim', f' {position} · {sorter.footer}'))
    return fragments


# ----------------------------------------------------------------------
# Key bindings
# ----------------------------------------------------------------------

def _bind_navigation(kb, state: _MenuState, idle) -> None:
    @kb.add('up')
    def _up(_event):
        state.move(-1)

    @kb.add('k', filter=idle)
    def _up_k(_event):
        state.move(-1)

    @kb.add('down')
    def _down(_event):
        state.move(1)

    @kb.add('j', filter=idle)
    def _down_j(_event):
        state.move(1)

    @kb.add('pageup')
    def _page_up(_event):
        state.move(-PAGE_JUMP, wrap=False)

    @kb.add('pagedown')
    def _page_down(_event):
        state.move(PAGE_JUMP, wrap=False)

    @kb.add('home')
    def _home(_event):
        state.jump(0)

    @kb.add('end')
    def _end(_event):
        state.jump(state.count - 1)


def _bind_actions(kb, state: _MenuState, sorter: _Sorter, idle) -> None:
    @kb.add('enter')
    def _select(event):
        if state.count:
            event.app.exit(result=state.index)

    @kb.add('escape', eager=True)
    def _escape(event):
        if sorter.typing or sorter.filter_text:
            _resort(state, sorter, sorter.clear_filter)
        else:
            event.app.exit(result=None)

    @kb.add('q', filter=idle)
    @kb.add('c-c')
    def _cancel(event):
        event.app.exit(result=None)


def _bind_sorting(kb, state: _MenuState, sorter: _Sorter, idle) -> None:
    if not sorter.sorts:
        return

    @kb.add('s', filter=idle)
    def _sort(_event):
        _resort(state, sorter, sorter.cycle)

    @kb.add('r', filter=idle)
    def _reverse(_event):
        _resort(state, sorter, sorter.flip)


def _bind_filter(kb, state: _MenuState, sorter: _Sorter, idle, typing) -> None:
    if not sorter.columns:
        return

    @kb.add('/', filter=idle)
    def _start(_event):
        sorter.start_filter()

    @kb.add(Keys.Any, filter=typing)
    def _type(event):
        _resort(state, sorter, lambda: sorter.type_text(event.data))

    @kb.add('backspace', filter=typing)
    def _backspace(_event):
        _resort(state, sorter, sorter.backspace)


def _run_space(state: _MenuState, sorter: _Sorter) -> None:
    current = _current(state, sorter)
    if current is None or current.pinned:
        return
    try:
        result = sorter.on_space(current)
    except Exception as e:  # keep the table open whatever the action raised; the error is shown
        sorter.status = f'✘ {e}'
        return
    if isinstance(result, SpaceResult):
        _resort(state, sorter, lambda: sorter.replace(result))


def _bind_space(kb, state: _MenuState, sorter: _Sorter, idle) -> None:
    if sorter.on_space is None:
        return

    @kb.add(' ', filter=idle)
    def _space(_event):
        _run_space(state, sorter)


def _select_with_prompt_toolkit(title: str, sorter: _Sorter, default_index: int) -> int | None:
    if not HAS_PROMPT_TOOLKIT or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise MenuUnavailable('interactive terminal unavailable')
    state = _MenuState(len(sorter.items), default_index)
    typing = Condition(lambda: sorter.typing)
    idle = ~typing
    kb = KeyBindings()
    _bind_navigation(kb, state, idle)
    _bind_actions(kb, state, sorter, idle)
    _bind_sorting(kb, state, sorter, idle)
    _bind_filter(kb, state, sorter, idle, typing)
    _bind_space(kb, state, sorter, idle)
    control = FormattedTextControl(lambda: _render(title, sorter, state), focusable=True, show_cursor=False)
    app = Application(
        layout=Layout(HSplit([Window(content=control, dont_extend_height=True, always_hide_cursor=True)])),
        key_bindings=kb,
        style=Style.from_dict(MENU_STYLE),
        full_screen=False,
        mouse_support=False,
        erase_when_done=True,
    )
    try:
        with patch_stdout(raw=True):
            result = app.run()
    except Exception as e:  # prompt_toolkit raises varied errors on unusual terminals
        raise MenuUnavailable(str(e)) from e
    return result if isinstance(result, int) else None


# ----------------------------------------------------------------------
# Numbered fallback (Rich)
# ----------------------------------------------------------------------

def _rich_summary(summary) -> list:
    if isinstance(summary, str):
        return [(summary, 'bright_black')]
    return [(text, to_rich(style) or 'bright_black') for text, style in summary]


def _numbered_table(sorter: _Sorter) -> Table:
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False, header_style='bold')
    table.add_column('#', style='cyan', justify='right', no_wrap=True)
    for column in sorter.columns:
        table.add_column(_header_title(sorter, column), no_wrap=True, overflow='ellipsis', max_width=column.max_width)
    count = len(sorter.columns)
    flex_index = next((i for i, c in enumerate(sorter.columns) if c.flex), 0)
    for number, item in enumerate(sorter.items, start=1):
        if item.cells:
            cells = [cell.rich_text() for cell in item.cells][:count]
            cells += [Text('')] * (count - len(cells))
        else:
            cells = [Text('')] * count
            cells[flex_index] = Text(item.label, style='bold')
        table.add_row(str(number), *cells)
    return table


def _print_numbered(title: str, sorter: _Sorter) -> None:
    rule(escape(title))
    if sorter.summary:
        console.print(Text.assemble(' ', *_rich_summary(sorter.summary)))
    if sorter.columns:
        console.print(_numbered_table(sorter))
    else:
        for idx, item in enumerate(sorter.items, start=1):
            hint = f'  [dim]{escape(item.hint)}[/dim]' if item.hint else ''
            console.print(f'  [cyan]{idx:2d}.[/cyan] {escape(item.label)}{hint}')
    extras = [text for text in (sorter.sort_label, sorter.filter_text and f'filter: {sorter.filter_text}') if text]
    if extras:
        joined = ' · '.join(extras)
        console.print(f'  [dim]{escape(joined)}[/dim]')


def _numbered_prompt(sorter: _Sorter) -> str:
    keys = []
    if sorter.sorts:
        keys.append('s sort, r reverse')
    if sorter.columns:
        keys.append('/text filter')
    joined = ', '.join(keys)
    suffix = f', {joined}' if keys else ''
    return f'\n[bold]Select # (q to quit{suffix}): [/bold]'


def _select_numbered(title: str, sorter: _Sorter) -> int | None:
    _print_numbered(title, sorter)
    prompt = _numbered_prompt(sorter)
    for _ in range(MAX_NUMBERED_ATTEMPTS + MAX_SORT_PRESSES):
        try:
            raw = console.input(prompt).strip()
        except (KeyboardInterrupt, EOFError):
            return None
        answer = raw.lower()
        if answer in ('q', 'quit', ''):
            return None
        if sorter.sorts and answer in ('s', 'r'):
            (sorter.cycle if answer == 's' else sorter.flip)()
            _print_numbered(title, sorter)
            continue
        if sorter.columns and raw.startswith('/'):
            sorter.set_filter(raw[1:])
            _print_numbered(title, sorter)
            continue
        count = len(sorter.items)
        if answer.isdigit() and 1 <= int(answer) <= count:
            return int(answer) - 1
        warn(f'Enter a number between 1 and {count}, or q to quit.')
    return None


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------

def pick(title: str, items: list[PickItem], default_index: int = 0, sorts=None,
         sort_choice: SortChoice | None = None,
         on_sort: Callable[[SortChoice], None] | None = None,
         columns=None, summary: Any = '',
         on_space: Callable[[PickItem], SpaceResult | None] | None = None) -> PickItem | None:
    """Returns the chosen item, or None when cancelled or there is nothing to pick.

    sorts: s/r change the order (on_sort gets the new choice). columns: draw a table with a
    / filter. summary: a line (or (text, style) parts) above the list. on_space: Space action.
    """
    if not items:
        return None
    sorter = _Sorter(items, sorts, sort_choice, columns, summary, on_space)
    start = items[default_index] if 0 <= default_index < len(items) else items[0]
    initial = sorter.choice
    try:
        index = _select_with_prompt_toolkit(title, sorter, _position(sorter.items, start))
    except MenuUnavailable:
        index = _select_numbered(title, sorter)
    if on_sort is not None and sorter.choice != initial:
        on_sort(sorter.choice)
    if index is None or not 0 <= index < len(sorter.items):
        return None
    return sorter.items[index]


def confirm(question: str, default: bool = False) -> bool:
    suffix = escape('[Y/n]' if default else '[y/N]')
    for _ in range(MAX_NUMBERED_ATTEMPTS):
        try:
            answer = console.input(f'[bold]{escape(question)}[/bold] {suffix} ').strip().lower()
        except (KeyboardInterrupt, EOFError):
            return False
        if not answer:
            return default
        if answer in ('y', 'yes'):
            return True
        if answer in ('n', 'no'):
            return False
        warn('Please answer y or n.')
    return False


def pause(message: str = 'Press Enter to close...') -> None:
    try:
        console.input(f'[dim]{escape(message)}[/dim]')
    except (KeyboardInterrupt, EOFError):
        return
