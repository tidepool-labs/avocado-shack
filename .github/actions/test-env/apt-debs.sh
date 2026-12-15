#!/usr/bin/env bash
# Keep the package files a GitHub-hosted job downloads from the Ubuntu mirror, and hand them to apt in later jobs.
#
# Why: every hosted job here downloads the same files again: Chromium's system libraries (`playwright
# install-deps`, 36.3 MB) and, in the test jobs, Tesseract (8.6 MB). On 2026-12-14 the mirror served them as
# slowly as 48 kB/s: eight jobs spent 99 to 936 s in these two downloads, and three runs of 60 ended 6 to 16
# minutes later for it. apt does not download a file that already lies in its archive folder under the name
# and size its package index expects, so a job that starts with those files asks the mirror for the index only.
#
# What apt still decides: which packages and versions to install, from its own signed index. A handed-over
# file whose name or size is not the one apt wants is not used, and apt downloads that package as before.
# What apt does not do: check the content of a file it finds there (hosted probe, run 49451014009: one changed
# byte went through to dpkg, which then failed). So `keep` writes a SHA256SUMS list beside the files and `offer`
# hands over only files that still match it. That catches a damaged cache, not a forged one: the files are
# trusted as far as the cache, which only the save step of the check workflow writes, on main only.
#
# usage: apt-debs.sh offer <folder> [<apt archive folder>]
#          copy the *.deb files of <folder> into the archive folder (default /var/cache/apt/archives; run with
#          sudo for that one). Copied: regular files with a package file name whose checksum is the one in
#          <folder>/SHA256SUMS. Anything else is named and skipped, and a file apt already has is left alone.
#          No <folder>: nothing to do, apt downloads as before. Writes the list it handed over to
#          <folder>.offered, and <folder>.damaged when a checksum did not match.
#        apt-debs.sh keep <folder> [<apt archive folder>]
#          make the *.deb files of <folder> the archive folder's, write <folder>/SHA256SUMS, and print two lines
#          for $GITHUB_OUTPUT: key=<sha256 of the name and size list> and changed=true|false (false: this is
#          the list that was handed over, or it is empty, so there is nothing to save). After a checksum
#          mismatch the key also carries the run id, so a clean copy is saved beside the damaged one and is
#          the newer of the two.
set -euo pipefail
mode="${1:-}"
folder="${2:-}"
archives="${3:-/var/cache/apt/archives}"
if [ -z "$folder" ] || { [ "$mode" != offer ] && [ "$mode" != keep ]; }; then
  echo "usage: apt-debs.sh offer|keep <folder> [<apt archive folder>]" >&2
  exit 2
fi

# "name size" of every package file in a folder, sorted: what apt compares, and what the cache key is made of.
list() {
  local file name
  shopt -s nullglob
  for file in "$1"/*.deb; do
    name="${file##*/}"
    if [ -L "$file" ] || [ ! -f "$file" ] || [[ ! "$name" =~ ^[A-Za-z0-9][A-Za-z0-9.+_%~-]*\.deb$ ]]; then
      echo "skipped $name (not a plain package file)" >&2
      continue
    fi
    printf '%s %s\n' "$name" "$(stat -c %s -- "$file")"
  done | LC_ALL=C sort
}

if [ "$mode" = offer ]; then
  : > "$folder.offered"
  rm -f -- "$folder.damaged"
  if [ ! -d "$folder" ]; then
    echo "no restored package files; apt downloads as before"
    exit 0
  fi
  declare -A saved=()
  if [ -f "$folder/SHA256SUMS" ] && [ ! -L "$folder/SHA256SUMS" ]; then
    while read -r sum name; do
      if [[ "$sum" =~ ^[0-9a-f]{64}$ ]] && [ -n "$name" ]; then saved["$name"]="$sum"; fi
    done < "$folder/SHA256SUMS"
  fi
  mkdir -p "$archives"
  offered=0
  while read -r name size; do
    if [ -e "$archives/$name" ] || [ -L "$archives/$name" ]; then
      echo "left alone $name (apt already has it)"
    elif [ "$(sha256sum -- "$folder/$name" | cut -d' ' -f1)" != "${saved[$name]:-none}" ]; then
      echo "skipped $name (its checksum is not the one saved with it)" >&2
      : > "$folder.damaged"
    else
      cp --no-dereference -- "$folder/$name" "$archives/$name"
      chmod 0644 "$archives/$name"
      printf '%s %s\n' "$name" "$size" >> "$folder.offered"
      offered=$((offered + 1))
    fi
  done < <(list "$folder")
  echo "offered $offered package file(s) to apt in $archives"
  exit 0
fi

mkdir -p "$folder"
if [ "$(realpath -- "$folder")" = "$(realpath -m -- "$archives")" ]; then
  echo "apt-debs.sh keep: <folder> is the apt archive folder itself" >&2
  exit 2
fi
shopt -s nullglob
for old in "$folder"/*.deb "$folder/SHA256SUMS"; do
  if [ -L "$old" ] || [ -f "$old" ]; then rm -f -- "$old"; fi
done
kept="$(list "$archives")"
: > "$folder/SHA256SUMS"
while read -r name size; do
  [ -n "$name" ] || continue
  cp --no-dereference -- "$archives/$name" "$folder/$name"
  (cd -- "$folder" && sha256sum -- "$name") >> "$folder/SHA256SUMS"
done <<<"$kept"
before=""
[ -f "$folder.offered" ] && before="$(LC_ALL=C sort "$folder.offered")"
key="$(printf '%s' "${kept:+$kept$'\n'}" | sha256sum | cut -d' ' -f1)"
if [ -e "$folder.damaged" ]; then key="$key-${GITHUB_RUN_ID:-0}-${GITHUB_RUN_ATTEMPT:-0}"; fi
echo "key=$key"
if [ -n "$kept" ] && [ "$kept" != "$before" ]; then echo "changed=true"; else echo "changed=false"; fi
echo "kept $(grep -c . <<<"$kept" || true) package file(s) from $archives" >&2
