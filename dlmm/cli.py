"""Command-line entry point: argparse subcommands plus an interactive main menu."""

import argparse
import os
import sys
from pathlib import Path

from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, DownloadColumn, Progress, TimeRemainingColumn, TransferSpeedColumn

from . import (
    __version__, archives, backups, conflicts, gameinfo, heroes, installer, manifest, merger,
    modtable, packer, protocol, sorting, toggler, units, violet, vpkmerge,
)
from .archives import ExtractedVpk
from .config import get_setting, set_setting
from .errors import DlmmError
from .fsutil import format_age, format_size
from .game_paths import find_game
from .gamebanana import RemoteFile, download, fetch_remote_file, parse_mod_link
from .installer import InstallRequest
from .manifest import InstalledMod
from .picker import PickItem, SpaceResult, confirm, pause, pick
from .ui import console, dim, fail, info, ok, rule, warn

MAX_MENU_ROUNDS = 200
MAX_TEXT_ATTEMPTS = 3
PROTOCOL_PROMPT_SETTING = 'protocol_prompt_answered'
PROTOCOL_PROMPT = (
    "Do you want to let this tool take over deadlock mod manager's url? "
    'so you can download one click from sites like banana'
)
DOWNLOADS_GUID = '{374DE290-123F-4565-9164-39C4925E467B}'
SHELL_FOLDERS_KEY = r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders'
DISABLE_ALL = object()
DONE = object()
AUTO_HERO = object()
NEW_HERO = object()
NO_HERO = object()
KEEP_NEW = object()
KEEP_OLD = object()
SHARE = object()
SCAN_ALL = object()
FIX_ALL = object()
IGNORED_CONFLICTS_SETTING = 'ignored_conflicts'
VIOLET_AUTOCHECK_SETTING = 'violet_autocheck'
VIOLET_FIX_NOW, VIOLET_NOT_NOW, VIOLET_NEVER = 'fix', 'later', 'never'
VIOLET_CHOICES = (
    ('Fix it now', 'the original is backed up (violet --undo)', VIOLET_FIX_NOW),
    ('Not now', 'fix it later from Violet Fix mod', VIOLET_NOT_NOW),
    ('Never check new installs automatically', 'turn back on: violet --autocheck on', VIOLET_NEVER),
)
MAX_SHOWN_MODELS = 3
CONFLICT_KEEP, CONFLICT_COMBINE, CONFLICT_SKIP, CONFLICT_IGNORE, CONFLICT_STOP = (
    'keep', 'combine', 'skip', 'ignore', 'stop',
)
CONFLICT_ACTIONS = (
    ('Keep one, disable the other', CONFLICT_KEEP),
    ('Combine them into one mod', CONFLICT_COMBINE),
    ('Not now', CONFLICT_SKIP),
    ('Ignore this pair from now on', CONFLICT_IGNORE),
    ('Skip the remaining conflicts', CONFLICT_STOP),
)
MENU_ACTIONS = (
    ('Install mod from Downloads', 'install', 'newest archives first'),
    ('Enable / disable mods', 'toggle', 'Space flips without leaving the table'),
    ('Characters', 'hero', 'switch the active skin per character'),
    ('Combine mods', 'merge', 'e.g. a skin and its separate voicelines'),
    ('Pack a mod into one VPK', 'pack', 'vpkmerge, with undo'),
    ('Violet Fix mod', 'violet', 'fix stale camera attachments'),
    ('Uninstall mod', 'uninstall', 'removed files are backed up'),
    ('List installed mods', 'list', ''),
    ('Check for conflicts', 'conflicts', 'enabled mods replacing the same files'),
    ('Roll back a backup', 'rollback', ''),
    ('Re-apply gameinfo.gi patch', 'patch', 'after a game update'),
    ('Status', 'status', ''),
)
EMPTY_MODS = 'No mods yet. Choose "Install mod from Downloads", or click 1-click install on GameBanana.'
HERO_ACTIONS = (
    ('Switch the active mod for a character', 'switch'),
    ('List mods by character', 'list'),
    ('Set the character of a mod', 'set'),
    ('Allow or stop a mod sharing its character', 'share'),
)
SIMPLE_COMMANDS = (
    ('status', 'Show game path, patch state, tools, conflicts and backups'),
    ('toggle', 'Enable/disable mods from a picker'),
    ('rollback', 'Restore a backed-up file'),
    ('patch', 'Make gameinfo.gi load citadel/addons (after game updates)'),
    ('unpatch', 'Remove the addons entry from gameinfo.gi'),
    ('register', 'Handle GameBanana 1-click links with dlmm (Windows)'),
    ('unregister', 'Restore the previous 1-click handler (Windows)'),
)


# ----------------------------------------------------------------------
# General helpers
# ----------------------------------------------------------------------

def default_downloads() -> Path:
    fallback = Path.home() / 'Downloads'
    if sys.platform != 'win32':
        return fallback
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SHELL_FOLDERS_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, DOWNLOADS_GUID)
    except OSError:
        return fallback  # no custom Downloads location configured
    return Path(os.path.expandvars(value)) if isinstance(value, str) and value else fallback


def _ask_text(prompt: str) -> str | None:
    for _ in range(MAX_TEXT_ATTEMPTS):
        try:
            answer = console.input(f'[bold]{escape(prompt)}[/bold] ').strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if answer:
            return answer
        warn('Please type a name (Ctrl+C cancels).')
    return None


def _ask_optional_text(prompt: str) -> str | None:
    try:
        answer = console.input(f'[bold]{escape(prompt)}[/bold] ').strip()
    except (KeyboardInterrupt, EOFError):
        return None
    return answer or None


def choose_vpks(vpks: list[ExtractedVpk]) -> list[ExtractedVpk]:
    items = [PickItem(f'Install all {len(vpks)} files as one mod', 'for mods split into several parts', list(vpks))]
    items.extend(PickItem(vpk.relative, format_size(vpk.size), [vpk]) for vpk in vpks)
    choice = pick('This archive has several .vpk files (usually variants) - pick one', items, default_index=1)
    return list(choice.value) if choice else []


def _pick_archive(folder: Path) -> Path | None:
    found = archives.scan_downloads(folder)
    if not found:
        fail(f'No mod archives (.rar/.zip/.7z/.vpk) in {escape(str(folder))}.')
        return None
    installed = {m.source for m in manifest.load_mods()}
    items = [modtable.archive_row(item, str(item.path.resolve()) in installed) for item in found]
    choice = sorting.pick_sorted(f'Select mod archive ({folder})', items, 'archives',
                                 summary=f'{len(found)} archive(s) found')
    return choice.value.path if choice else None


def _mod_items(mods: list[InstalledMod]) -> list[PickItem]:
    return modtable.mod_rows(mods)


def _pick_mod(mods: list[InstalledMod], title: str) -> InstalledMod | None:
    ordered = sorted(mods, key=lambda m: m.name.casefold())
    choice = sorting.pick_sorted(title, _mod_items(ordered), summary=modtable.summary(mods))
    return choice.value if choice else None


