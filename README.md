# <img src="icon.png" width="40" alt=""> Subcheckarr

Finds movies and episodes whose subtitles are early, late or drifting. It compares when people speak with when the
subtitles appear, and shows progress and the files that need attention on a web page. It does not compare the sound
with the picture. Your media is mounted read-only and never changed by
the checker; only Bazarr changes subtitles, and only if you set that up. It uses the processor, not the graphics card.

## Install
In the Unraid terminal, with your own folders:

    curl -fsSL https://raw.githubusercontent.com/c0d4041292/Video-and-Subtitle-Sync-Unraid/main/install.sh | bash -s -- \
      --movies "/mnt/user/Media/Movies" --tv "/mnt/user/Media/TV" --trial

Then open `http://<server address>:8585`. The page has no sign-in, so keep it on your home network.

`--trial` checks only about 20 random videos. Leave it out to check everything, which can take days on a large library.
Repeat `--tv` for each TV or anime folder. Add `--also "Movie Name (2001)"` for a video that you know is out of sync.

The page lists what needs attention, what could not be checked, videos with more than one English subtitle whose
timing is fine, and what is in sync. Under "Browse media" you can open your folders and check a video, a season or a
whole show straight away, ahead of the normal scan. Episodes of one show share a row that opens to list them. Behind
the gear at the top right you can turn on compact lists, with one line for each row, pick
light or dark colors, and choose how many videos are checked at the same time. "History", under "More", lists finished
checks and every change made to a subtitle. "Download
failures" there gives one text file with every problem, for troubleshooting, and "Download new failures" only what was found
since the last download of either.

## Fix subtitles with Bazarr (optional)
Add `--bazarr 6767` to the install command, with the port Bazarr has on this server, or give a full address such as
`--bazarr http://192.168.1.5:6767`. The installer then asks for Bazarr's API key and tries it. The key is kept in the
data folder, readable only by the container, and is never sent to the page.

This works on `.srt` files next to the video that Bazarr knows about, one at a time. A copy of the subtitle is always
saved first, in the data folder under `replaced`.

**Find another subtitle** is a button on subtitles that are not in sync. It can also run by itself for subtitles that need
attention: set a daily download limit under Settings, or use `--auto-search N`. Searches then run one right after the other
until that many subtitles were downloaded in the last 24 hours. The same subtitle is not searched for twice. Bazarr deletes the subtitle, puts that download on its blacklist and searches
again; if it did not download the subtitle itself, it only searches. What it finds is compared with the speech, and up to
two more are tried. The best one is kept. If none is clearly better than the old one, the old one is put back.

OpenSubtitles.com allows 20 downloads a day with a free account and 1,000 with VIP. One video can use 3, and
a search that finds nothing uses none. Searches started with a button count toward the limit but are not stopped by it.
Bazarr's own downloads count at OpenSubtitles.com too, but are not seen here, so choose a number a bit below your account's.
When Bazarr or its subtitle sites have trouble, automatic searches pause for 15 minutes, and twice as long after each
further failure in a row, up to 12 hours. A search that works ends that.
A video that Bazarr cannot work on, for example because it is not in its list, is skipped without a pause and tried again
after a week.

**Sync SRT** runs by itself after every search that did not end with a subtitle in sync, on the one that is then in place.
The button is there to run it again, or for searches from before this was automatic. It shifts, stretches or cuts the times to match the
speech, and saves the file only if the result is in sync. Lines from a scene that the video does not have may be left out.

Under Settings you can turn the order around with **Sync first**. Subtitles that need attention are then synced by
themselves, one after another, whenever no search can start, as long as the daily limit is not 0. A sync uses no
downloads. Only a subtitle that cannot be synced, or that does not fit the speech anywhere, is searched for.

**Find subtitle** is a button on videos that have no English subtitle. Under Settings, "Find subtitles for videos that have
none" does the same by itself. Those searches come after the ones for subtitles that are out of sync, and share the daily
limit. What Bazarr finds is checked like any other subtitle.

**Delete SRT** appears when a sync did not work. Bazarr also rejects its last download, so that it does not come straight
back. It may download a different one, which is then checked.

A search asks Bazarr first, and the video is listened to only if there is something to compare. What was heard is kept
for videos that need work, so a later search or sync need not listen again unless the video file changes. That takes
about 30 KB per movie in the data folder, and never more than 200 MB in all.

