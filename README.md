# CCTV backup

Every night at 00:15 India time, an office computer (or a VPS) copies the previous day's 9:00 am to 6:00 pm recordings from
the office NVR to S3. It also re-checks the 2 days before that and uploads anything missing. It only
reads from the NVR; local recordings are never changed.

Files are stored as `cam01/2026-12-24/09.00.00-10.00.00.cpv`.

## Windows laptop in the office (the setup in use)

No VPS, VPN or Docker needed.

1. Copy this whole folder, including the hidden `.env`, to your own user folder on the laptop,
   `C:\Users\<your name>\cctv-backup`; Setup refuses other places, where other accounts could change it. If you used a USB drive, delete
   the copy on it afterwards: `.env` holds passwords.
2. Install Python: open Command Prompt and run `winget install Python.Python.3.13`
3. Double-click `windows\Setup.bat`. It installs what is needed, checks the NVR, and creates the nightly task.
4. In Windows power settings, while plugged in: sleep "Never" and closing the lid "Do nothing". Keep it plugged in.
   Set the time zone to India.

**Upload by hand:** double-click `windows\Upload now.bat`, then type a date and cameras, or press Enter for
yesterday and all cameras. Files already in S3 are skipped. For today, only finished hours are uploaded.

**Check the nightly backup:** open `backup.log`; each good night ends with `backup complete`. To run it now,
open Task Scheduler, right-click `CCTV Backup`, choose Run.

If the laptop was off at 00:15, the backup starts when it is next on, and may then use up to 40 Mbps in office hours.

## AWS

See step 2 below. The rest of the numbered steps are for running it on a VPS instead.

# Alternative: VPS

## 1. Test from an office computer (no AWS needed)

    cp config.example.env test.env      # fill in CAMERAS and NVR_USER; leave NVR_PASS empty to be asked
    python3 backup.py --config test.env --list
    python3 backup.py --config test.env --probe     # downloads one full hour, discards it

## 2. AWS

In the AWS console, region Mumbai: CloudFormation > Create stack > upload `deploy/aws.yaml`. Enter the
retention days and alert email, then confirm the email AWS sends you. The stack's Outputs give the
bucket name, topic ARN and user name. In IAM, create an access key for that user.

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

    sudo apt install python3-boto3 wireguard
    sudo useradd --system --shell /usr/sbin/nologin cctv-backup
    sudo install -D -m 755 backup.py /opt/cctv-backup/backup.py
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

Passwords stay in `/etc/cctv-backup.env`, outside the image. After changing `backup.py`, build again.
The commands below are the same for both versions.

## Run and check

Run now: `sudo systemctl start --no-block cctv-backup`. Logs: `journalctl -u cctv-backup`.

If the VPS itself is down, no alert can be sent; the next run catches up on up to 3 days.

## Watch a recording

Download the `.cpv` from S3, install ffmpeg, then run `python3 convert.py file.cpv` to get an `.mp4`.

## Tests

    python3 test_backup.py
