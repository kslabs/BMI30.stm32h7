"""Update registration hooks without replacing a site's USB or disk migration implementation."""
import argparse
import os
from pathlib import Path
import tempfile


def replace_once(source, old, new):
    if source.count(old) == 1:
        return source.replace(old, new)
    if source.count(new) == 1:
        return source
    raise ValueError("Unsupported or ambiguous BMI30 registration hook")


def render_adopter(source: bytes) -> bytes:
    # Both the original public portal and AlwaysHotspot ship this adopter.
    # USB still excludes donor credentials, and the boot preparer can repair an
    # already-masked copy even when its older adopter is invoked by a rollback.
    source = replace_once(source,
        b"    agent_verified=own_identity(root,actual);own_host=root/'home/techaid/Documents/host'\n",
        b"    # personalize() already verified the settings snapshot and its CM5 serial.\n"
        b"    try:agent_verified=own_identity(root,actual)\n"
        b"    except (Refused, ValueError):agent_verified=False\n"
        b"    own_host=root/'home/techaid/Documents/host'\n")
    source = replace_once(source,
        b"    if agent_verified:unmask('bmi30-agent')\n    else:mask('bmi30-agent')\n",
        b"    unmask('bmi30-agent')  # Hub enrollment is independent of imported credentials.\n")
    source = replace_once(source, b"        unmask('bmi30-core');mask('bmi30-agent')\n",
                          b"        unmask('bmi30-core');unmask('bmi30-agent')\n")
    compile(source, "usb_recovery_adopt.py", "exec")
    return source


def render_migration(source: bytes) -> bytes:
    fn = b"prepare_target_bmi30_agent_boot() {\n"
    if source.count(fn) != 1:
        raise ValueError("Unsupported BMI30 disk migration")
    start = source.index(fn) + len(fn)
    end = source.index(b"\n}", start)
    head, body, tail = source[:start], source[start:end], source[end:]
    anchor = b'    backup_dir="$TARGET_ROOT_MNT/var/backups/bmi30-agent"'
    command = b'    /usr/bin/python3 -I /usr/local/lib/bmi30-inventory/enrollment.py --target-emmc "$TARGET_ROOT_MNT"\n'
    if body.count(anchor) != 1 or b'[[ "$TARGET_ROLE" == "internal" ]] || return 0' not in body[:body.index(anchor)]:
        raise ValueError("Unexpected eMMC agent setup")
    if command in body:
        if body.count(command) != 1 or command + anchor not in body:
            raise ValueError("Unexpected existing eMMC enrollment hook")
        return source
    return head + body.replace(anchor, command + anchor) + tail


def patch_file(path, renderer):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular file: {path}")
    original = path.read_bytes()
    updated = renderer(original)
    if updated == original:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_bytes(updated)
        st = path.stat()
        os.chown(tmp, st.st_uid, st.st_gid)
        tmp.chmod(st.st_mode & 0o7777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migration", type=Path)
    parser.add_argument("--adopter", type=Path)
    args = parser.parse_args()
    if args.migration:
        patch_file(args.migration, render_migration)
    if args.adopter:
        patch_file(args.adopter, render_adopter)
