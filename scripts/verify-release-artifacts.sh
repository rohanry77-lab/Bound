#!/bin/sh
# Verify release/local archives: SHA-256 + contents + ELF/PE machine vs filename architecture.
# Usage: scripts/verify-release-artifacts.sh <artifact> [...]
# Exit 1 if any file is missing, any expected executable is absent, or any machine mismatches
# the architecture claimed in the filename. This would have caught the previously mislabelled
# "x86_64" tarball that actually contains AArch64 binaries.
set -u
fail=0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

elf_machine() { # file -> decimal e_machine (62=x86_64, 183=aarch64), or empty
    [ -f "$1" ] || return 0
    b=$(od -An -tu2 -j 18 -N 2 "$1" 2>/dev/null | tr -d ' ')
    [ "$b" = "62" ] || [ "$b" = "183" ] && printf '%s' "$b"
}
expected_machine() { # filename -> 62|183|8664(win64 PE) or empty
    case "$(basename "$1")" in
        *x86_64*) printf '62' ;;
        *aarch64*|*arm64*) printf '183' ;;
        *win64*) printf '8664' ;;
        *) printf '' ;;
    esac
}
check_file() { # binary path, artifact name
    exp=$(expected_machine "$2")
    [ -n "$exp" ] || { echo "  SKIP (no arch in filename): $1"; return 0; }
    if [ "$exp" = "8664" ]; then
        got=$(python3 - "$1" <<'PY' 2>/dev/null
import struct, sys
d = open(sys.argv[1], "rb").read(4096)
if d[:2] != b"MZ" or len(d) < 0x40: raise SystemExit
off = struct.unpack_from("<I", d, 0x3C)[0]
print(struct.unpack_from("<H", d, off + 4)[0])
PY
)
        want=34204  # 0x8664 PE x86-64 machine
    else
        got=$(elf_machine "$1"); want=$exp
    fi
    if [ "$got" = "$want" ]; then
        echo "  OK   $1 (machine $got)"
    else
        echo "  FAIL $1 (machine '${got:-none}' != expected $want for $2)"; fail=1
    fi
}

for f in "$@"; do
    echo "== $f"
    [ -f "$f" ] || { echo "  MISSING"; fail=1; continue; }
    sha256sum "$f"
    exp=$(expected_machine "$f")
    [ -n "$exp" ] || echo "  WARN filename claims no known architecture"
    rm -rf "$tmp/x"; mkdir -p "$tmp/x"
    case "$f" in
        *.tar.gz|*.tgz) tar -xzf "$f" -C "$tmp/x" 2>/dev/null || { echo "  FAIL cannot untar"; fail=1; continue; } ;;
        *.zip)          python3 -m zipfile -e "$f" "$tmp/x" 2>/dev/null || { echo "  FAIL cannot unzip"; fail=1; continue; } ;;
        *) echo "  SKIP unsupported archive type"; continue ;;
    esac
    found=0
    for b in $(find "$tmp/x" -type f \( -name "boundd" -o -name "bound-cli" -o -name "bound-explorer" -o -name "bound-seeder" -o -name "bound-qt" -o -name "bound-qt.exe" -o -name "boundd.exe" -o -name "bound-cli.exe" -o -name "bound-explorer.exe" -o -name "bound-seeder.exe" \) 2>/dev/null); do
        found=1; check_file "$b" "$f"
    done
    [ "$found" = 1 ] || { echo "  FAIL no BOUND executables found in archive"; fail=1; }
done
[ "$fail" = 0 ] && echo "RESULT: PASS" || echo "RESULT: FAIL"
exit "$fail"
