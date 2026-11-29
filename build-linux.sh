#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
bundle=${1:?"Usage: sh build-linux.sh /absolute/path/to/native-bundle"}
for component in engine licenses sources tools bundle.json; do
    test -e "$bundle/$component" || { printf '%s\n' "Missing bundle component: $component" >&2; exit 1; }
done
python3 -m PyInstaller --noconfirm --onefile --windowed --name USBOSStudio \
    --additional-hooks-dir hooks \
    --add-data "$bundle/engine:engine" --add-data "$bundle/licenses:licenses" \
    --add-data "$bundle/tools:tools" \
    --add-data "$bundle/sources:sources" --add-data "$bundle/bundle.json:." \
    --add-data "README.md:." --add-data "THIRD-PARTY-NOTICES.txt:." --add-data "LICENSE:." \
    --add-data "docs:docs" launcher.py
printf '%s\n' "Created dist/USBOSStudio with embedded native engine and x64/ARM64 firmware."