def _match_mod(mods: list[InstalledMod], query: str, title: str) -> InstalledMod | None:
    lowered = query.strip().casefold()
    exact = [m for m in mods if m.name.casefold() == lowered]
    if len(exact) == 1:
        return exact[0]
    partial = [m for m in mods if lowered in m.name.casefold()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        fail(f'No matching mod for {escape(query)}.')
        return None
    return _pick_mod(partial, title)


def _select_mod(mods: list[InstalledMod], query: str | None, title: str, empty: str) -> InstalledMod | None:
    if not mods:
        info(empty)
        return None
    return _match_mod(mods, query, title) if query else _pick_mod(mods, title)


def _report_toggle(result: toggler.ToggleResult) -> None:
    ok(f'Enabled [bold]{escape(result.mod.name)}[/bold] ({escape(result.mod.slots)})')
    for other in result.disabled_others:
        info(f'Disabled {escape(other.name)} (same character)')


def _print_mods(mods: list[InstalledMod], order: str = 'name') -> None:
    console.print(modtable.rich_table(sorting.sort_mods(mods, order)))


def _print_by_hero(mods: list[InstalledMod]) -> None:
    for hero in manifest.list_heroes(mods):
        rule(f'[{modtable.rich_style(hero)}]{escape(hero)}[/]')
        _print_mods(manifest.hero_members(mods, hero))
    others = [m for m in mods if not heroes.is_hero(m.hero)]
    if others:
        rule('Other mods')
        _print_mods(others)


# ----------------------------------------------------------------------
# Characters (one enabled mod per character, unless a mod may share)
# ----------------------------------------------------------------------

def _backfill_heroes() -> None:
    try:
        count = toggler.backfill_heroes()
    except DlmmError as e:
        warn(f'Could not detect characters: {escape(str(e))}')
        return
    if count:
        dim(f'Detected the character of {count} mod(s).')


def _rival_names(rivals: list[InstalledMod]) -> str:
    return ', '.join(m.name for m in rivals)


def _settle_new_install(record: InstalledMod, rivals: list[InstalledMod]) -> None:
    """A new mod shares its character with enabled mods: decide which one stays."""
    names = _rival_names(rivals)
    items = [
        PickItem(f'Use {record.name}, disable {names}', 'recommended', KEEP_NEW),
        PickItem('Keep both enabled', f'{record.name} may share {record.hero} from now on', SHARE),
        PickItem(f'Keep {names}, disable {record.name}', 'the new mod stays installed', KEEP_OLD),
    ]
    choice = pick(f'{record.hero} already has {names} enabled', items)
    value = choice.value if choice else KEEP_NEW
    if value is SHARE:
        toggler.set_exclusive(record, False)
        ok(f'{escape(record.name)} may share {escape(record.hero)} with other mods.')
    elif value is KEEP_OLD:
        toggler.disable(record)
        ok(f'Disabled {escape(record.name)}; it stays installed.')
    else:
        for other in toggler.enable(record).disabled_others:
            info(f'Disabled {escape(other.name)} (same character)')


def _enable_with_rules(mod: InstalledMod) -> None:
    """Enable a mod; if its character is taken, ask whether to switch or let both stay enabled."""
    rivals = toggler.enabled_rivals(mod)
    if rivals:
        names = _rival_names(rivals)
        items = [
            PickItem(f'Enable {mod.name}, disable {names}', 'recommended', KEEP_NEW),
            PickItem('Enable both', f'{mod.name} may share {mod.hero} from now on', SHARE),
            PickItem('Cancel', '', None),
        ]
        choice = pick(f'{mod.hero} already has {names} enabled', items)
        if choice is None or choice.value is None:
            warn(f'{escape(mod.name)} was not enabled.')
            return
        if choice.value is SHARE:
            mod = toggler.set_exclusive(mod, False)
    result = toggler.enable(mod)
    _report_toggle(result)
    _check_conflicts(result.mod)


def _resolve_hero(hero: str | None) -> None:
    """If several exclusive mods of one character are enabled, ask which one stays."""
    if not heroes.is_hero(hero):
        return
    members = manifest.hero_members(manifest.load_mods(), hero)
    enabled = [m for m in members if m.enabled and m.exclusive]
    if len(enabled) < 2:
        return
    warn(f'{len(enabled)} mods for {escape(hero)} are enabled, but only one can be active.')
    choice = sorting.pick_sorted(f'Which {hero} mod should stay enabled?', _mod_items(enabled))
    if choice is None:
        warn('Left as is; run: hero switch')
        return
    _report_toggle(toggler.enable(choice.value))


def _choose_hero_name(mods: list[InstalledMod], query: str | None) -> str | None:
    names = manifest.list_heroes(mods)
    if query:
        wanted = manifest.canonical_hero(mods, query)
        match = next((h for h in names if wanted and manifest.hero_key(h) == manifest.hero_key(wanted)), None)
        if match is None:
            fail(f'No installed mods for {escape(query)}.')
        return match
    items = [PickItem(h, f'{len(manifest.hero_members(mods, h))} mods', h) for h in names]
    choice = pick('Select character', items)
    return choice.value if choice else None


def _hero_switch(args) -> int:
    mods = manifest.load_mods()
    if not manifest.list_heroes(mods):
        info('No character mods installed yet.')
        return 0
    hero = _choose_hero_name(mods, getattr(args, 'hero', None))
    if hero is None:
        return 0
    members = sorted(manifest.hero_members(mods, hero), key=lambda m: m.name.casefold())
    items = _mod_items(members) + [PickItem('None (disable all)', '', DISABLE_ALL, pinned=True)]
    active = next((i for i, m in enumerate(members) if m.enabled), len(members))
    choice = sorting.pick_sorted(f'Active mod for {hero}', items, default_index=active)
    if choice is None:
        return 0
    if choice.value is DISABLE_ALL:
        for mod in toggler.disable_hero(hero):
            ok(f'Disabled {escape(mod.name)}')
        return 0
    result = toggler.enable(choice.value)
    _report_toggle(result)
    _check_conflicts(result.mod)
    return 0


def _hero_list(args) -> int:
    mods = manifest.load_mods()
    if not mods:
        info(EMPTY_MODS)
        return 0
    _print_by_hero(mods)
    return 0


def _pick_hero_value(mods: list[InstalledMod], mod: InstalledMod) -> tuple[bool, object]:
    """Returns (chosen, value): a typed or listed name, AUTO_HERO, or None for no character."""
    items = [PickItem('Detect automatically', 'from the files inside the mod', AUTO_HERO)]
    for hero in manifest.list_heroes(mods):
        current = bool(mod.hero) and manifest.hero_key(hero) == manifest.hero_key(mod.hero)
        items.append(PickItem(hero, 'current' if current else '', hero))
    items.append(PickItem('Other…', 'type a character name', NEW_HERO))
    items.append(PickItem('No character', 'never exclusive', NO_HERO))
    choice = pick(f'Character for {mod.name}', items)
    if choice is None:
        return False, None
    if choice.value is NEW_HERO:
        typed = _ask_text('Character name:')
        return typed is not None, typed
    if choice.value is NO_HERO:
        return True, None
    return True, choice.value


def _apply_hero(mod: InstalledMod, value) -> int:
    word = value.strip().lower() if isinstance(value, str) else ''
    if value is AUTO_HERO or word == 'auto':
        updated = toggler.refresh_hero(mod)
    elif value is None or word == 'none':
        updated = toggler.set_hero(mod, None)
    else:
        updated = toggler.set_hero(mod, value)
    label = updated.hero or 'no character'
    ok(f'{escape(updated.name)}: {escape(label)}')
    _resolve_hero(updated.hero)
    return 0


def _hero_set(args) -> int:
    mods = manifest.load_mods()
    target = _select_mod(mods, getattr(args, 'mod', None), 'Select mod', EMPTY_MODS)
    if target is None:
        return 0
    value = getattr(args, 'hero', None)
    if value is None:
        chosen, value = _pick_hero_value(mods, target)
        if not chosen:
            return 0
    return _apply_hero(target, value)


def _hero_share(args) -> int:
    target = _select_mod(manifest.load_mods(), getattr(args, 'mod', None), 'Select mod', EMPTY_MODS)
    if target is None:
        return 0
    if target.exclusive:
        toggler.set_exclusive(target, False)
        ok(f'{escape(target.name)} may now stay enabled next to other mods for its character.')
        return 0
    updated = toggler.set_exclusive(target, True)
    ok(f'{escape(target.name)} is exclusive again.')
    _resolve_hero(updated.hero)
    return 0


HERO_HANDLERS = {
    'switch': _hero_switch,
    'list': _hero_list,
    'set': _hero_set,
    'share': _hero_share,
}


# ----------------------------------------------------------------------
# Conflicts
# ----------------------------------------------------------------------

def _mod_label(mod: InstalledMod) -> str:
    where = mod.slots if mod.enabled else 'disabled'
    return f'{mod.name} ({where})'


def _load_ignored() -> set[tuple[str, str]]:
    raw = get_setting(IGNORED_CONFLICTS_SETTING, [])
    if not isinstance(raw, list):
        return set()
    pairs: set[tuple[str, str]] = set()
    for pair in raw:
        if isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair):
            first, second = sorted(pair)
            pairs.add((first, second))
    return pairs


