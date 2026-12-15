#!/usr/bin/env bash
# Keep the package files a GitHub-hosted job downloads from the Ubuntu mirror, and hand them to apt in later jobs.
#
# Why: every hosted job here downloads the same files again: Chromium's system libraries (`playwright
# install-deps`, 31 files, 36 MB) and, in the test jobs, Tesseract. On 2026-12-14 the mirror stalled on single
# files for up to 202 s: four shard jobs spent 610 to 781 s in set-up, and three of 60 runs ended 6 to 15
# minutes later for it. apt does not download a file that already lies in its archive folder under the name
# and size its package index expects, so a job that starts with those files asks the mirror for the index only.
#
# What apt still decides: which packages and versions to install, from its own signed index. A restored file
# whose name or size is not the one apt wants is not used, and apt downloads that package as before. apt takes a
# file of the right name and size as it is, so the files are trusted as far as the cache they come from: only
# the save step of the check workflow writes it, and that step runs on pushes to main only.
#
# usage: apt-debs.sh offer <folder> [<apt archive folder>]
#          copy the *.deb files of <folder> into the archive folder (default /var/cache/apt/archives; run with
#          sudo for that one). A file apt already has is left alone. Only regular files with a package file
#          name are copied; anything else in <folder> is named and skipped. No <folder>, or none in it: nothing
#          to do, apt downloads as before. Writes the list it offered to <folder>.offered.
#        apt-debs.sh keep <folder> [<apt archive folder>]
#          make <folder> hold exactly the archive folder's *.deb files and print two lines for $GITHUB_OUTPUT:
#          key=<sha256 of the name and size list> and changed=true|false (false: the same list was offered,
#          so there is nothing new to save).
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
  if [ ! -d "$folder" ]; then
    echo "no restored package files; apt downloads as before"
    exit 0
  fi
  mkdir -p "$archives"
  offered=0
  while read -r name size; do
    if [ -e "$archives/$name" ] || [ -L "$archives/$name" ]; then
      echo "left alone $name (apt already has it)"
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
for old in "$folder"/*.deb; do
  if [ -L "$old" ] || [ -f "$old" ]; then rm -f -- "$old"; fi
done
kept="$(list "$archives")"
while read -r name size; do
  [ -n "$name" ] || continue
  cp --no-dereference -- "$archives/$name" "$folder/$name"
done <<<"$kept"
before=""
[ -f "$folder.offered" ] && before="$(LC_ALL=C sort "$folder.offered")"
echo "key=$(printf '%s\n' "$kept" | sha256sum | cut -d' ' -f1)"
if [ -n "$kept" ] && [ "$kept" != "$before" ]; then echo "changed=true"; else echo "changed=false"; fi
echo "kept $(grep -c . <<<"$kept" || true) package file(s) from $archives" >&2