Bazarr's own rules still apply. With a high minimum score it will often find nothing else.

## Hear from Radarr and Sonarr (optional)
They can report every video that comes in, is upgraded, renamed or deleted. In each app open Settings > Connect, add a
**Webhook** with method POST and the address `http://<server address>:8585/api/webhook`, turn on every trigger about files being
imported, upgraded, renamed or deleted, and press Test. The app's Settings page shows when each was last heard from.

A new video is checked ahead of the scan, once it and its subtitles have stayed the same for 10 minutes, since Tdarr may still
convert it or Bazarr may still add a subtitle. For two weeks it is looked at again, every 10 minutes at first and every 6 hours
later on, and checked again if it changed. Renamed videos keep their result, and deleted ones leave the lists. What is on the disk
decides, so a wrong message can do no harm.

Radarr and Sonarr must see the media under the same paths as this app: movies in `/movies`, shows in `/tv/<folder name>`. If
they do not, the Settings page says so.

## Update
On Unraid's Docker page, press "Check for Updates". When Subcheckarr shows "apply update", click it. Settings and results are
kept. A video that is being checked at that moment starts over.

The install command sets this up, so an install from before this was added needs the command below once more. A few updates
also change how the container itself is started; those need the command too, and their notes say so. The first time, the
command also turns on "Autostart" on the Docker page, because Unraid starts only those containers after a restart of the server.

## Change a setting
Run the install command again. With no folders given, it reuses the settings of the last install:

    curl -fsSL https://raw.githubusercontent.com/c0d4041292/Video-and-Subtitle-Sync-Unraid/main/install.sh | bash

The app was called `subsync` before. The first update after that replaces the old container and moves
`/mnt/user/appdata/subsync` to `/mnt/user/appdata/subcheckarr`, with your settings and results. If the new version does
not start, the old one is put back.

To check everything after a trial, add ` -s -- --all` to the end of that line. Results are kept.

| Option | Default | Meaning |
|---|---|---|
| `--movies FOLDER` | | movie folder |
| `--tv FOLDER` | | TV or anime folder; repeat for more. To change folders, give all of them again |
| `--data FOLDER` | `/mnt/user/appdata/subcheckarr` | where results are kept; if you change it, give it every time |
| `--port N` | 8585 | port of the web page |
| `--workers N` | 1 | videos checked at once, up to 4; more means more disks busy. The settings page wins over this |
| `--threshold N` | 0.6 | an offset larger than this many seconds needs attention |
| `--hours N` | 24 | how often to look for new or changed files |
| `--skip NAME` | none | leave out a library by its folder name, for example `--skip Anime`; `--skip ""` brings it back |
| `--bazarr PORT` | none | turn on the "Find another subtitle" button; `--bazarr ""` turns it off |
| `--auto-search N` | 0 | turns on automatic searches, when Bazarr is set up, with a daily limit of 3 downloads for each N, up to 1000; 0 leaves only the button. The settings page wins over this |
| `--trial` | | check about 20 random videos; an existing trial list is kept |
| `--trial-size N` | | start a new trial with N random videos that have no result yet; earlier results are kept |
| `--also NAME` | | add a video to the trial, by any part of its folder or file name |
| `--all` | | end the trial and check everything |

A new threshold applies to files checked from then on.

Change these with the command rather than with "Edit" on the Docker page: the command does not know about changes made
there, and the next time it runs it puts its own settings back.

## Useful commands
    docker logs -f subcheckarr                                                 # follow along
    docker exec subcheckarr python -m subsync check "/movies/Folder/File.mkv"  # one file in detail
    docker rm -f subcheckarr                                                   # remove; results stay in the data folder

Movies are under `/movies` in the container, and each TV folder is under `/tv/<its name>`. A positive offset means the
subtitles are late.

## Limits
- Not yet tested on real movies or episodes, only on generated speech.
- Forced and very short tracks have too few lines to compare. Songs and [sound descriptions] are ignored.
- It searches up to 2 minutes either way, plus the common frame rate mix-ups.
- A sudden change in the first or last few minutes can be missed.
- Files changed in the last 10 minutes wait for the next scan. Trailers and extras are skipped.

## How it is built
`subsync/` is the checker, `web/` is the page and `run.sh` runs both in one container. Every push to `main` runs the
tests and publishes the image to GitHub's container registry. The speech detector is Silero VAD 6.3 (MIT licence, in
`subsync/SILERO-LICENSE`).
