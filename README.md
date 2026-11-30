# ReceiptSplitter

Upload a Colruyt receipt in the browser and split the items over several people.
The receipt can be the digital PDF or a photo of the paper ticket.

Python 3 (stdlib only) + `pdftotext` (poppler-utils) for PDFs + `tesseract`
(tesseract-ocr, with the Dutch `nld` data) for photos.

## Run locally

```sh
sudo apt install poppler-utils tesseract-ocr tesseract-ocr-nld   # Debian/Ubuntu
python3 app.py   # http://localhost:8000
```

Test the parser from the command line:

```sh
python3 colruyt_parser.py in/receipt.pdf
python3 colruyt_parser.py photo.jpg
```

## Photos of paper receipts

The browser straightens the photo (EXIF), resizes it and makes it grayscale,
then the server runs Tesseract OCR and a lenient parser. Every line is checked
with *quantity × unit price = amount*; when OCR misread a number the parser
tries the usual fixes (lost comma, column border read as `1`, quantity and
price glued together) and otherwise flags the line.

After a photo the app always shows a **review step**: the photo next to the
recognised items, with the lines that don't add up highlighted, lines that
couldn't be read listed separately, and a running total against the receipt
total. Fix what's wrong, then continue as usual.

For the best results: lay the ticket flat in good light, keep it straight and
let it fill the picture. Small or blurry text (under ~20 px letter height) is
not readable.

## Run in a Proxmox LXC container

### 1. Create the container (on the Proxmox host)

Via the web UI (*Create CT*) or the shell. A Debian 12 container with 1 core,
512 MB RAM (OCR needs ~200 MB per photo) and a 2 GB disk is enough:

```sh
pveam update
pveam download local debian-12-standard_12.7-1_amd64.tar.zst   # see `pveam available` for the exact name

pct create 120 local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst \
  --hostname receiptsplitter \
  --cores 1 --memory 512 --swap 256 \
  --rootfs local-lvm:2 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 --features nesting=1 \
  --onboot 1
pct start 120
pct enter 120
```

`nesting=1` is needed: the systemd unit uses sandboxing (`ProtectSystem`,
`PrivateTmp`, ...), which fails with `status=226/NAMESPACE` without it.

### 2. Install the app (inside the container)

```sh
apt-get update && apt-get install -y git
git clone https://github.com/simoncoudenys/ReceiptScanner.git /root/ReceiptScanner
cd /root/ReceiptScanner
./deploy/install.sh
```

The installer installs `python3`, `poppler-utils` and `tesseract-ocr` (+ Dutch data), creates a `receiptscanner`
system user, copies the app to `/opt/receiptscanner` and starts the
`receiptscanner` systemd service on port **8000**.

Open `http://<container-ip>:8000` (find the IP with `ip -4 a show eth0`).

### Update

```sh
cd /root/ReceiptScanner && git pull && ./deploy/install.sh
```

### Manage

```sh
systemctl status receiptscanner
journalctl -u receiptscanner -f
```

Change the port with `systemctl edit receiptscanner`:

```ini
[Service]
Environment=RECEIPT_PORT=8080
```

The app has no login. Keep it on your LAN, or put it behind a reverse proxy
with authentication before exposing it to the internet.
