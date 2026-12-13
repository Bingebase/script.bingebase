# The Bingebase Kodi repository

A Kodi repository of our own, so people can install Bingebase once and get every update without waiting for the official Kodi repository's review. Prepared, not hosted yet.

- `repository.bingebase/`: the repository add-on (version 1.0.1). It points Kodi at `https://bingebase.com/kodi/`.
- `tools/build_repo.py`: builds everything that goes on the web from this checkout. Python standard library only.

## Why it lives in this repository

The repository add-on only matters next to the add-on it serves. It changes when the address changes, which should be never. The build needs the add-on's source and the same `git archive` export that the official submission uses. One repository keeps both in one history and one release step, and needs no new GitHub repository.

The add-on export stays clean anyway. `.gitattributes` marks `repository.bingebase/`, `tools/`, `SUBMISSION.md`, `.gitignore` and `.gitattributes` as `export-ignore`, so `git archive` (the zip here, and the folder submitted to xbmc/repo-scripts) holds only the add-on. The build script also refuses to write a zip that contains any of them.

## Building

```
python3 tools/build_repo.py [OUTPUT_FOLDER] [--ref v1.1.1] [--base-url https://bingebase.com/kodi/]
```

The output folder must be outside the git tree. It defaults to `/tmp/kodi-repo-out/`; pass your own. The build reads committed files at `--ref` (default `HEAD`), never uncommitted ones. Output:

```
addons.xml                                          both add-ons' addon.xml
addons.xml.md5                                      MD5 of addons.xml (hex only)
addons.xml.sha256                                   SHA-256 of addons.xml (the repository add-on checks this one)
repository.bingebase.zip                            the repository add-on under a name that never changes
repository.bingebase/repository.bingebase-1.0.1.zip
repository.bingebase/repository.bingebase-1.0.1.zip.sha256
repository.bingebase/icon.png
script.bingebase/script.bingebase-1.1.1.zip
script.bingebase/script.bingebase-1.1.1.zip.sha256
script.bingebase/icon.png
```

Before it ends, the script checks its own output. Each zip has exactly one top folder named after the add-on, the `addon.xml` inside matches the file name's version, `addons.xml` parses and lists both versions, and every `.md5` and `.sha256` matches. The same commit always gives the same bytes.

The address lives in one place: `BASE_URL` in `build_repo.py`. `repository.bingebase/addon.xml` carries that default. `--base-url` (or a new `BASE_URL`) writes another address into the zip.

## What Kodi asks for

Kodi 19 and later read these lines from `repository.bingebase/addon.xml` (confirmed in xbmc/xbmc `xbmc/addons/Repository.cpp` and `AddonInfoBuilder.cpp`, branches Matrix to master):

- `<checksum verify="sha256">.../addons.xml.sha256</checksum>`: about every 24 hours Kodi fetches the checksum file. Only when it has changed does Kodi download `addons.xml`, and it rejects that file unless its SHA-256 matches.
- `<hashes>sha256</hashes>`: before installing a zip, Kodi checks it against `<zip>.sha256` (or a `Content-SHA256` response header).
- `<datadir zip="true">`: Kodi downloads `<datadir>/<id>/<id>-<version>.zip` and takes art from `<datadir>/<id>/icon.png`.

`addons.xml.md5` is not read by our repository add-on. It is built only for tools and mirrors that still expect an MD5 file.

## Hosting: mapping URLs to files

Every request is a plain GET under `https://bingebase.com/kodi/`:

| URL | File in the output folder |
|---|---|
| `/kodi/addons.xml.sha256` | `addons.xml.sha256` |
| `/kodi/addons.xml` | `addons.xml` |
| `/kodi/addons.xml.md5` | `addons.xml.md5` |
| `/kodi/script.bingebase/script.bingebase-<v>.zip` (+ `.sha256`) | same path |
| `/kodi/script.bingebase/icon.png` | same path |
| `/kodi/repository.bingebase/repository.bingebase-<v>.zip` (+ `.sha256`) | same path |
| `/kodi/repository.bingebase/icon.png` | same path |
| `/kodi/repository.bingebase.zip` | `repository.bingebase.zip` (the link people download) |

Two ways to serve them:

1. **Static files (simplest).** Copy the output folder to whatever serves `/kodi/` (a web root, an object store behind the domain). The paths above are the folder's own paths. Keep old version zips: they cost nothing and cover a Kodi that read `addons.xml` just before a release.
2. **GitHub Releases behind redirects on the domain.** Upload the files as assets of the release `v<version>` on github.com/Bingebase/script.bingebase. Release assets sit in one flat list per release, so the two `icon.png` files need distinct names there (for example `script.bingebase-icon.png`). Then let bingebase.com answer with redirects (Kodi's HTTP client follows them):
   - `/kodi/addons.xml`, `/kodi/addons.xml.md5`, `/kodi/addons.xml.sha256`, `/kodi/repository.bingebase.zip` go to `https://github.com/Bingebase/script.bingebase/releases/latest/download/<file>`
   - `/kodi/script.bingebase/script.bingebase-<v>.zip` (and `.sha256`) go to `https://github.com/Bingebase/script.bingebase/releases/download/v<v>/script.bingebase-<v>.zip`
   - `/kodi/repository.bingebase/<file>` and the icons go to `.../releases/latest/download/<renamed file>` (upload them with every release)

   "Latest" is GitHub's most recent release that is not a pre-release, so mark test releases as pre-releases.

Whichever way: never change `https://bingebase.com/kodi/` once people have installed the repository add-on. Their Kodi keeps asking that address. A move means a new repository add-on version plus redirects from the old address for good.

## A release

`tools/release.sh <version>` does steps 2 to 5 for the GitHub Releases way of hosting: it builds from the pushed tag and creates a draft release holding every file (icons under their flat names). Publishing the draft makes all of them the latest release in one step, so no Kodi sees a half-uploaded release. The steps by hand, for static hosting:

1. Bump `version` in `addon.xml`, update `<news>` (at most 1500 characters) and `changelog.txt`, commit, and tag `v<version>`.
2. Run `python3 tools/build_repo.py /some/folder --ref v<version>`.
3. Upload the new zips, their `.sha256` files and the icons first.
4. Then replace `addons.xml`.
5. Replace `addons.xml.sha256` and `addons.xml.md5` last.

The checksum goes last because Kodi reads it first. If the checksum changed while the old `addons.xml` was still up, every Kodi checking in that minute would reject the index as a digest mismatch. With this order, a Kodi either sees nothing new or a complete release.

Bump `repository.bingebase` (its own `version`) only when its `addon.xml` changes.

## How people install it

1. In Kodi: **Settings > System > Add-ons**, turn on **Unknown sources** (needed to install any zip).
2. Get the repository zip, either:
   - by downloading `https://bingebase.com/kodi/repository.bingebase.zip` to the device, or
   - in **Settings > File manager > Add source**, enter `https://bingebase.com/kodi/` and name it `bingebase`.
3. **Add-ons > Install from zip file**, then pick the zip (from the download or from the `bingebase` source).
4. **Add-ons > Install from repository > Bingebase Repository > Services > Bingebase**.

Updates are automatic from then on: Kodi checks the repository about once a day and installs new versions (with its default "Install updates automatically" setting).

The same add-on id is also in the official Kodi repository. Kodi 19 and later update an add-on that came from an official repository only from official repositories, unless the user set **Update official add-ons from** to "Any repositories". So installs from the official repository keep following it, while installs from this repository take whichever version is newest. Publish here no earlier than the version is ready for everyone.
