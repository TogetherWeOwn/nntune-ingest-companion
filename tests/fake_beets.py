"""Stands in for beets in the watcher tests, because CI does not install it.

It keeps a library like the real one: an album gets its entries before its files move,
and each entry follows its file. Paths are relative to the music folder, as in beets 2.10
and newer. Each track also has the whole path of the cover in a flexible field, as in
beets 2.10 and older. It reads these variables:

LIBRARY, MUSIC   What the settings say, unless -l or -d is given.
SETTINGS         What `beet config` prints.
HISTORY          A file with the folders that it imported, which it then skips.
MATCH            Without it, no album has a match, so nothing is imported.
PLACES           JSON with the tags that each file gets, in the order of their names.
WHOLE_PATHS      Store whole paths, as beets did before 2.10.
STOP_AFTER       How many files to move before stopping. "0.5" stops with half a file.
STOP             "fail", or "outlive" to go on after the watcher. Otherwise both stop.
"""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path


def stop(moved: str) -> None:
    if moved != os.environ.get("STOP_AFTER"):
        return
    how = os.environ.get("STOP")
    if how == "fail":
        sys.exit("no space left")
    os.kill(os.getppid(), signal.SIGKILL)
    if how != "outlive":
        sys.exit()
    time.sleep(0.3)


def stored(path: Path) -> bytes:
    if not os.environ.get("WHOLE_PATHS") and music in path.parents:
        path = path.relative_to(music)
    return os.fsencode(path)


def add(kind: str, **fields: object) -> int:
    marks = ", ".join("?" * len(fields))
    query = f"INSERT INTO {kind}s ({', '.join(fields)}) VALUES ({marks})"
    row = library.execute(query, [*fields.values()]).lastrowid
    add_fields(kind, row, extra)
    return row


def add_fields(kind: str, row: int, fields: list) -> None:
    query = f"INSERT INTO {kind}_attributes (entity_id, key, value) VALUES (?, ?, ?)"
    library.executemany(query, [(row, *field) for field in fields])


def tag(track: Path, name: str) -> str:
    if name in places.get(track.name, {}):
        return places[track.name][name]
    command = ["metaflac", f"--show-tag={name}", track]
    text = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return text.strip().partition("=")[2]


args, options = sys.argv[1:], {"-d": os.environ["MUSIC"], "-l": os.environ["LIBRARY"]}
while args[0].startswith("-"):
    flag = args.pop(0)
    options[flag] = "" if flag == "-vv" else args.pop(0)
music = Path(options["-d"])
library = sqlite3.connect(options["-l"])
for table in (
    "items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB,"
    " album TEXT, disc TEXT, track TEXT)",
    "albums (id INTEGER PRIMARY KEY, album TEXT, artpath BLOB)",
    "item_attributes (id INTEGER PRIMARY KEY, entity_id, key, value)",
    "album_attributes (id INTEGER PRIMARY KEY, entity_id, key, value)",
):
    library.execute(f"CREATE TABLE IF NOT EXISTS {table}")

if args[0] == "config":
    print(os.environ.get("SETTINGS", ""))
    print(f"library database: {options['-l']}", file=sys.stderr)
    print(f"library directory: {music}", file=sys.stderr)
elif args[0] == "import" and os.environ.get("MATCH"):
    extra = [a.split("=") for flag, a in zip(args, args[1:]) if flag == "--set"]
    drop = Path(args[-1])
    if os.environ.get("HISTORY"):
        with open(os.environ["HISTORY"], "a+") as history:
            history.seek(0)
            if f"{drop}\n" in history.readlines():
                sys.exit()
            history.write(f"{drop}\n")
    tracks = sorted(drop.glob("*.flac"))
    match = json.loads(os.environ.get("PLACES", "[]"))
    places = {track.name: tags for track, tags in zip(tracks, match)}
    album = music / "Alice" / drop.name
    # beets replaces the entries of files that it imports again.
    old = [(stored(track),) for track in tracks]
    library.executemany("DELETE FROM items WHERE path = ?", old)
    row = add("album", album=drop.name) if tracks else 0
    ids = [
        add(
            "item",
            album_id=row,
            title=tag(track, "TITLE"),
            path=stored(track),
            album=tag(track, "ALBUM"),
            disc=tag(track, "DISCNUMBER"),
            track=tag(track, "TRACKNUMBER"),
        )
        for track in tracks
    ]
    library.commit()
    for moved, (id, track) in enumerate(zip(ids, tracks)):
        stop(f"{moved}")
        album.mkdir(parents=True, exist_ok=True)
        partial = album / f".{track.name}.x.beets"
        shutil.copy2(track, partial)
        stop(f"{moved}.5")
        partial.rename(album / track.name)
        track.unlink()
        query = "UPDATE items SET path = ? WHERE id = ?"
        library.execute(query, (stored(album / track.name), id))
        library.commit()
        tags = {"COMMENT": "tagged", **places.get(track.name, {})}
        change = [f"--remove-tag={name}" for name in tags]
        change += [f"--set-tag={name}={value}" for name, value in tags.items()]
        command = ["metaflac", *change, album / track.name]
        subprocess.run(command, check=True)
    for id in ids:
        add_fields("item", id, [("artpath", os.fsencode(album / "cover.jpg"))])
    query = "UPDATE albums SET artpath = ? WHERE id = ?"
    library.execute(query, (stored(album / "cover.jpg"), row))
    library.commit()
    stop(f"{len(tracks)}")
