from pathlib import Path

from PyInstaller.utils.hooks.qt import add_qt6_dependencies


hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
# No WebP UI assets are used; ARM wheels can require an obsolete libwebp ABI.
binaries = [entry for entry in binaries if Path(entry[0]).name != "libqwebp.so"]
