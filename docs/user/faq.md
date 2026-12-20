# FAQ

## How big can an album be?

Up to 256 tracks, 1 GiB per track and 2 GiB per album.

## What if the match is ambiguous?

The page shows candidate MusicBrainz releases. Pick one or enter its ID within five minutes, and keep the tab open so the browser can resend the files.

## What if my connection drops?

Keep the tab open. The page tries again for about 30 seconds and resumes from the part that was interrupted. If it cannot reconnect, choose the album again.

## Is my audio kept?

Only for a short time. The drop box deletes your audio before it shows a preparation result.

If an upload stops before that, the parts already accepted stay so that you can resume. They expire five minutes after the drop box last confirmed a part. Resending a part that it already has restarts the five minutes. A failed attempt does not. If a request is still running when the time is up, the audio stays until that request ends. If that request delivers a part, the five minutes restart.

The five minutes you have to choose a match are separate. By then the drop box has deleted the audio, and the page resends the files from your computer.

## How do I know that a cancelled album is gone?

The page shows "Album cancelled." only when the drop box holds no audio from the album and nothing that the page sent can still arrive. Until then it shows "Deleting the uploaded audio…" and retries for up to two minutes if the drop box is busy. If it cannot get a confirmation, it says that audio may still be in the drop box. This also happens when you cancel while the first part is being sent, because that part can arrive after you cancel. The drop box normally refuses it. If it is stored, it expires as described above. Closing the tab does not cancel an album.

## Can I script uploads?

Yes, with an Access service token and the CLI in [the drop-box API](../api.md).
