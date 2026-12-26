# Nightly CCTV backup from the office NVR to S3, run from a VPS

**Goal:** every midnight, a script on your VPS copies that day's 9:00 am to 6:00 pm recordings from 9 cameras to S3. This is an extra copy: the NVR keeps recording to its local drives exactly as now, and the script never changes or deletes anything there.

## Update, 26 Dec: runs on the office Windows laptop
- This replaces the VPS and WireGuard parts below. The laptop is on the same network as the NVR, so no VPN is needed.
- Cameras: 2, 3, 4, 8, 9, 11, 18, 23, 28. Footage is kept for 6 months, uncompressed.
- Nightly at 00:15 through Task Scheduler, plus a manual upload by date and camera.

## Confirmed on your NVR (25 Dec, from inside the office)
- The CP PLUS NVR at `192.168.1.159` lets us log in, search past recordings and download them. A 5 MB sample from camera 1 decoded as real video (H.265, 2880×1620).
- Recordings are one-hour files of about 833 MB, so 9 am to 6 pm should be 9 files per camera, or 81 files a day.
- Files use CP PLUS's own `.cpv` format, which the standard decoder I tried could not open. It worked after a small relabelling of a copy.
- Not tested yet: a full one-hour download, sustained speed, cameras 2 to 9, daytime file sizes, and access from the VPS.

## Volume, based on camera 1's overnight files
- About **67 GB a day** for 9 cameras. Daytime files may be larger because there is more movement.
- Upload takes about 3 hours at the full 50 Mbps, or 3 hours 45 minutes capped at 40 Mbps to protect office internet.
- 30 days is about 2 TB in S3. The VPS would receive and send about 2 TB each a month.

## Approach
- **Script:** Python on the VPS finds the files through the NVR API and streams each one to S3, without storing video on the VPS.
- **Office link, recommended: a WireGuard VPN**, because `192.168.1.159` only works inside the office. The office router can run it if supported; otherwise a small always-on device, such as a Raspberry Pi, can. The VPS gets access to the NVR only.
- Not chosen: opening the NVR to the internet by port forwarding, because recorders are common hacking targets.
- Not chosen: recording live streams from the VPS, because any internet drop would lose footage.

## Steps
1. **Finish the NVR test in the office:** download one full daytime hour, check its size and speed, and confirm all 9 cameras return 9 am to 6 pm files. Recalculate the volume.
2. **Connect the VPS** to the office over WireGuard and repeat a download from there.
3. **Set up S3:** private, encrypted bucket in an instant-access storage class; automatic deletion after your retention period; an access key limited to this bucket, with no delete permission.
4. **Write `backup.py`:** select files with more than a minute inside 9 am to 6 pm (hourly files can start a few seconds late, so this skips the 8-9 am file) and store the untouched original as `camera/date/start-end.cpv`. Check sizes after upload, retry failures and cap the speed.
5. **Write a small converter** that turns a downloaded `.cpv` into a normal playable video.
6. **Catch up automatically:** each run checks the last 3 days and uploads only what is missing. Runs never overlap.
7. **Schedule on the VPS** at 00:15 India time, with a log and an alert on failure or when a camera has missing hours.
8. **Test:** back up one camera for one day, restore a file from S3, convert and play it, then enable all 9.

## What is needed from you
- An NVR user with playback-only rights, and a fixed IP for the NVR. Please don't paste passwords in chat; they will go in a protected file on the VPS.
- SSH access to the VPS, and either a WireGuard-capable router or a small always-on office device.

## Questions still open
1. What is the office router's model, or is there an always-on device in the office?
2. Which VPS provider and plan is it, and what is its monthly traffic limit?
3. Answered: S3 keeps footage for 6 months (180 days), about 12 TB once full.
4. Which 9 camera numbers? The NVR has at least 16 recording. The script will not run until they are set.
5. Should it run every day, including weekends and holidays? I assume yes.
6. Is Mumbai (`ap-south-1`) the right AWS region, and should failure alerts go to email?
