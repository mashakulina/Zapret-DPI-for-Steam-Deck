"""Manage hosts records and the saved service selection."""

import json
import os
from pathlib import Path
import tempfile

HEADER = '# Разблокировка сервисов (добавлено Zapret_DPI_Manager)'
END = '# Конец разблокировки сервисов (Zapret_DPI_Manager)'


def selection_path():
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return config / 'Zapret_DPI_Manager' / 'hosts-profiles.json'


def load_selection(path, *, previously_grouped=()):
    try:
        content = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    if not isinstance(content, dict):
        raise ValueError('Некорректный файл выбора сервисов.')
    version = content.get('version')
    if version == 3 and isinstance(content.get('selected'), list):
        names = content['selected']
    elif version == 2 and isinstance(content.get('choices'), dict):
        names = content['choices']
    elif version is None and all(isinstance(value, str) for value in content.values()):
        names = content
    else:
        raise ValueError('Некорректный файл выбора сервисов.')
    if not all(isinstance(name, str) for name in names):
        raise ValueError('Некорректный файл выбора сервисов.')
    selected = set(names)
    if version is None and 'Другое' in selected:
        selected.update(previously_grouped)
    return selected


def stage_selection(path, choices):
    """Prepare a state file beside its destination for an atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        try:
            json.dump({'version': 3, 'selected': sorted(choices)}, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            Path(handle.name).unlink(missing_ok=True)
            raise
        return Path(handle.name)


def hosts_domains(text):
    domains = set()
    for line in text.splitlines():
        fields = line.split('#', 1)[0].split()
        domains.update(domain.lower().rstrip('.') for domain in fields[1:])
    return domains


def render_hosts(text, managed_domains, selected_entries, *, retired_domains=()):
    managed = {domain.lower().rstrip('.') for domain in managed_domains}
    retired = {domain.lower().rstrip('.') for domain in retired_domains}
    inside_managed = False
    lines = []
    for line in text.splitlines(keepends=True):
        if line.strip() == HEADER:
            inside_managed = True
            continue
        if line.strip() == END:
            inside_managed = False
            continue
        record, sep, comment = line.partition('#')
        fields = record.split()
        if len(fields) >= 2:
            blocked = managed | retired if inside_managed else managed
            aliases = [alias for alias in fields[1:] if alias.lower().rstrip('.') not in blocked]
            if len(aliases) != len(fields) - 1:
                if aliases:
                    line = fields[0] + ' ' + ' '.join(aliases)
                    if sep:
                        line += ' #' + comment.rstrip('\r\n')
                    line += '\n'
                elif sep:
                    line = '#' + comment.rstrip('\r\n') + '\n'
                else:
                    continue
        lines.append(line)
    result = ''.join(lines)
    entries = sorted(set(selected_entries))
    if entries:
        result = result.rstrip('\n') + '\n\n' + HEADER + '\n'
        result += '\n'.join(entries) + '\n' + END + '\n'
    return result
