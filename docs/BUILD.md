# Rebuild and verify

Most owners only need [Prepare.ps1](../Prepare.ps1). It reconstructs the release image offline from your exact stock application plus the checked-in patch recipe. Once the owner's verified backup is at `private/controller-original.bin`, prepare and test the package without a connected device:

```powershell
.\Prepare.ps1 -FromBackup
```

This builds the Windows tools, runs the writer's simulated install and recovery checks, generates the image and verifies its hash. The expected application SHA-256 is published in [INSTALL.md](INSTALL.md).

## Compile the embedded source

The firmware uses the Telink TC32 instruction set. The following commands run on Windows with Python 3.10+, the .NET 9 SDK, and a native C99 compiler such as Clang available on PATH. A private stock 301B v1.09 dump from the intended unit belongs in `private/controller-original.bin`.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r tools/requirements.txt
.\.venv\Scripts\python.exe tools/bootstrap_tc32.py
.\.venv\Scripts\python.exe tools/build.py
.\.venv\Scripts\python.exe tools/tc32_workbench.py
.\.venv\Scripts\python.exe tools/link_firmware.py
.\.venv\Scripts\python.exe tools/package_firmware.py
Get-FileHash build/release/switch22c-301b-v109-full.bin
```

### Linux

The same pinned Windows tools run under Wine. `tools/tc32_exec.py` adds `wine` automatically on non-Windows hosts and drops Wine's graphics warnings from stderr. Wine also needs four 32-bit runtime DLLs that the pinned archive does not contain: `libiconv-2.dll`, `libintl-8.dll`, `libgcc_s_dw2-1.dll` and `libwinpthread-1.dll` from the MSYS2 `mingw32` packages `mingw-w64-i686-libiconv`, `-gettext-runtime`, `-libgcc` and `-libwinpthread` (repo.msys2.org/mingw/mingw32). Copy them into `private/tc32/bin`, `private/tc32/libexec/gcc/tc32-elf/4.5.1-tc32-1.3` and `private/tc32/tc32-elf/bin`. With them, the upstream sources reproduce release `571b2b02` byte for byte.

```sh
python3 -m venv .venv && .venv/bin/pip install -r tools/requirements.txt
python3 tools/bootstrap_tc32.py
.venv/bin/python tools/build.py && .venv/bin/python tools/tc32_workbench.py
.venv/bin/python tools/link_firmware.py && .venv/bin/python tools/package_firmware.py
python3 tools/test_linux_flash.py private/controller-original.bin firmware/full-301b-v1.json
python3 tools/linux_flash.py build private/controller-original.bin firmware/full-301b-v1.json build/image.bin
```

`tools/linux_flash.py` (`identify`, `recovery-check`, `plan`, `install`, `restore`, `verify-image`) needs read/write access to the controller's `/dev/hidraw*` nodes. To upgrade a controller running an earlier build, pass that build's recipe with `--previous-recipe`.

The bootstrapper downloads the compiler at a pinned revision and verifies each selected tool. Native tests exercise protocol, pairing, bond storage, feature negotiation, ATT, input conversion, rumble and the target loop. The linker verifies hook locations and stock bytes. Packaging audits RAM and reviewed stack paths, produces the full application under `build/release`, and regenerates the patch recipe. Compare the final application hash to the published release. Debug ELF and audit file hashes can depend on the build path.

The release uses application flash `0x6000..0x1dfff`. Its code extension starts at `0x19000` and its pairing journal uses `0x3d000..0x3efff`. See the [stock integration notes](STOCK_ABI.md) for the target bindings. Rebuild the .NET writer after changing a recipe because it embeds the recipe in the executable.