def _ignore_pair(a: InstalledMod, b: InstalledMod) -> None:
    ignored = _load_ignored() | {conflicts.pair_key(a, b)}
    set_setting(IGNORED_CONFLICTS_SETTING, sorted([list(p) for p in ignored]))
    dim('Pair ignored. Reset with: python deadlock_mm.py conflicts --reset-ignored')


def _report_conflict(a: InstalledMod, b: InstalledMod, conflict: conflicts.Conflict) -> None:
    warn(f'[bold]{escape(_mod_label(a))}[/bold] and [bold]{escape(_mod_label(b))}[/bold] '
         f'both replace {conflict.count} file(s):')
    for path in conflict.sample:
        dim(f'    {escape(path)}')
    if conflict.count > len(conflict.sample):
        dim(f'    … and {conflict.count - len(conflict.sample)} more')


def _fresh_pair(conflict: conflicts.Conflict) -> tuple[InstalledMod, InstalledMod] | None:
    """Current records of the pair, or None if the conflict is already resolved."""
    a = manifest.find_mod(conflict.first.mod_id)
    b = manifest.find_mod(conflict.second.mod_id)
    if a is None or b is None or not (a.enabled and b.enabled):
        return None
    return a, b


def _ask_conflict_action(a: InstalledMod, b: InstalledMod) -> str:
    items = [PickItem(label, '', key) for label, key in CONFLICT_ACTIONS]
    choice = pick(f'{_mod_label(a)} / {_mod_label(b)}: what should happen?', items)
    return choice.value if choice else CONFLICT_STOP


def _keep_one(a: InstalledMod, b: InstalledMod) -> None:
    choice = sorting.pick_sorted('Which one stays enabled?', _mod_items([a, b]))
    if choice is None:
        warn('Nothing changed.')
        return
    other = b if choice.value.mod_id == a.mod_id else a
    toggler.disable(other)
    ok(f'Disabled {escape(other.name)}')


def _combine_pair(a: InstalledMod, b: InstalledMod) -> None:
    choice = sorting.pick_sorted('Which mod should be kept (the other is merged into it)?', _mod_items([a, b]))
    if choice is None:
        warn('Nothing changed.')
        return
    source = b if choice.value.mod_id == a.mod_id else a
    _show_merge_preview(choice.value, [source])
    if not confirm('Combine these into one mod?', default=True):
        warn('Nothing changed.')
        return
    record = merger.merge(choice.value, [source])
    ok(f'Combined into [bold]{escape(record.name)}[/bold] ({len(record.files)} files)')
    _offer_pack(record)


def _handle_conflicts(report: conflicts.ConflictReport) -> int:
    if report.conflicts:
        warn(f'{len(report.conflicts)} conflict(s) between enabled mods.')
    handled = 0
    for conflict in report.conflicts:
        pair = _fresh_pair(conflict)
        if pair is None:
            continue
        handled += 1
        _report_conflict(*pair, conflict)
        action = _ask_conflict_action(*pair)
        if action == CONFLICT_STOP:
            break
        if action == CONFLICT_KEEP:
            _keep_one(*pair)
        elif action == CONFLICT_COMBINE:
            _combine_pair(*pair)
        elif action == CONFLICT_IGNORE:
            _ignore_pair(*pair)
    return handled


def _check_conflicts(only_with: InstalledMod | None = None) -> None:
    report = conflicts.find_conflicts(manifest.load_mods(), only_with, _load_ignored())
    if report.unreadable:
        dim(f'{len(report.unreadable)} VPK file(s) could not be read for conflict checks (run: conflicts).')
    _handle_conflicts(report)


# ----------------------------------------------------------------------
# Install
# ----------------------------------------------------------------------

def _report_install(record: InstalledMod) -> None:
    where = record.slots if record.enabled else 'disabled (parked)'
    who = f' for {escape(record.hero)}' if record.hero else ''
    ok(f'Installed [bold]{escape(record.name)}[/bold]{who} as {escape(where)}')
    if len(record.files) > 1:
        dim(f'{len(record.files)} files are managed together as one mod.')
    if record.enabled:
        dim('Restart Deadlock if it is running.')


def _confirm_duplicate(existing: InstalledMod) -> bool:
    return confirm(f'Already installed as {_mod_label(existing)} - install anyway?', default=False)


def _install_into(archive: Path, name: str, game, mods: list[InstalledMod], query: str, args) -> int:
    target = _select_mod(mods, query, 'Add files to which mod?', EMPTY_MODS)
    if target is None:
        return 1
    request = InstallRequest(archive, name, into_mod_id=target.mod_id)
    rule(f'Adding {escape(archive.name)} to {escape(target.name)}')
    record = installer.install(request, game, choose_vpks, _confirm_duplicate)
    if record is None:
        warn('Install cancelled; nothing changed.')
        return 0
    ok(f'{escape(record.name)} now has {len(record.files)} files')
    _offer_violet_fix(record, game, args)
    current = manifest.find_mod(record.mod_id)
    if current is not None and current.enabled:
        _check_conflicts(current)
    return 0


def _install_flow(archive: Path, name: str, args, gamebanana_ids: tuple = (None, None)) -> int:
    game = find_game(args.game_dir)
    mods = manifest.load_mods()
    into = getattr(args, 'into', None)
    if into:
        return _install_into(archive, name, game, mods, into, args)
    request = InstallRequest(
        archive, name, gamebanana_ids[0], gamebanana_ids[1],
        hero=getattr(args, 'hero', None), share=bool(getattr(args, 'share', False)),
    )
    rule(f'Installing {escape(name)}')
    record = installer.install(request, game, choose_vpks, _confirm_duplicate)
    if record is None:
        warn('Install cancelled; nothing changed.')
        return 0
    _report_install(record)
    rivals = toggler.enabled_rivals(record)
    if rivals:
        _settle_new_install(record, rivals)
    _offer_violet_fix(record, game, args)
    current = manifest.find_mod(record.mod_id)
    if current is not None and current.enabled:
        _check_conflicts(current)
    return 0


# ----------------------------------------------------------------------
# Violet check on install
# ----------------------------------------------------------------------

def _violet_autocheck_on() -> bool:
    try:
        return get_setting(VIOLET_AUTOCHECK_SETTING) is not False
    except DlmmError as e:
        warn(f'Could not read the Violet check setting: {escape(str(e))}')
        return False


def _should_autocheck(args, game) -> bool:
    if sys.platform != 'win32' or getattr(args, 'no_violet_check', False):
        return False
    if not (game.citadel / violet.BASE_PAK).is_file():
        return False
    return _violet_autocheck_on()


