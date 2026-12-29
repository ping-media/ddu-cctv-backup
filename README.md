# CCTV backup

Every 30 minutes, an office computer looks for finished recordings on the office NVR, from the hours chosen in `.env`
(`HOURS`, and `HOURS_<camera>` for exceptions), today and the last `DAYS_BACK` days, and copies new ones to a private Backblaze B2 bucket. The NVR makes one file per hour, so each hour is uploaded
after it ends. It only reads from the NVR; local recordings are never changed.

Each recording is downloaded, converted to `.mp4` (the picture is copied, not re-encoded), uploaded, and removed from
the computer. Files are stored as `cam01/2026-12-24/09.00.00-10.00.00.mp4`. If a conversion fails, the original `.cpv`
is stored instead and reported. Needs about 5 GB of free disk space.

To watch recordings from anywhere, see [Web viewer](#web-viewer-on-vercel).

## Windows laptop in the office (the setup in use)

No VPS, VPN or Docker needed.

1. Copy this whole folder, including the hidden `.env`, to your own user folder on the laptop,
   `C:\Users\<your name>\cctv-backup`; Setup refuses other places, where other accounts could change it. If you used a USB drive, delete
   the copy on it afterwards: `.env` holds passwords.
2. Install Python: open Command Prompt and run `winget install Python.Python.3.13`
3. Double-click `windows\Setup.bat`. It installs what is needed, checks the NVR, and creates the background task. No window appears
   while it runs.
4. Keep it plugged in. Setup stops it from sleeping while plugged in, also with the lid closed; nothing uploads while
   Windows is asleep or off. Set the time zone to India.

**Update to a newer version:** when no backup is running (Setup refuses otherwise), copy the new files over the old ones, keep your `.env`, and run
`windows\Setup.bat` again.

**Everyday use:** open **CCTV Backup** on the desktop (if the icon is deleted, the next check puts it back). It shows the progress of the current upload, including the automatic
one, what is in Backblaze for today and the last `DAYS_BACK` days (at least 7), and the log. To upload by hand, pick a date and cameras and press Start upload.
Files already in Backblaze are skipped; for today, only finished hours are uploaded. Closing the window does not stop an upload.
While one upload runs, Add to queue lines up more; they run one after another. After Stop, the automatic
backup starts again at its next check. To pause it, disable "CCTV Backup" in Windows Task Scheduler.

If the laptop was off, it catches up on up to 3 days when it is next on. Uploads run in office hours and may use up to 40 Mbps;
lower `RATE_MBPS` in `.env` if the internet feels slow. Install it on one computer only, or both upload the same files.

If the NVR refuses the login, the automatic backup waits a day before trying again, so it cannot lock the account. It continues
at the next check after `.env` is changed.

## Backblaze B2

1. Create a Backblaze account. **Its region is fixed at sign-up;** none is in India, EU Central is the closest. Add a
   payment method: only the first 10 GB is free.
2. Create a **private** bucket. Its page shows the **Endpoint**, like `s3.eu-central-003.backblazeb2.com`.
3. Bucket > Lifecycle Settings > Use custom lifecycle rules, File Path empty: `daysFromUploadingToHiding` 180 and
   `daysFromHidingToDeleting` 30. Recordings disappear after 6 months, and anything overwritten or hidden by mistake can
   be recovered for 30 days (those extra 30 days of storage add about 1/6 to the cost).
4. Create two application keys, each limited to this bucket (never use the master key in the settings):
   - **Office computer:** can list and upload, but not view or delete. The website's "Read and Write" type can also
     delete for good, so create this one with the [B2 command-line tool](https://www.backblaze.com/docs/cloud-storage-command-line-tools),
     signed in with the master key:

         b2 account authorize
         b2 key create --bucket YOUR-BUCKET cctv-uploader listBuckets,listFiles,writeFiles
         b2 account clear

     It prints the keyID and applicationKey for `.env`.
   - **Web viewer:** type **Read Only**, made on the website, with "Allow List All Bucket Names".

The numbered steps below are for running it on a VPS instead of the laptop.

## Web viewer on Vercel

`viewer/` is a small private website. A calendar shows which cameras and hours are backed up for each day; choose an hour
to watch or download it. Video is only downloaded after pressing play. It has one password and no database, and it cannot
delete or change recordings.

1. Use the **Read Only** Backblaze key (see [Backblaze B2](#backblaze-b2)), never the backup's key.
2. **Vercel:** Add New > Project, import this repository, and set **Root Directory** to `viewer`.
3. Add these environment variables, then Deploy:

   | Name | Value |
   |---|---|
   | `VIEWER_PASSWORD` | A long random password, at least 16 characters. Nothing else protects the videos. |
   | `B2_ENDPOINT` | The bucket's Endpoint |
   | `B2_KEY_ID` | keyID of the Read Only key |
   | `B2_APPLICATION_KEY` | applicationKey of the Read Only key |
   | `B2_BUCKET` | Bucket name |

After changing a variable, redeploy. Changing the password signs out every device. A video link stops working after 6
hours; until then anyone who has the link can open that video, so do not share links.

**Try it on this computer first:** put the same settings in `viewer/.env` as `NAME=value` lines, then run
`python3 viewer/run_local.py` (needs boto3) and open http://localhost:8799 in Chrome.

Videos are H.265: use a recent Chrome, Edge or Safari. If the picture stays black, download the file and use VLC.

# Alternative: VPS (runs once a night, for the last 3 days)

## 1. Test from an office computer (no Backblaze account needed)

    cp config.example.env test.env      # fill in CAMERAS and NVR_USER; leave NVR_PASS empty to be asked
    python3 backup.py --config test.env --list
    python3 backup.py --config test.env --probe     # downloads one full hour, discards it

## 2. Backblaze

See [Backblaze B2](#backblaze-b2) above.

## 3. Link the VPS to the office (WireGuard)

Run `wg genkey | tee private.key | wg pubkey` on each side. Open UDP 51820 on the VPS firewall.

VPS, `/etc/wireguard/wg0.conf`:

    [Interface]
    Address = 10.99.0.1/24
    ListenPort = 51820
    PrivateKey = <VPS private key>
    [Peer]
    PublicKey = <office public key>
    AllowedIPs = 10.99.0.2/32, 192.168.1.159/32

Office device (Linux; a WireGuard-capable router needs the same values), `/etc/wireguard/wg0.conf`.
Replace `eth0` with its office network interface. The rules let the VPS reach the NVR's HTTPS port and nothing else:

    [Interface]
    Address = 10.99.0.2/24
    PrivateKey = <office private key>
    PostUp = sysctl -w net.ipv4.ip_forward=1
    PostUp = iptables -I INPUT -i %i -m conntrack --ctstate NEW -j DROP
    PostUp = iptables -I FORWARD -i %i -j DROP
    PostUp = iptables -I FORWARD -i %i -d 192.168.1.159 -p tcp --dport 443 -j ACCEPT
    PostUp = iptables -I FORWARD -o %i -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    PostUp = iptables -t nat -A POSTROUTING -o eth0 -d 192.168.1.159 -j MASQUERADE
    [Peer]
    PublicKey = <VPS public key>
    Endpoint = <VPS public IP>:51820
    AllowedIPs = 10.99.0.1/32
    PersistentKeepalive = 25

Start both with `sudo systemctl enable --now wg-quick@wg0`. Give the NVR a fixed IP in the router.

## 4. Install on the VPS (Ubuntu or Debian)

    sudo apt install python3-boto3 ffmpeg wireguard
    sudo useradd --system --shell /usr/sbin/nologin cctv-backup
    sudo install -D -m 755 -t /opt/cctv-backup backup.py convert.py
    sudo install -m 640 -g cctv-backup config.example.env /etc/cctv-backup.env
    sudo nano /etc/cctv-backup.env
    sudo -u cctv-backup python3 /opt/cctv-backup/backup.py --probe
    sudo cp deploy/cctv-backup.service deploy/cctv-backup.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now cctv-backup.timer

## 4b. Or run it with Docker (instead of step 4)

Needs Docker and WireGuard on the VPS. From this folder:

    sudo docker build -t cctv-backup .
    sudo install -m 600 -o 10001 config.example.env /etc/cctv-backup.env
    sudo nano /etc/cctv-backup.env
    sudo docker run --rm --network host -v /etc/cctv-backup.env:/etc/cctv-backup.env:ro cctv-backup --probe
    sudo cp deploy/cctv-backup-docker.service /etc/systemd/system/cctv-backup.service
    sudo cp deploy/cctv-backup.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now cctv-backup.timer

Passwords stay in `/etc/cctv-backup.env`, outside the image. After changing `backup.py` or `convert.py`, build again.
The commands below are the same for both versions.

## Run and check

Run now: `sudo systemctl start --no-block cctv-backup`. Logs: `journalctl -u cctv-backup`.

If the VPS was down, the next run catches up on up to 3 days.

## Watch a recording

Use the web viewer, or download the `.mp4` from Backblaze. For an older `.cpv`, install ffmpeg and run `python3 convert.py file.cpv`.

## Tests

    python3 test_backup.py
    python3 viewer/test_api.py     # needs boto3
