"""Run the pinned Windows TC32 tools natively on Windows, or through Wine elsewhere.

On Linux the tools also need libiconv-2.dll, libintl-8.dll, libgcc_s_dw2-1.dll and
libwinpthread-1.dll from the MSYS2 mingw32 packages next to each executable; see docs/BUILD.md.
Wine's own graphics probing messages are dropped from stderr so the tools' real
diagnostics stay recognizable; the tool's exit status is kept.
"""
import os

_FILTER = ('wine "$@" 2> >(grep -v -e "^pci id for fd" -e "^MESA-" -e "^libEGL" >&2); s=$?; wait; exit $s')


def command(executable):
    if os.name == 'nt':
        return [str(executable)]
    os.environ.setdefault('WINEDEBUG', '-all')
    return ['bash', '-c', _FILTER, 'tc32', str(executable)]