def _autocheck_scan(mod: InstalledMod, game):
    """Scan the new mod; problems become a warning and return None."""
    if not vpkmerge.tool_path().is_file():
        dim('Downloading vpkmerge for the Violet check (first use, about 9 MB)...')
    try:
        with console.status('Checking for Violet update problems...'):
            return violet.scan(mod, game)
    except DlmmError as e:
        warn(f'Violet check skipped: {escape(str(e))}')
        return None


def _report_autocheck(check) -> bool:
    """Print the result; True when stale files can be fixed."""
    if not check.stale_files:
        if check.status == violet.SPLIT:
            dim('Violet check: split mod, not supported - skipped.')
        elif check.status in (violet.CHANGED, violet.ERROR):
            warn(f'Violet check: {escape(check.summary)}')
        else:
            dim('Violet check: no fix needed.')
        return False
    warn(f'{escape(check.mod.name)} has stale camera attachments from the Violet update ({escape(check.summary)}).')
    models = [model for item in check.stale_files for model in item.stale_models]
    for model in models[:MAX_SHOWN_MODELS]:
        dim(f'    {escape(model)}')
    if len(models) > MAX_SHOWN_MODELS:
        dim(f'    … and {len(models) - MAX_SHOWN_MODELS} more')
    return True


def _ask_violet_choice(mod: InstalledMod) -> str:
    items = [PickItem(label, hint, key) for label, hint, key in VIOLET_CHOICES]
    choice = pick(f'Fix {mod.name} now?', items)
    return choice.value if choice else VIOLET_NOT_NOW


def _disable_autocheck() -> None:
    try:
        set_setting(VIOLET_AUTOCHECK_SETTING, False)
    except DlmmError as e:
        warn(f'Could not save your answer: {escape(str(e))}')
        return
    dim('New installs will not be checked. Turn it back on with: python deadlock_mm.py violet --autocheck on')


def _offer_violet_fix(record: InstalledMod, game, args) -> None:
    """Scan a freshly installed mod and offer the Violet fix when it is stale."""
    if not _should_autocheck(args, game):
        return
    current = manifest.find_mod(record.mod_id)
    if current is None:
        return
    check = _autocheck_scan(current, game)
    if check is None or not _report_autocheck(check):
        return
    choice = _ask_violet_choice(current)
    if choice == VIOLET_FIX_NOW:
        _violet_fix([current], game)
    elif choice == VIOLET_NEVER:
        _disable_autocheck()
    else:
        dim('Left as is; fix it later from Violet Fix mod.')


def _download_with_progress(remote: RemoteFile, folder: Path) -> Path:
    columns = ('[progress.description]{task.description}', BarColumn(), DownloadColumn(),
               TransferSpeedColumn(), TimeRemainingColumn())
    with Progress(*columns, console=console) as progress:
        task = progress.add_task('Downloading', total=remote.size or None)

        def _update(done: int, total: int) -> None:
            progress.update(task, completed=done, total=total or None)

        return download(remote, folder, _update)


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------

def cmd_install(args) -> int:
    archive = Path(args.archive).expanduser() if args.archive else _pick_archive(Path(args.downloads))
    if archive is None:
        warn('No archive selected.')
        return 0
    return _install_flow(archive, args.name or archive.stem, args)


def _offer_unpatch(args) -> None:
    if manifest.load_mods():
        return
    try:
        game = find_game(args.game_dir)
    except DlmmError as e:
        warn(escape(str(e)))
        return
    if installer.unmanaged_vpks(game.addons, []):
        return
    if confirm('No mods left. Remove the addons entry from gameinfo.gi too?'):
        if gameinfo.remove_patch(game.gameinfo):
            ok('Removed the addons entry (backup saved).')


def cmd_uninstall(args) -> int:
    target = _select_mod(manifest.load_mods(), args.name, 'Select mod to uninstall', EMPTY_MODS)
    if target is None:
        return 0
    if not confirm(f'Uninstall {target.name} ({len(target.files)} file(s))?'):
        warn('Uninstall cancelled.')
        return 0
    result = installer.uninstall(target)
    for slot in result.removed:
        ok(f'Removed {escape(slot)} (backup kept, see rollback)')
    for note in result.skipped:
        warn(f'Skipped {escape(note)}')
    _offer_unpatch(args)
    return 0


def cmd_enable(args) -> int:
    mods = manifest.load_mods()
    candidates = mods if args.name else [m for m in mods if not m.enabled]
    target = _select_mod(candidates, args.name, 'Select mod to enable', 'No disabled mods.')
    if target is None:
        return 0
    _enable_with_rules(target)
    return 0


def cmd_disable(args) -> int:
    mods = manifest.load_mods()
    candidates = mods if args.name else [m for m in mods if m.enabled]
    target = _select_mod(candidates, args.name, 'Select mod to disable', 'No enabled mods.')
    if target is None:
        return 0
    toggler.disable(target)
    ok(f'Disabled {escape(target.name)} (files parked, not deleted)')
    return 0


def _flip(mod: InstalledMod) -> None:
    try:
        if mod.enabled:
            toggler.disable(mod)
            ok(f'Disabled {escape(mod.name)}')
            return
        _enable_with_rules(mod)
    except DlmmError as e:
        fail(escape(str(e)))


def _quick_flip(mod: InstalledMod) -> str:
    """Flip without prompts (Space in the table); enabling enforces the one-per-character rule."""
    current = toggler.fresh(mod)
    if current.enabled:
        toggler.disable(current)
        return f'Disabled {current.name}'
    result = toggler.enable(current)
    others = ', '.join(m.name for m in result.disabled_others)
    suffix = f' · disabled {others} (same character)' if others else ''
    return f'Enabled {current.name}{suffix}'


def _space_flipper(flipped: list[str]):
    def _on_space(item: PickItem) -> SpaceResult | None:
        if not isinstance(item.value, InstalledMod):
            return None
        try:
            status = _quick_flip(item.value)
            flipped.append(item.value.mod_id)
        except DlmmError as e:
            status = f'✘ {e}'
        mods = sorted(manifest.load_mods(), key=lambda m: m.name.casefold())
        return SpaceResult(_mod_items(mods), status, modtable.summary(mods))
    return _on_space


def _check_flipped(flipped: list[str]) -> None:
    """Conflict checks for mods enabled with Space, once the table is closed."""
    for mod_id in dict.fromkeys(flipped):
        mod = manifest.find_mod(mod_id)
        if mod is not None and mod.enabled:
            _check_conflicts(mod)


def cmd_toggle(args) -> int:
    flipped: list[str] = []
    on_space = _space_flipper(flipped)
    selected = None
    for _ in range(MAX_MENU_ROUNDS):
        mods = sorted(manifest.load_mods(), key=lambda m: m.name.casefold())
        if not mods:
            info(EMPTY_MODS)
            break
        index = next((i for i, m in enumerate(mods) if m.mod_id == selected), 0)
        choice = sorting.pick_sorted(
            'Enable / disable mods (Space flips and stays, Enter flips, Esc when done)', _mod_items(mods),
            default_index=index, summary=modtable.summary(mods), on_space=on_space,
        )
        if choice is None:
            break
        selected = choice.value.mod_id
        _flip(manifest.find_mod(selected) or choice.value)
    _check_flipped(flipped)
    return 0


def _menu_hero_args(args) -> argparse.Namespace:
    sub = argparse.Namespace(**vars(args))
    sub.mod = None
    sub.hero = None
    return sub


def cmd_hero(args) -> int:
    _backfill_heroes()
    action = getattr(args, 'hero_action', None)
    if action is not None:
        return HERO_HANDLERS[action](args)
    choice = pick('Characters', [PickItem(label, '', key) for label, key in HERO_ACTIONS])
    if choice is None:
        return 0
    return HERO_HANDLERS[choice.value](_menu_hero_args(args))


