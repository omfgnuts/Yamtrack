# Proxmox LXC for this fork

Creates an LXC that runs `ghcr.io/omfgnuts/yamtrack-omfgnuts` (this fork's `dev` branch, which is [upstream](https://github.com/FuzzyGrim/Yamtrack) `dev` plus this Proxmox setup, built by GitHub Actions on every push) together with Postgres and Redis in Docker. It runs on the [community-scripts](https://community-scripts.org/scripts/yamtrack) engine, so the prompts and the `update` command work like the official Yamtrack script. It can run next to an official Yamtrack LXC: each container has its own hostname, IP and data.

Run this in the Proxmox host shell:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/omfgnuts/Yamtrack/dev/proxmox/ct/yamtrack-omfgnuts.sh)"
```

## Image access

The container pulls the image without credentials, so the package must stay public. You can check the visibility in the [package settings](https://github.com/users/omfgnuts/packages/container/yamtrack-omfgnuts/settings).

## Pull errors

The installer and `update` retry a failed pull twice. If it still fails, the installation log shows Docker's error.

If the error contains `lookup ghcr.io on <ip>:53: no such host`, the container's DNS server, usually your router, stopped answering for `ghcr.io`. Unlike Docker Hub, `ghcr.io` has no IPv6 address. Some home routers then treat the name as missing for up to 15 minutes, so Postgres and Redis download fine but the Yamtrack image fails partway.

The fix is a different DNS server for the container. With DHCP, the container takes its DNS server from the router and ignores `var_ns`, so give it a static IP as well. Pick an unused address outside the router's DHCP range:

```bash
var_net=192.168.1.50/24 var_gateway=192.168.1.254 var_ns=1.1.1.1 bash -c "$(curl -fsSL https://raw.githubusercontent.com/omfgnuts/Yamtrack/dev/proxmox/ct/yamtrack-omfgnuts.sh)"
```

When the installer reports `DNS resolution failed`, the engine also offers "Retry with DNS override". That gets the install through, but DHCP restores the router's DNS server at the next restart.

For an existing container: in the Proxmox web UI, set its network device to a static IP and its DNS server to `1.1.1.1`, then restart it. Then update `URLS` in `/opt/yamtrack/.env` to the new IP and run `update`.

## Image tags

| You push         | Tags published               |
| ---------------- | ---------------------------- |
| `dev`            | `latest`, `dev`              |
| a `v*` tag       | `X.Y.Z`, `X.Y`, `X`, `latest` |

The About page shows the version as `<upstream tag>-<commits>-g<sha>-omfgnuts`, so you can tell the instances apart.

## Updating

Run `update` in the container console. It pulls the newest image for the configured tag and restarts the stack.

To switch to another tag, change `YAMTRACK_TAG` in `/opt/yamtrack/.env`, then run `update`.

`update` only replaces the images. It doesn't change `compose.yaml` or `.env`.

## Starting over with an empty database

This permanently deletes everything tracked in the container. Export a CSV from Yamtrack first if you want to import it again.

```bash
cd /opt/yamtrack && docker compose down -v && rm -rf db && update
```

The settings in `.env` stay. Create the account again, then import the CSV.

## Syncing with upstream

The fork is one commit on top of upstream, so a sync is a rebase:

```bash
git fetch upstream && git rebase upstream/dev && git push --force-with-lease origin dev
```

The push builds a new `latest` image. Run `update` in the container when the build is done.

## Files in the container

- `/opt/yamtrack/compose.yaml` - the Docker Compose stack
- `/opt/yamtrack/.env` - Yamtrack settings (generated `SECRET` and database password); add other [environment variables](../docs/env-variables.md) here. The installer sets `API_ENABLED` and `URLS`; the other two are optional:
    - `API_ENABLED=True` turns on the API, which is off by default
    - `URLS` must match the address you open Yamtrack at
    - `NOTIFICATION_ALLOWED_HOSTS` is needed to send notifications to a private address, such as a self-hosted ntfy or Gotify
    - `TRAKT_API` is your own Trakt client ID, needed for Trakt imports
- `/opt/yamtrack/db/` - Postgres data
