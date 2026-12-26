# Installing on a Raspberry Pi 5 (rootless Docker)

You need a Pi 5 with 8 GB, Raspberry Pi OS (64-bit), and an active cooler: a
split keeps all cores busy for minutes, and a hot Pi slows itself down.

## 1. Turn on memory limits

Raspberry Pi firmware starts the kernel with the memory cgroup disabled, so
Docker would silently ignore `mem_limit`. Add these two words to the end of the
single line in `/boot/firmware/cmdline.txt`, then reboot:

```bash
sudo cp /boot/firmware/cmdline.txt /boot/firmware/cmdline.txt.bak
sudo sed -i '1 s/$/ cgroup_enable=memory cgroup_memory=1/' /boot/firmware/cmdline.txt
sudo reboot
```

Afterwards, `cat /sys/fs/cgroup/cgroup.controllers` should list `memory`.

## 2. Let ordinary users set container limits

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' |
  sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
```

## 3. Install Docker

Follow Docker's apt repository steps for Debian, which also cover 64-bit
Raspberry Pi OS: <https://docs.docker.com/engine/install/debian/>. Then add the
rootless pieces and switch the system-wide (root) daemon off:

```bash
sudo apt install docker-ce-rootless-extras uidmap dbus-user-session systemd-container git
sudo systemctl disable --now docker.service docker.socket
sudo rm -f /var/run/docker.sock
```

## 4. Create the user that runs the app

A separate account with no sudo rights and no password login:

```bash
sudo adduser --disabled-password --gecos "" stems
sudo loginctl enable-linger stems          # its services start at boot
sudo machinectl shell stems@               # a proper login session as that user
```

In that shell:

```bash
dockerd-rootless-setuptool.sh install
systemctl --user enable --now docker
docker info | grep -E 'rootless|Cgroup'    # rootless, Cgroup Version: 2
```

## 5. Run Stem Splitter

Still as `stems`. The repository is private, so give git a
[fine-grained token](https://github.com/settings/personal-access-tokens) with
read access to it, or copy the folder over.

```bash
git clone https://github.com/GeorgeAndreouGA/stem-splitter.git
cd stem-splitter
cp .env.example .env && chmod 600 .env
nano .env                                  # set APP_PASSWORD and BASE_PATH
docker compose up -d --build               # first build downloads about 330 MB of models
./scripts/check-host.sh
```

## 6. Put nginx in front

Back as your own user:

```bash
sudo apt install nginx certbot python3-certbot-nginx
```

Then follow the comments at the top of
[`host_nginx.conf.example`](../host_nginx.conf.example). Allow only web traffic
through the firewall (and SSH if you use it).

## Measure your Pi

```bash
docker compose run --rm worker python -m app.benchmark
```

## Updating

```bash
git pull
docker compose build --pull
docker compose up -d
```

Keep the Pi itself patched too (`sudo apt update && sudo apt full-upgrade`, or
`unattended-upgrades`).

## Where the files are

Nowhere for long. Uploads and stems are held in memory (the
`stem-splitter_scratch` volume, `SCRATCH_SIZE`) and are wiped when the page that
added them is closed or refreshed. See
[what the server keeps](security.md#what-the-server-keeps). Step 1 matters for
this too: without the memory cgroup the containers may swap to the SD card.

If you installed a version that saved tracks to disk, delete them and take the
new settings:

```bash
docker compose down
docker volume rm stem-splitter_data
cp .env.example .env && chmod 600 .env     # then set APP_PASSWORD and BASE_PATH again
docker compose up -d --build
```