def cmd_list(args) -> int:
    _backfill_heroes()
    order = getattr(args, 'sort', None) or 'character'
    if order == 'character':
        return _hero_list(args)
    mods = manifest.load_mods()
    if not mods:
        info(EMPTY_MODS)
        return 0
    rule('Installed mods, newest first' if order == 'time' else 'Installed mods, A→Z')
    _print_mods(mods, order)
    return 0


def _offer_duplicate_cleanup(mods: list[InstalledMod]) -> None:
    for older, newer in conflicts.find_duplicates(mods):
        warn(f'{escape(_mod_label(newer))} has the same files as {escape(_mod_label(older))} (installed twice).')
        if not confirm(f'Uninstall the newer copy ({newer.name})?', default=True):
            continue
        result = installer.uninstall(newer)
        for slot in result.removed:
            ok(f'Removed {escape(slot)} (backup kept)')
        for note in result.skipped:
            warn(f'Skipped {escape(note)}')


def cmd_conflicts(args) -> int:
    if getattr(args, 'reset_ignored', False):
        set_setting(IGNORED_CONFLICTS_SETTING, None)
        ok('Ignored conflict pairs cleared.')
    _offer_duplicate_cleanup(manifest.load_mods())
    report = conflicts.find_conflicts(manifest.load_mods(), None, _load_ignored())
    for problem in report.unreadable:
        dim(f'Unreadable: {escape(problem)}')
    if _handle_conflicts(report) == 0:
        ok('No enabled mods replace the same files.')
    return 0


def _marked(chosen: list[str], by_id: dict) -> list[InstalledMod]:
    return [by_id[mod_id] for mod_id in chosen if mod_id in by_id]


def _toggle_mark(chosen: list[str], mod_id: str) -> str:
    """Mark or unmark a mod for combining; returns the verb for the status line."""
    if mod_id in chosen:
        chosen.remove(mod_id)
        return 'Unmarked'
    if len(chosen) >= merger.MAX_SOURCES:
        return f'Limit of {merger.MAX_SOURCES} reached, not marked:'
    chosen.append(mod_id)
    return 'Marked'


def _merge_items(target: InstalledMod, candidates: list, chosen: list[str]) -> list[PickItem]:
    count = len(chosen)
    if count:
        done = f'✔ Combine {count} mod(s) into {target.name}'
    else:
        done = 'Combine… (mark mods first with Space or Enter)'
    items = [modtable.merge_row(target, 'keep'), PickItem(done, '', DONE, pinned=True)]
    marked = set(chosen)
    items.extend(modtable.merge_row(m, 'add' if m.mod_id in marked else '', hit) for m, hit in candidates)
    return items


def _merge_marker(target: InstalledMod, candidates: list, chosen: list[str], by_id: dict):
    def _on_space(item: PickItem) -> SpaceResult | None:
        mod = item.value
        if not isinstance(mod, InstalledMod) or mod.mod_id == target.mod_id:
            return None
        verb = _toggle_mark(chosen, mod.mod_id)
        summary = modtable.merge_summary(target, _marked(chosen, by_id))
        return SpaceResult(_merge_items(target, candidates, chosen), f'{verb} {mod.name}', summary)
    return _on_space


def _pick_merge_sources(mods: list[InstalledMod], target: InstalledMod) -> list[InstalledMod]:
    """One table: Space or Enter marks mods (☑ add); the pinned Combine row finishes."""
    candidates = merger.merge_candidates(mods, target)
    if not candidates:
        return []
    by_id = {m.mod_id: m for m, _hit in candidates}
    chosen: list[str] = []
    on_space = _merge_marker(target, candidates, chosen, by_id)
    title = f'Step 2/2 · Combine into {target.name}: Space or Enter marks mods, then choose Combine'
    focus = None
    for _ in range(MAX_MENU_ROUNDS):
        items = _merge_items(target, candidates, chosen)
        index = next((i for i, item in enumerate(items) if focus and item.key == focus), 2)
        choice = sorting.pick_sorted(title, items, 'merge', default_index=index,
                                     summary=modtable.merge_summary(target, _marked(chosen, by_id)),
                                     on_space=on_space)
        if choice is None:
            return []
        if choice.value is DONE:
            if chosen:
                return _marked(chosen, by_id)
            warn('Mark at least one mod first (Space or Enter on its row).')
            continue
        if not isinstance(choice.value, InstalledMod) or choice.value.mod_id == target.mod_id:
            continue
        verb = _toggle_mark(chosen, choice.value.mod_id)
        dim(f'{escape(verb)} {escape(choice.value.name)}')
        focus = choice.value.mod_id
    return _marked(chosen, by_id)


def _merge_warnings(target: InstalledMod, sources: list[InstalledMod]) -> list[str]:
    notes = []
    state = 'enabled' if target.enabled else 'disabled'
    keep_hero = target.hero if heroes.is_hero(target.hero) else 'no character'
    for source in sources:
        if source.enabled != target.enabled:
            notes.append(f'{source.name} will be {state} to match {target.name}.')
        if heroes.is_hero(source.hero) and source.hero != target.hero:
            notes.append(f'{source.name} is for {source.hero}; the combined mod keeps {keep_hero}.')
    if any(m.packed_from for m in (target, *sources)):
        notes.append('Packed mods lose pack --undo when combined.')
    return notes


def _show_merge_preview(target: InstalledMod, sources: list[InstalledMod]) -> None:
    console.print(modtable.merge_preview_table(target, sources))
    files = len(target.files) + sum(len(s.files) for s in sources)
    state = 'enabled' if target.enabled else 'disabled'
    info(f'Result: one mod, [bold]{escape(target.name)}[/bold], with {files} files, {state}.')
    for note in _merge_warnings(target, sources):
        warn(escape(note))


def cmd_merge(args) -> int:
    mods = manifest.load_mods()
    if len(mods) < 2:
        info('You need at least two installed mods to combine.')
        return 0
    title = 'Step 1/2 · Pick the mod to keep (the others are merged into it)'
    target = _select_mod(mods, getattr(args, 'target', None), title, EMPTY_MODS)
    if target is None:
        return 0
    sources = _pick_merge_sources(mods, target)
    if not sources:
        warn('Nothing marked; nothing changed.')
        return 0
    _show_merge_preview(target, sources)
    if not confirm('Combine these into one mod?', default=True):
        warn('Cancelled.')
        return 0
    new_name = _ask_optional_text(f'Name for the combined mod (Enter keeps {target.name}):')
    record = merger.merge(target, sources, new_name)
    where = record.slots if record.enabled else 'disabled'
    ok(f'Combined into [bold]{escape(record.name)}[/bold]: {len(record.files)} files ({escape(where)})')
    _offer_pack(record)
    return 0


# ----------------------------------------------------------------------
# Pack (vpkmerge)
# ----------------------------------------------------------------------

def _game_closed_or_confirmed() -> bool:
    if violet.game_running():
        return confirm('Deadlock seems to be running. Replacing VPKs now can crash it. Continue anyway?')
    return True


def _pick_pack_order(mod: InstalledMod) -> list[str] | None:
    """Part slots, lowest priority first; the chosen winner goes last."""
    mains = units.mains(mod.files)
    items = [PickItem(f.slot, f.original, f.slot) for f in mains]
    choice = pick(f'{mod.name}: which part should win where they overlap?', items, default_index=len(items) - 1)
    if choice is None:
        return None
    return [f.slot for f in mains if f.slot != choice.value] + [choice.value]


