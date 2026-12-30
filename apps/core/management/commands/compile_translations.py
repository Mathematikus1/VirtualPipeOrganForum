"""Pure-Python GNU gettext .po -> .mo compiler (supports singular & plural forms)."""
from __future__ import annotations

import array
import struct
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.core.management.commands.extract_translations import parse_po


def compile_po_to_mo(po_path: Path, mo_path: Path) -> int:
    """Compile a GNU .po catalog into binary GNU .mo format readable by Python/Django gettext."""
    singulars, plurals = parse_po(po_path)
    catalog: dict[bytes, bytes] = {}

    for msgid, msgstr in singulars.items():
        if msgid == "" or msgstr != "":
            catalog[msgid.encode("utf-8")] = msgstr.encode("utf-8")

    for (s_id, p_id), forms in plurals.items():
        if any(v for v in forms.values()):
            max_idx = max(forms.keys())
            packed_vals = b"\x00".join(
                (forms.get(i, "") or forms.get(0, "")).encode("utf-8")
                for i in range(max_idx + 1)
            )
            key = s_id.encode("utf-8") + b"\x00" + p_id.encode("utf-8")
            catalog[key] = packed_vals

    keys = sorted(catalog.keys())
    offsets: list[tuple[int, int, int, int]] = []
    ids_blob = b""
    strs_blob = b""

    for k in keys:
        v = catalog[k]
        offsets.append((len(ids_blob), len(k), len(strs_blob), len(v)))
        ids_blob += k + b"\x00"
        strs_blob += v + b"\x00"

    keystart = 7 * 4 + 16 * len(keys)
    valuestart = keystart + len(ids_blob)

    koffsets: list[int] = []
    voffsets: list[int] = []
    for o1, l1, o2, l2 in offsets:
        koffsets += [l1, o1 + keystart]
        voffsets += [l2, o2 + valuestart]

    output = struct.pack(
        "Iiiiiii",
        0x950412DE,
        0,
        len(keys),
        7 * 4,
        7 * 4 + len(keys) * 8,
        0,
        0,
    )
    output += array.array("i", koffsets).tobytes()
    output += array.array("i", voffsets).tobytes()
    output += ids_blob
    output += strs_blob

    mo_path.parent.mkdir(parents=True, exist_ok=True)
    mo_path.write_bytes(output)
    return max(0, len(keys) - (1 if b"" in catalog else 0))


class Command(BaseCommand):
    help = "Compile all locale/*/LC_MESSAGES/django.po files into binary django.mo files."

    def handle(self, *args, **options):
        locale_dir = Path(settings.BASE_DIR) / "locale"
        if not locale_dir.exists():
            self.stdout.write("No locale/ directory found.")
            return

        compiled = 0
        for po_path in sorted(locale_dir.glob("*/LC_MESSAGES/django.po")):
            mo_path = po_path.with_suffix(".mo")
            count = compile_po_to_mo(po_path, mo_path)
            compiled += 1
            self.stdout.write(
                f"Compiled {po_path.relative_to(settings.BASE_DIR)} -> {mo_path.name} ({count} entries)"
            )

        self.stdout.write(self.style.SUCCESS(f"Compiled {compiled} language catalog(s)."))
