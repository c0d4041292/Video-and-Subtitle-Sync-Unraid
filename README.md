# Video and subtitle sync for Unraid

Finds movies and episodes whose subtitles are early, late or drifting. It compares when people speak with when the
subtitles appear, and shows progress and the files that need attention on a web page. It does not compare the sound
with the picture. Your media is mounted read-only and never changed. It uses the processor, not the graphics card.

## Install
In the Unraid terminal, with your own folders:

    curl -fsSL https://raw.githubusercontent.com/c0d4041292/Video-and-Subtitle-Sync-Unraid/main/install.sh | bash -s -- \
      --movies "/mnt/user/Media/Movies" --tv "/mnt/user/Media/TV" --trial

Then open `http://<server address>:8585`. The page has no sign-in, so keep it on your home network.

`--trial` checks only about 20 random videos. Leave it out to check everything, which can take days on a large library.
Repeat `--tv` for each TV or anime folder. Add `--also "Movie Name (2001)"` for a video that you know is out of sync.

The page lists what needs attention, what could not be checked and what is in sync. Under "Browse media" you can open
your folders and check a video, a season or a whole show straight away, ahead of the normal scan.

## Update, or change a setting
Run the same command again. With no folders given, it reuses the settings of the last install:

    curl -fsSL https://raw.githubusercontent.com/c0d4041292/Video-and-Subtitle-Sync-Unraid/main/install.sh | bash

To check everything after a trial, add ` -s -- --all` to the end of that line. Results are kept.

| Option | Default | Meaning |
|---|---|---|
| `--movies FOLDER` | | movie folder |
| `--tv FOLDER` | | TV or anime folder; repeat for more. To change folders, give all of them again |
| `--data FOLDER` | `/mnt/user/appdata/subsync` | where results are kept; if you change it, give it every time |
| `--port N` | 8585 | port of the web page |
| `--workers N` | 1 | videos checked at once; more means more disks busy |
| `--threshold N` | 0.6 | an offset larger than this many seconds needs attention |
| `--hours N` | 24 | how often to look for new or changed files |
| `--skip NAME` | none | leave out a library by its folder name, for example `--skip Anime`; `--skip ""` brings it back |
| `--trial` | | check about 20 random videos; an existing trial list is kept |
| `--trial-size N` | | start a new trial with N random videos that have no result yet; earlier results are kept |
| `--also NAME` | | add a video to the trial, by any part of its folder or file name |
| `--all` | | end the trial and check everything |

A new threshold applies to files checked from then on.

## Useful commands
    docker logs -f subsync                                                     # follow along
    docker exec subsync python -m subsync check "/movies/Folder/File.mkv"      # one file in detail
    docker rm -f subsync                                                       # remove; results stay in the data folder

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