def _pack_flow(mod: InstalledMod) -> None:
    order = _pick_pack_order(mod)
    if order is None:
        warn('Pack cancelled.')
        return
    if not _game_closed_or_confirmed():
        return
    info('Packing with vpkmerge...')
    record = packer.pack(mod, order)
    ok(f'Packed {len(order)} VPKs into {escape(record.slots)} (originals kept: pack --undo).')
    if record.enabled:
        _check_conflicts(record)


def _offer_pack(record: InstalledMod) -> None:
    if sys.platform != 'win32' or len(units.mains(record.files)) < 2:
        return
    if confirm('Pack its VPKs into one file with vpkmerge? (best when the parts overlap, e.g. two versions of a skin)'):
        _pack_flow(manifest.find_mod(record.mod_id) or record)


def cmd_pack(args) -> int:
    mods = manifest.load_mods()
    if getattr(args, 'undo', False):
        packed = [m for m in mods if m.packed_from]
        target = _select_mod(packed, args.name, 'Undo the pack of which mod?', 'No packed mods.')
        if target is None or not _game_closed_or_confirmed():
            return 0
        restored = packer.undo_pack(target)
        ok(f'{escape(restored.name)} is back to {len(units.mains(restored.files))} separate VPKs.')
        return 0
    multi = [m for m in mods if len(units.mains(m.files)) >= 2 and not m.packed_from]
    target = _select_mod(multi, args.name, 'Pack which mod into one VPK?', 'No mods with several VPKs (combine mods first).')
    if target is not None:
        _pack_flow(target)
    return 0


# ----------------------------------------------------------------------
# Violet Fix mod
# ----------------------------------------------------------------------

def _violet_scan(mods: list[InstalledMod], game) -> dict:
    checks = {}
    with console.status('Checking mods with vpkmerge...'):
        for mod in mods[:violet.MAX_MODS]:
            checks[mod.mod_id] = violet.scan(mod, game)
    return checks


def _violet_items(mods: list[InstalledMod], checks: dict) -> list[PickItem]:
    items = [PickItem('Scan all mods', 'checks every mod with vpkmerge', SCAN_ALL, pinned=True)]
    stale = [c for c in checks.values() if c.stale_files]
    if stale:
        items.append(PickItem(f'Fix all stale mods ({len(stale)})', 'originals are backed up', FIX_ALL, pinned=True))
    for mod in sorted(mods, key=lambda m: m.name.casefold()):
        check = checks.get(mod.mod_id)
        note = ((check.summary, modtable.STATUS_STYLES.get(check.status, modtable.DIM)),) if check else ()
        items.append(modtable.mod_row(mod, note))
    return items


def _violet_summary(mods: list[InstalledMod], checks: dict) -> str:
    if not checks:
        return f'{modtable.summary(mods)} · choose Scan all mods to check them'
    stale = sum(1 for c in checks.values() if c.stale_files)
    return f'{modtable.summary(mods)} · {stale} stale'


def _violet_fix(targets: list[InstalledMod], game) -> None:
    if not _game_closed_or_confirmed():
        return
    for mod in targets:
        try:
            result = violet.fix(mod, game)
        except DlmmError as e:
            fail(f'{escape(mod.name)}: {escape(str(e))}')
            continue
        for slot in result.fixed:
            ok(f'Fixed {escape(mod.name)} / {escape(slot)} (original kept: violet --undo)')
        for note in result.notes:
            warn(f'{escape(mod.name)}: {escape(note)}')
        if not result.fixed and not result.notes:
            info(f'{escape(mod.name)} needs no fix.')


def _violet_one(mod: InstalledMod, game) -> None:
    check = violet.scan(mod, game)
    info(f'{escape(mod.name)}: {escape(check.summary)}')
    for file_check in check.files:
        for model in file_check.stale_models:
            dim(f'    {escape(model)}')
    if check.stale_files and confirm(f'Fix {mod.name}? The original is backed up for undo.', default=True):
        _violet_fix([mod], game)


def _violet_undo(args, mods: list[InstalledMod]) -> int:
    fixed = [m for m in mods if any(f.healed_from for f in m.files)]
    title = 'Undo the Violet fix of which mod?'
    target = _select_mod(fixed, getattr(args, 'name', None), title, 'No Violet-fixed mods.')
    if target is None or not _game_closed_or_confirmed():
        return 0
    restored = violet.undo(target)
    ok(f'Restored the original files of {escape(restored.name)}.')
    return 0


def cmd_violet(args) -> int:
    autocheck = getattr(args, 'autocheck', None)
    if autocheck is not None:
        set_setting(VIOLET_AUTOCHECK_SETTING, None if autocheck == 'on' else False)
        ok(f'Violet check on install: {autocheck}')
        return 0
    game = find_game(args.game_dir)
    mods = manifest.load_mods()
    if not mods:
        info(EMPTY_MODS)
        return 0
    if getattr(args, 'undo', False):
        return _violet_undo(args, mods)
    if getattr(args, 'name', None):
        target = _match_mod(mods, args.name, 'Select mod')
        if target is not None:
            _violet_one(target, game)
        return 0
    checks = _violet_scan(mods, game) if getattr(args, 'all', False) else {}
    for _ in range(MAX_MENU_ROUNDS):
        choice = sorting.pick_sorted('Violet Fix mod', _violet_items(mods, checks),
                                     summary=_violet_summary(mods, checks))
        if choice is None:
            return 0
        if choice.value is SCAN_ALL:
            checks = _violet_scan(mods, game)
            continue
        if choice.value is FIX_ALL:
            stale = [c.mod for c in checks.values() if c.stale_files]
            if confirm(f'Fix {len(stale)} mod(s)? Originals are backed up.', default=True):
                _violet_fix(stale, game)
            checks = {}
        else:
            _violet_one(choice.value, game)
            checks.pop(choice.value.mod_id, None)
        mods = manifest.load_mods()
    return 0


def _report_patch_state(state: str) -> None:
    if state == gameinfo.PATCHED:
        ok('gameinfo.gi: loads citadel/addons')
    elif state == gameinfo.INCOMPLETE:
        warn('gameinfo.gi: patch incomplete (missing Mod/Write paths, game will crash) - run: patch')
    else:
        warn('gameinfo.gi: not patched (run: patch)')


def _status_mods(mods: list[InstalledMod]) -> None:
    disabled = sum(1 for m in mods if not m.enabled)
    names = manifest.list_heroes(mods)
    info(f'Managed mods: {len(mods)} ({disabled} disabled, {len(names)} characters)')
    for hero in names:
        active = [m for m in manifest.hero_members(mods, hero) if m.enabled and m.exclusive]
        if len(active) > 1:
            warn(f'{escape(hero)} has {len(active)} enabled mods (run: hero switch).')
    report = conflicts.find_conflicts(mods, None, _load_ignored())
    if report.conflicts:
        warn(f'{len(report.conflicts)} conflict(s) between enabled mods (run: conflicts).')
    duplicates = conflicts.find_duplicates(mods)
    if duplicates:
        warn(f'{len(duplicates)} mod(s) installed twice (run: conflicts).')


def _status_game(args) -> None:
    try:
        game = find_game(args.game_dir)
    except DlmmError as e:
        fail(escape(str(e)))
        return
    ok(f'Game folder: {escape(str(game.citadel))}')
    try:
        state = gameinfo.patch_state(gameinfo.read_gameinfo(game.gameinfo))
    except DlmmError as e:
        fail(f'gameinfo.gi: {escape(str(e))}')
    else:
        _report_patch_state(state)
    mods = manifest.load_mods()
    _status_mods(mods)
    unmanaged = installer.unmanaged_vpks(game.addons, mods)
    if unmanaged:
        joined = ', '.join(unmanaged)
        warn(f'VPKs in addons not managed by dlmm: {escape(joined)}')


