# Private web app to watch and download the CCTV recordings in S3

**Goal:** you sign in, pick a date, camera and time, then watch or download that recording. One user, and nothing can be deleted from the app. The backup plan stays saved in `PLAN.md`.

**Changed 27 Dec, your decision:** hosted on Vercel, opened from anywhere at the Vercel project URL. No separate AWS Lambda and no Cognito. The laptop converts videos before upload, and S3 keeps only `.mp4`.

**Changed 27 Dec, your decision:** Backblaze B2 replaces Amazon S3 for storage, in both the uploader and this app. Where this plan says S3 or AWS key, read Backblaze bucket and Backblaze key. About $76 a month once 6 months are stored; watching is free up to 3 times the stored amount.

## Technology
- **No database.** The S3 file names already hold the camera, date and time.
- **Page:** plain HTML and JavaScript, no framework.
- **One small Python function on Vercel** (`viewer/api/index.py`). It is needed because AWS keys must never be inside a web page, where any visitor could read them. It checks the password and gives out video links.
- **Settings:** Vercel environment variables `VIEWER_PASSWORD`, `B2_ENDPOINT`, `B2_KEY_ID`, `B2_APPLICATION_KEY`, `B2_BUCKET`.

## The screen
- Date, camera and hour buttons. Hours without a recording are greyed out.
- Player with 1x to 8x speed, previous/next hour, "go to time", and a Download button.

## Safety
- Vercel gets its own new AWS key that can only list and read this bucket, so the app cannot delete or change anything.
- The bucket stays private. Video links stop working after 6 hours.
- The password must be at least 16 characters. Without a database the app cannot count wrong attempts, so a long password is the protection against guessing.

## Laptop: convert, then upload
- Download one hour from the NVR, convert it without re-encoding the video, check its length, upload the `.mp4`, delete the temporary copy.
- The next hour downloads while the current one uploads. Needs about 5 GB free.
- If a conversion fails, the original `.cpv` is uploaded and reported, so no footage is lost.

## Steps
1. Build and test the laptop change and the web app.
2. You: update the laptop and run Setup again.
3. You: create the read-only AWS key, then the Vercel project.
4. Recordings already in S3 as `.cpv` are uploaded again as `.mp4` from the NVR. You delete the old `.cpv` files after I check the new ones.
5. Final check on your computer and phone. The video is H.265, which some devices cannot play.

## Cost
- Video goes straight from S3 to your browser, not through Vercel. About 0.8 GB per hour watched or downloaded; AWS normally includes 100 GB a month, then charges roughly $0.11 per GB in Mumbai.
