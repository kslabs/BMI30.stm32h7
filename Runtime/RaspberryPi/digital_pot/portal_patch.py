"""Add digital potentiometer controls to the current split-language device portal."""
import ast
import gzip
import hashlib
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
ACTIVE = "home/techaid/Documents/host/bmi30_active_runtime/project/hotspot_info_server.py"
STANDALONE = "usr/local/bin/bmi30-hotspot-info-server.py"
LANGUAGES = "en uk es de cs ja fr pt zh-Hans it ru".split()


def read(name):
    return (HERE / name).read_text(encoding="utf-8")


def once(text, key, replace):
    if text.count(key) != 1:
        raise ValueError(f"Unrecognized portal source near {key[:70]!r}")
    return text.replace(key, replace, 1)


def translate_catalogs(source, rows=None, *, remove=()):
    if rows is None:
        rows = [line.split("|") for line in read("portal_text.tsv").splitlines()]
    if any(len(row) != len(LANGUAGES) for row in rows):
        raise ValueError("Incomplete portal language row")
    files_line = re.search(r"^LANGUAGE_FILES = ([^\n]+)$", source, re.M)
    old_files = ast.literal_eval(files_line[1])
    files = {}
    renamed = {}

    def store(body, extension):
        name = "i18n-" + hashlib.sha256(body).hexdigest() + "." + extension
        files[name] = gzip.compress(body, compresslevel=7, mtime=0)
        return name

    for loader_name, packed in old_files.items():
        if not loader_name.endswith(".js"):
            continue
        script = gzip.decompress(packed).decode()
        names = re.search(r"^  const languageFiles = (.*);$", script, re.M)
        manifest = json.loads(names[1])
        if set(manifest) != set(LANGUAGES[1:]):
            raise ValueError("Unexpected portal language inventory")
        for index, code in enumerate(LANGUAGES[1:], 1):
            old_name = manifest[code]
            if old_name not in renamed:
                catalog = json.loads(gzip.decompress(old_files[old_name]))
                for key in remove:
                    catalog.pop(key, None)
                for values in rows:
                    catalog[values[0]] = values[index]
                body = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
                renamed[old_name] = store(body, "json")
            manifest[code] = renamed[old_name]
        script = once(script, names[1], json.dumps(manifest, separators=(",", ":"), sort_keys=True))
        renamed[loader_name] = store(script.encode(), "js")
    if set(renamed) != set(old_files):
        raise ValueError("Found an unreferenced language asset")
    source = once(source, files_line[0], "LANGUAGE_FILES = " + repr(files))
    for old_name, new_name in renamed.items():
        if old_name.endswith(".js"):
            source = source.replace("/portal-assets/" + old_name, "/portal-assets/" + new_name)
    return source


def patch(source):
    rows = []
    for channel, label in ((1, "Upper channel (ADC1)"), (0, "Lower channel (ADC2)")):
        rows.append(read("portal_channel.html").rstrip().replace("WIPER", str(channel)).replace("CHANNEL_LABEL", label))
    section = read("portal_section.html").replace("                <!--CHANNEL_ROWS-->", "\n".join(rows))
    marker = '            <div class="operation-sound" data-sound-form>'
    source = once(source, marker, section + marker)
    for marker, file in (("    .sound-volume{{", "portal_style.css"),
                         ("    var txPhaseForm = document.querySelector(", "portal_control.js")):
        escaped = read(file).replace("{", "{{").replace("}", "}}")
        source = once(source, marker, escaped + marker)
    marker = "def bmi30_usb_origin_allowed(handler):"
    source = once(source, marker, read("portal_endpoint.py").split("\n", 1)[1].strip() + "\n\n\n" + marker)
    for marker, call in (('        if path == "/api/portal-country":', "portal_digital_pot(self, send_body=send_body)"),
                         ('        if path == "/api/sound-config":', "portal_digital_pot(self, write=True)")):
        source = once(source, marker, '        if path == "/api/digital-pot":\n            ' + call + "\n            return\n" + marker)
    return translate_catalogs(source)


def apply(files):
    """Patch the versioned operator portal selected by the systemd runtime drop-ins."""
    fallback, _ = files[STANDALONE]
    if hashlib.sha256(fallback).hexdigest() != "ce0bbe55a4ed9b8dab03b6f007d2594ec0a70ff07aad225fc29ee22832370b2e":
        raise ValueError("Unrecognized legacy fallback portal")
    raw, mode = files[ACTIVE]
    updated = patch(raw.decode("utf-8"))
    compile(updated, ACTIVE, "exec")
    files[ACTIVE] = (updated.encode(), mode)
    return files