def _status_tools() -> None:
    tool = archives.find_rar_tool()
    if tool:
        ok(f'RAR extractor: {escape(tool.path)}')
    else:
        warn('No RAR extractor found (install 7-Zip or WinRAR).')
    if archives.has_py7zr():
        ok('7z support: py7zr installed')
    else:
        warn('7z support: py7zr missing (pip install py7zr)')
    info(f'vpkmerge: {escape(vpkmerge.tool_state())}')
    info(f"Violet check on install: {'on' if _violet_autocheck_on() else 'off'}")


def _status_backups() -> None:
    entries = backups.list_backups()
    total = sum(e.size for e in entries)
    root = escape(str(backups.backups_root()))
    info(f'Backups: {len(entries)} ({format_size(total)}) in {root}')


def cmd_status(args) -> int:
    rule(f'dlmm {__version__} status')
    _status_game(args)
    _status_tools()
    info(f'1-click handler: {escape(protocol.status())}')
    _status_backups()
    info(f'Downloads folder: {escape(str(args.downloads))}')
    return 0


def _backup_hint(entry: backups.BackupEntry) -> str:
    pinned = ' · original' if entry.pinned else ''
    return f'{format_size(entry.size)} · {format_age(entry.created)}{pinned}'


def _warn_if_stale_gameinfo(entry: backups.BackupEntry) -> None:
    if entry.stored_file.lower() != 'gameinfo.gi':
        return
    try:
        old_text = gameinfo.read_gameinfo(entry.stored_path)
        current_text = gameinfo.read_gameinfo(Path(entry.original_path))
        stale = gameinfo.base_layout(old_text) != gameinfo.base_layout(current_text)
    except DlmmError as e:
        warn(f'Could not compare with the current gameinfo.gi: {escape(str(e))}')
        return
    if stale:
        warn('This backup is from an older game version; restoring it may break the game. '
             'Prefer Steam verify + patch instead.')


def _warn_if_tracked_backup(entry: backups.BackupEntry) -> None:
    for mod in manifest.load_mods():
        if any(f.heal_backup == entry.backup_id for f in mod.files):
            warn(f'This is the original of a Violet fix ({escape(mod.name)}). Use violet --undo instead.')
            return
        if entry.backup_id in mod.pack_backups:
            warn(f'This is a part of the packed mod {escape(mod.name)}. Use pack --undo instead.')
            return


def cmd_rollback(args) -> int:
    entries = backups.list_backups()
    if not entries:
        info('No backups have been made yet.')
        return 0
    items = [PickItem(f'{e.stored_file} · {e.reason}', _backup_hint(e), e) for e in entries]
    choice = pick('Select a backup to restore (newest first)', items)
    if choice is None:
        return 0
    entry = choice.value
    console.print(Panel(
        f'File: [bold]{escape(entry.stored_file)}[/bold]\n'
        f'Restore to: {escape(entry.original_path)}\n'
        f'Reason: {escape(entry.reason)}\n'
        f'Taken: {escape(format_age(entry.created))}',
        title='Roll back', border_style='yellow',
    ))
    _warn_if_stale_gameinfo(entry)
    _warn_if_tracked_backup(entry)
    if not confirm('Restore this backup? The current file is backed up first.'):
        warn('Rollback cancelled.')
        return 0
    backups.restore_backup(entry)
    ok(f'Restored {escape(entry.original_path)}')
    if entry.stored_file.lower().endswith('.vpk'):
        dim('Restored VPKs are not tracked as mods; status lists them as unmanaged.')
    return 0


def cmd_patch(args) -> int:
    game = find_game(args.game_dir)
    if gameinfo.ensure_patched(game.gameinfo):
        ok('gameinfo.gi patched (backup saved).')
    else:
        info('gameinfo.gi is already patched.')
    return 0


def cmd_unpatch(args) -> int:
    game = find_game(args.game_dir)
    if not confirm('Remove citadel/addons from gameinfo.gi? Mods will stop loading.'):
        return 0
    if gameinfo.remove_patch(game.gameinfo):
        ok('Addons entry removed (backup saved).')
    else:
        info('gameinfo.gi had no addons entry.')
    return 0


def cmd_register(args) -> int:
    previous = protocol.register()
    set_setting(PROTOCOL_PROMPT_SETTING, None)
    ok('deadlock-mod-manager: links now open dlmm.')
    if previous:
        dim(f'Previous handler saved; unregister restores it: {escape(previous)}')
    info('Click 1-click install on a GameBanana Deadlock mod to try it.')
    return 0


def cmd_unregister(args) -> int:
    result = protocol.unregister()
    set_setting(PROTOCOL_PROMPT_SETTING, True)
    ok(f'Unregister: {escape(result)}')
    return 0


def _handle_link(args) -> int:
    link = parse_mod_link(args.url)
    rule('GameBanana 1-click install')
    info(f'Looking up file {link.file_id} of mod {link.item_id}...')
    remote = fetch_remote_file(link)
    find_game(args.game_dir)
    console.print(Panel(
        f'Mod: [bold green]{escape(remote.mod_name)}[/bold green]\n'
        f'File: {escape(remote.filename)} ({format_size(remote.size)})\n'
        f'Page: https://gamebanana.com/mods/{link.item_id}',
        title='Download & install?', border_style='blue',
    ))
    if not confirm('Download and install this mod?', default=True):
        warn('Cancelled.')
        return 0
    path = _download_with_progress(remote, Path(args.downloads))
    ok(f'Saved to {escape(str(path))}')
    return _install_flow(path, remote.mod_name, args, (link.item_id, link.file_id))


def cmd_handle(args) -> int:
    try:
        return _handle_link(args)
    except DlmmError as e:
        fail(escape(str(e)))
        return 1
    finally:
        pause()


COMMANDS = {
    'install': cmd_install,
    'uninstall': cmd_uninstall,
    'enable': cmd_enable,
    'disable': cmd_disable,
    'toggle': cmd_toggle,
    'hero': cmd_hero,
    'violet': cmd_violet,
    'pack': cmd_pack,
    'list': cmd_list,
    'conflicts': cmd_conflicts,
    'merge': cmd_merge,
    'status': cmd_status,
    'rollback': cmd_rollback,
    'patch': cmd_patch,
    'unpatch': cmd_unpatch,
    'register': cmd_register,
    'unregister': cmd_unregister,
    'handle': cmd_handle,
}


# ----------------------------------------------------------------------
# Interactive menu
# ----------------------------------------------------------------------

def _warn_if_unpatched(args) -> None:
    if not manifest.load_mods():
        return
    try:
        game = find_game(args.game_dir)
        state = gameinfo.patch_state(gameinfo.read_gameinfo(game.gameinfo))
    except DlmmError as e:
        warn(escape(str(e)))
        return
    if state == gameinfo.PATCHED:
        return
    if state == gameinfo.INCOMPLETE:
        warn('gameinfo.gi is missing Mod/Write search paths - the game will crash on launch with mods.')
    else:
        warn('gameinfo.gi lost its addons entry (usually a game update) - your mods are inactive.')
    if confirm('Re-apply the patch now?', default=True):
        gameinfo.ensure_patched(game.gameinfo)
        ok('gameinfo.gi patched (backup saved).')


def _remember_prompt_declined() -> None:
    try:
        set_setting(PROTOCOL_PROMPT_SETTING, True)
    except DlmmError as e:
        warn(f'Could not save your answer: {escape(str(e))}')


