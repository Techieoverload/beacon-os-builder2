#!/bin/bash
# Replace user-visible "Armbian" text with "Beacon OS" in display-only files.
# Safety: each file is syntax-checked after editing and reverted if the edit broke it.
# Internal names (armbian-install, armbian-release, apt sources, package names) are NOT touched.
ROOT="${REBRAND_ROOT:-}"
FILES="
/etc/profile.d/armbian-check-first-login.sh
/usr/lib/armbian/armbian-firstlogin
/usr/lib/armbian/armbian-check-first-login.sh
/usr/lib/armbian/armbian-resize-filesystem
"
rebrand_file() {
  local f="$ROOT$1"
  [ -f "$f" ] || return 0
  grep -q 'Armbian' "$f" || return 0
  cp -p "$f" "$f.beacon-orig"
  # Only standalone display text: skip assignments (X=Armbian), identifiers, paths, and lines that test/compare.
  perl -pi -e 'next if /(==|!=|=~|\bgrep\b|\bcase\b|\[\[)/; s/(?<![=\w\/.-])Armbian(?![\w\/-])/Beacon OS/g' "$f"
  if ! bash -n "$f" 2>/dev/null; then
    mv "$f.beacon-orig" "$f"
    echo "rebrand: reverted $1 (edit broke its syntax)"
    return 0
  fi
  rm -f "$f.beacon-orig"
  echo "rebrand: updated $1"
}
for f in $FILES; do rebrand_file "$f"; done
