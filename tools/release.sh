#!/bin/sh
# Prepares a GitHub release of the add-on with everything the Bingebase Kodi
# repository (https://bingebase.com/kodi/) serves, as a DRAFT. Nothing is
# public until the draft is published (the last line printed says how).
#
#   tools/release.sh 1.1.1
#
# Needs: the tag v<version> pushed to GitHub, and the gh CLI signed in.
# bingebase.com/kodi/ redirects to these assets by name, so the names here are
# a contract with the web app (KodiRepositoryController there).
set -eu

VERSION="${1:?usage: tools/release.sh <version>}"
TAG="v$VERSION"
REPO="Bingebase/script.bingebase"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$(mktemp -d)"
ASSETS="$(mktemp -d)"

git -C "$ROOT" rev-parse -q --verify "refs/tags/$TAG" >/dev/null || { echo "No tag $TAG here." >&2; exit 1; }
git -C "$ROOT" ls-remote --exit-code --tags origin "$TAG" >/dev/null || { echo "Tag $TAG is not on GitHub yet." >&2; exit 1; }

python3 "$ROOT/tools/build_repo.py" "$OUT" --ref "$TAG"
[ -f "$OUT/script.bingebase/script.bingebase-$VERSION.zip" ] || { echo "The tag does not build version $VERSION." >&2; exit 1; }

# Release assets are one flat list: the two icons get distinct names.
cp "$OUT"/addons.xml "$OUT"/addons.xml.md5 "$OUT"/addons.xml.sha256 "$OUT"/repository.bingebase.zip "$ASSETS"/
cp "$OUT"/script.bingebase/script.bingebase-*.zip "$OUT"/script.bingebase/script.bingebase-*.zip.sha256 "$ASSETS"/
cp "$OUT"/repository.bingebase/repository.bingebase-*.zip "$OUT"/repository.bingebase/repository.bingebase-*.zip.sha256 "$ASSETS"/
cp "$OUT"/script.bingebase/icon.png "$ASSETS"/script.bingebase-icon.png
cp "$OUT"/repository.bingebase/icon.png "$ASSETS"/repository.bingebase-icon.png

NOTES="$(awk -v v="v$VERSION" '$1 == v {on = 1; next} on && /^v[0-9]/ {exit} on' "$ROOT/changelog.txt")"
gh release create "$TAG" --repo "$REPO" --draft --title "$TAG" --notes "$NOTES" "$ASSETS"/*

echo
echo "Draft release $TAG is ready with $(ls "$ASSETS" | wc -l | tr -d ' ') files. Nothing is public yet."
echo "Publish:  gh release edit $TAG --repo $REPO --draft=false --latest"
echo "Discard:  gh release delete $TAG --repo $REPO --yes"