def _offer_protocol_takeover() -> None:
    """Ask once (Windows, interactive menu only) whether dlmm should handle 1-click links."""
    if sys.platform != 'win32':
        return
    try:
        if get_setting(PROTOCOL_PROMPT_SETTING) is not None:
            return
        command = protocol.read_command()
    except DlmmError as e:
        warn(f'Could not check the 1-click handler: {escape(str(e))}')
        return
    if protocol.is_ours(command):
        return
    if command:
        dim('1-click links currently open another app; it will be backed up and unregister restores it.')
    if not confirm(PROTOCOL_PROMPT, default=True):
        _remember_prompt_declined()
        dim('No problem. You can enable it later with: python deadlock_mm.py register')
        return
    try:
        cmd_register(None)
    except DlmmError as e:
        warn(f'Could not register the 1-click handler: {escape(str(e))}')


def _game_part(args) -> tuple[str, str]:
    try:
        game = find_game(args.game_dir)
        state = gameinfo.patch_state(gameinfo.read_gameinfo(game.gameinfo))
    except DlmmError:
        return 'game not found', 'bold ansiyellow'
    if state == gameinfo.PATCHED:
        return 'game patched ✔', 'ansigreen'
    return 'gameinfo not patched', 'bold ansiyellow'


def _clash_count(mods: list[InstalledMod]) -> int:
    """Characters with more than one enabled exclusive mod."""
    return sum(
        1 for hero in manifest.list_heroes(mods)
        if sum(1 for m in manifest.hero_members(mods, hero) if m.enabled and m.exclusive) > 1
    )


def _handler_part() -> tuple[str, str] | None:
    if sys.platform != 'win32':
        return None
    try:
        ours = protocol.is_ours(protocol.read_command())
    except DlmmError:
        return None
    return ('1-click: dlmm', 'ansigreen') if ours else ('1-click: not dlmm', modtable.DIM)


def _menu_header(args) -> tuple:
    """Status line above the main menu as (text, style) parts; problems are yellow."""
    parts = [_game_part(args)]
    try:
        mods = manifest.load_mods()
    except DlmmError as e:
        return (*parts, (f' · mods unavailable: {e}', 'bold ansiyellow'))
    parts.append((f' · {modtable.summary(mods)}', modtable.DIM))
    clashes = _clash_count(mods)
    if clashes:
        parts.append((f' · {clashes} character clash(es)', 'bold ansiyellow'))
    handler = _handler_part()
    if handler is not None:
        parts.append((f' · {handler[0]}', handler[1]))
    return tuple(parts)


def _menu_args(args) -> argparse.Namespace:
    return argparse.Namespace(
        game_dir=args.game_dir, downloads=args.downloads, archive=None, name=None,
        hero=None, share=False, hero_action=None, mod=None,
        reset_ignored=False, into=None, target=None, all=False, undo=False,
        no_violet_check=False, autocheck=None,
    )


def _run_menu_command(command: str, args) -> None:
    try:
        COMMANDS[command](_menu_args(args))
    except DlmmError as e:
        fail(escape(str(e)))


def interactive(args) -> int:
    console.print(Panel(f'Deadlock Lite Mod Manager [dim]v{__version__}[/dim]', border_style='blue'))
    _offer_protocol_takeover()
    _backfill_heroes()
    _warn_if_unpatched(args)
    items = [PickItem(label, hint, command) for label, command, hint in MENU_ACTIONS]
    items.append(PickItem('Quit', '', None))
    for _ in range(MAX_MENU_ROUNDS):
        choice = pick('What do you want to do?', items, summary=_menu_header(args))
        if choice is None or choice.value is None:
            return 0
        _run_menu_command(choice.value, args)
    return 0


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------

def _add_install_parser(sub) -> None:
    install = sub.add_parser('install', help='Install a mod archive (picker over Downloads if omitted)')
    install.add_argument('archive', nargs='?', help='Path to a .rar/.zip/.7z/.vpk file')
    install.add_argument('--name', help='Display name for the mod (default: archive name)')
    install.add_argument('--hero', help='Character the mod is for (default: detected from its files)')
    install.add_argument('--share', action='store_true',
                         help='Allow staying enabled next to other mods for this character')
    install.add_argument('--into', metavar='MOD', help='Add the files to this existing mod instead')
    install.add_argument('--no-violet-check', dest='no_violet_check', action='store_true',
                         help='Skip the automatic Violet attachment check')


def _add_hero_parser(sub) -> None:
    hero_parser = sub.add_parser('hero', help='Character settings and active mod switcher')
    actions = hero_parser.add_subparsers(dest='hero_action')
    actions.add_parser('list', help='Show mods by character')
    switch = actions.add_parser('switch', help='Switch the active mod for a character')
    switch.add_argument('hero', nargs='?')
    set_parser = actions.add_parser('set', help='Assign a character to a mod')
    set_parser.add_argument('mod')
    set_parser.add_argument('hero', nargs='?', help='Character name, or "auto" / "none"')
    share = actions.add_parser('share', help='Toggle whether a mod may share its character')
    share.add_argument('mod')


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='deadlock_mm',
        description='Lightweight Deadlock mod manager. Run without a command for the interactive menu.',
    )
    parser.add_argument('--version', action='version', version=f'dlmm {__version__}')
    parser.add_argument('--game-dir', help='Deadlock install folder (remembered after first use)')
    parser.add_argument('--downloads', type=Path, default=default_downloads(),
                        help='Folder to scan for mod archives (default: your Downloads)')
    sub = parser.add_subparsers(dest='command')
    _add_install_parser(sub)
    for name, text in (('uninstall', 'Uninstall a mod'), ('enable', 'Enable a mod'), ('disable', 'Disable a mod')):
        named = sub.add_parser(name, help=text)
        named.add_argument('name', nargs='?', help='Mod name (picker if omitted)')
    _add_hero_parser(sub)
    violet_parser = sub.add_parser('violet', help='Fix mods broken by the Violet camera attachment change')
    violet_parser.add_argument('name', nargs='?', help='Mod name (picker if omitted)')
    violet_parser.add_argument('--all', action='store_true', help='Scan all mods immediately')
    violet_parser.add_argument('--undo', action='store_true', help='Restore original files from before the fix')
    violet_parser.add_argument('--autocheck', choices=('on', 'off'),
                               help='Check new installs automatically (default: on)')
    pack_parser = sub.add_parser('pack', help='Combine a multi-part mod into a single VPK')
    pack_parser.add_argument('name', nargs='?', help='Mod name (picker if omitted)')
    pack_parser.add_argument('--undo', action='store_true', help='Unpack back into separate original VPKs')
    merge = sub.add_parser('merge', help='Combine mods into one (e.g. a skin and its voicelines)')
    merge.add_argument('target', nargs='?', help='Mod to keep (picker if omitted)')
    conflicts_parser = sub.add_parser('conflicts', help='Find enabled mods that replace the same files')
    conflicts_parser.add_argument('--reset-ignored', dest='reset_ignored', action='store_true',
                                  help='Forget pairs marked as ignored')
    handle = sub.add_parser('handle', help='Handle a deadlock-mod-manager: 1-click link')
    handle.add_argument('url')
    list_parser = sub.add_parser('list', help='List installed mods (by character, newest first or name)')
    list_parser.add_argument('--sort', choices=('character', 'time', 'name'), default='character',
                             help='character (default), time (newest download first) or name')
    for name, text in SIMPLE_COMMANDS:
        sub.add_parser(name, help=text)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command is None:
            return interactive(args)
        return COMMANDS[args.command](args)
    except DlmmError as e:
        fail(escape(str(e)))
        return 1
    except KeyboardInterrupt:
        warn('Interrupted.')
        return 130
