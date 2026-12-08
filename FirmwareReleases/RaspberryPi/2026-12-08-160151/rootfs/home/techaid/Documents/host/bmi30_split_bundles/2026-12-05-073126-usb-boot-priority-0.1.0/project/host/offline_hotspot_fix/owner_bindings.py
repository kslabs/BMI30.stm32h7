"""Conservative systemd bind-list parser and explicit replacement renderer.

No path expansion or filesystem/service operation occurs here. Unrepresentable
custom syntax is refused so an installer cannot silently drop foreign mounts.
"""
from dataclasses import dataclass
import posixpath
import re


MAX_BYTES = 1048576
MAX_BINDINGS = 512
PATH = re.compile(r'/[A-Za-z0-9_./@=+,-]*\Z')


@dataclass(frozen=True)
class Binding:
    source: str
    destination: str
    readonly: bool = True
    recursive: bool = True
    ignore_missing: bool = False


def _path(value):
    if (not isinstance(value, str) or not PATH.fullmatch(value) or len(value) > 4096
            or posixpath.normpath(value) != value or value.startswith('//')):
        raise ValueError('Unrepresentable systemd bind path')
    return value


def _checked(binding):
    if not isinstance(binding, Binding):
        raise ValueError('Invalid systemd binding')
    _path(binding.source); _path(binding.destination)
    if any(type(value) is not bool for value in (binding.readonly, binding.recursive, binding.ignore_missing)):
        raise ValueError('Invalid systemd binding flags')
    return binding


def parse_property(value: str, *, readonly: bool, native: bool = False):
    """Parse one literal property or unit assignment, without expansion.

    Unit syntax defaults to recursive. Native systemctl output emits ``rbind``
    only when recursive is true, so a missing mode there means non-recursive.
    """
    if (not isinstance(value, str) or type(readonly) is not bool
            or type(native) is not bool
            or len(value.encode()) > MAX_BYTES or any(char in value for char in '\x00\r\n\\\"\'%$')):
        raise ValueError('Unrepresentable systemd bind value')
    result = []
    for token in value.split():
        fields = token.split(':')
        if not 1 <= len(fields) <= 3:
            raise ValueError('Unrepresentable systemd bind definition')
        source = fields[0]
        ignore = source.startswith('-')
        source = source[1:] if ignore else source
        destination = fields[1] if len(fields) >= 2 else source
        mode = fields[2] if len(fields) == 3 else ('norbind' if native else 'rbind')
        if mode not in ('rbind', 'norbind'):
            raise ValueError('Unrepresentable systemd bind mode')
        result.append(_checked(Binding(source, destination, readonly, mode == 'rbind', ignore)))
        if len(result) > MAX_BINDINGS:
            raise ValueError('Systemd bind list exceeds limit')
    return tuple(result)


def normalize(bindings):
    """Return a semantic map, refusing ambiguous duplicate destinations.

    Systemd discards duplicate destinations rather than treating a later bind
    as an override. Identical repetitions are harmless; conflicting foreign
    repetitions need the caller's explicit review, not a guessed precedence.
    """
    result = {}
    for binding in bindings:
        binding = _checked(binding)
        previous = result.get(binding.destination)
        if previous is not None and previous != binding:
            raise ValueError('Ambiguous duplicate systemd bind destination')
        result[binding.destination] = binding
        if len(result) > MAX_BINDINGS:
            raise ValueError('Systemd bind list exceeds limit')
    return tuple(result[key] for key in sorted(result))


def _logical_lines(text):
    pending = ''
    continued = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith(('#', ';')):
            continue
        line = pending + raw
        if line.endswith('\\'):
            pending = line[:-1] + ' '
            continued = True
            continue
        yield line, continued
        pending = ''; continued = False
    if pending:
        raise ValueError('Unterminated systemd unit continuation')


def effective(documents):
    """Read an already precedence-ordered fragment and complete drop-in list."""
    bindings = []
    for document in documents:
        if not isinstance(document, bytes) or len(document) > MAX_BYTES or b'\x00' in document:
            raise ValueError('Invalid systemd unit document')
        text = document.decode('utf-8-sig')
        section = ''
        for line, continued in _logical_lines(text):
            line = line.strip()
            if line.startswith('['):
                if not re.fullmatch(r'\[[A-Za-z][A-Za-z0-9]*\]', line):
                    raise ValueError('Unrepresentable systemd unit section')
                section = line[1:-1]
                continue
            if section != 'Service' or '=' not in line:
                continue
            key, value = (part.strip() for part in line.split('=', 1))
            if key not in ('BindPaths', 'BindReadOnlyPaths'):
                continue
            if continued:
                raise ValueError('Unrepresentable continued systemd bind assignment')
            if not value:
                bindings.clear()  # Either empty assignment resets both lists.
            else:
                bindings.extend(parse_property(value, readonly=key == 'BindReadOnlyPaths'))
    return normalize(bindings)


def render(prior, replacements):
    """Reset both lists, retain every prior mount, replace explicit destinations.

    The caller owns authorization of replacement destinations/source parents.
    New mappings are read-only recursive mounts; no foreign mount is removed.
    """
    values = {binding.destination: binding for binding in normalize(prior)}
    if not isinstance(replacements, dict):
        raise ValueError('Invalid systemd replacement map')
    for destination, source in replacements.items():
        values[_path(destination)] = _checked(Binding(_path(source), destination))
    desired = normalize(values.values())
    lines = ['[Service]', 'BindReadOnlyPaths=']
    for binding in desired:
        key = 'BindReadOnlyPaths' if binding.readonly else 'BindPaths'
        source = ('-' if binding.ignore_missing else '') + binding.source
        lines.append(key + '=' + source + ':' + binding.destination + ':' + ('rbind' if binding.recursive else 'norbind'))
    result = ('\n'.join(lines) + '\n').encode()
    if effective([result]) != desired:
        raise ValueError('Rendered systemd bind list differs')
    return result
