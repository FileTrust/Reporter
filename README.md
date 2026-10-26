# FileTrust Reporter

A reporter watches the guardians. Once per proof period it wakes, finds the
guardians that did not prove in time, and submits the penalty.

Nobody has to let you do this. There is no registration and no stake. Each
penalty is taken from the lazy guardian's own stake: 10% of it is paid to
whoever sent the transaction, and 90% goes to the protocol treasury. A guardian
that reports its own miss gets none of it back — the treasury gets it all.
What you need is a wallet with enough native token to pay gas.

## Installation

```bash
git clone https://github.com/FileTrust/Reporter.git
cd Reporter
sudo bash install.sh --observe
```

The system installer checks missing OS prerequisites, installs under
`/opt/filetrust-reporter`, creates the unprivileged `ftreporter` service account,
and fetches current contract addresses and ABIs over HTTPS from
`https://config.filetrust.io/v1/network-config`. It creates a new identity only
when none exists. Reinstallation preserves the existing identity and settings.
The service is enabled for reboot but **not started during installation**.
Review settings before starting it:

```bash
sudo systemctl start filetrust-reporter
sudo systemctl status filetrust-reporter
sudo journalctl -u filetrust-reporter -f
sudo systemctl stop filetrust-reporter
sudo systemctl restart filetrust-reporter
```

`journalctl` follows the service's activity and errors. Start/stop/restart
preserve the identity and saved state. Installation also supports `--user` for
a user service, or `--no-service` to run from the source checkout. Use
`bash install.sh --help` for the options.

Native installation requires Linux with Python 3.10 or later; the service
commands require systemd. Missing prerequisites are installed automatically on
Debian/Ubuntu. Other distributions may need their corresponding OS packages.
Docker provides Debian 12 with Python 3.11 and does not require host Python.

## Docker

Install [Docker Engine and its Compose plugin](https://docs.docker.com/engine/install/),
then:

```bash
bash docker.sh install --observe
bash docker.sh start
bash docker.sh status
bash docker.sh logs
bash docker.sh stop
bash docker.sh restart
```

This is a headless service; there is no browser or desktop interface. The
supported Docker host is Linux x86_64. Docker uses host networking; choose an
unused port for Discovery. The application's identity, settings and state stay
in its own named `app` volume. Native and Docker installations have separate
state and do not share identities automatically.

While repositories/releases are private, sign in with `gh auth login` before
installation. Public access needs no GitHub login. Setup credentials are passed
through a private temporary input and are not baked into the image.

```bash
bash docker.sh doctor
bash docker.sh check
bash docker.sh network-config check
# Review changes, then apply only while stopped:
bash docker.sh stop
bash docker.sh network-config apply
bash docker.sh start

# Update from the current source checkout:
git pull --ff-only
bash docker.sh update
# Restore previous image/code if needed:
# bash docker.sh rollback
```

Stop/restart and image replacement retain the wallet, identity, settings and
data. Stop waits for current work instead of force-killing it. A separate
`FILETRUST_DOCKER_PROJECT` gives another installation its own volume and
container; keep the same project name for every later command.

## Removal

```bash
# Remove the native runtime/service, keeping identity and settings:
sudo python3 /opt/filetrust-reporter/uninstall.py
# Also purge this native installation's managed state (asks for DELETE):
sudo python3 /opt/filetrust-reporter/uninstall.py --purge

# Remove the Docker container, keeping its volume:
bash docker.sh uninstall
# Also delete this Docker installation's managed volume (asks for DELETE):
bash docker.sh uninstall --purge
```

For user services, run the native uninstaller without sudo and add `--user`.
Source files, shared tools, external files and inactive service accounts are
kept. Back up the identity and retire network duties before purging.

## Your wallet

With `--import-wallet`, installation asks for an existing private key using
hidden input. Without it, a fresh installation generates a new wallet and
prints only its address. An existing saved wallet is kept; it is never silently
replaced. Fund a new wallet before enabling transactions.

The example above uses `--observe`: it watches without sending transactions.
After review and funding, set `dry_run` to `false` in the installed config
before starting normal operation. Omit `--observe` during a fresh installation
to keep the configured transaction mode.

The key is kept in `config.json`, set to `0600`: your account can read it,
nobody else on the machine can. It is not locked with a passphrase on purpose
— the reporter has to start again after a reboot with nobody there to type
one, so a passphrase this machine could unlock by itself would protect
nothing.

## Settings

`config.json` holds only what a reporter reads: the chain and your wallet,
the two contracts it watches, how much of the work you take, and where files
go. Lines beginning `##` are section titles, not settings.

### Taking a share of the work

`range_start` and `range_end` are your slice of the guardian address space,
from `0.0` to `1.0`. One reporter alone takes all of it. Several split it:

```json
"range_start": 0.0,  "range_end": 0.5     // this reporter
"range_start": 0.5,  "range_end": 1.0     // somebody else's
```

Two reporters covering the same slice is not an error. Each missed epoch is
charged once, and the reporter leaves out guardians that are already charged,
so the second reporter normally sends nothing for them; if both send at the
same moment, the later transaction charges nothing and only costs its gas.
Slices are how you avoid that. On a contract without `getEpochOutcome`
(deployed before that check existed) the reporter cannot see what is already
charged, so keep slices apart there.

`dry_run: true` finds the lazy guardians and sends nothing, which is the
honest way to watch it work before you fund anything.

### Who gets reported

A guardian is reported for an epoch when it had a proof obligation, has no
valid proof for that epoch, and still owes part of the penalty. A proof that
failed verification counts as no proof. The reporter reads all of this from
the contract's `getEpochOutcome` view, for free, before it sends anything.

On a contract deployed before that view existed, the reporter falls back to
the older rule, where any submitted proof counts, valid or not. That
contract's penalty call skips such guardians anyway. The log says once per
cycle when this happens.

## Running it yourself

```bash
.venv/bin/python reporter.py
```

It runs until stopped. Environment variables override the settings file for
one run:

```bash
REPORTER_DRY_RUN=1 .venv/bin/python reporter.py
REPORTER_RANGE_START=0.0 REPORTER_RANGE_END=0.5 .venv/bin/python reporter.py
```

## What it writes

- `logs/reporter.log` — what it did and why.
- `logs/reporter_transactions.jsonl` — one line per transaction sent. This is
  the record to read when you want to know what it actually did on chain.

Logs rotate by size and are deleted by age; `log_max_mb`, `log_keep_days` and
`log_max_total_mb` set the limits.


## Signed native application updates

The native service checks signed release metadata at startup and about daily.
Checks notify only; the operator chooses whether to prepare and apply a
compatible release. Use the installed application's environment:

```bash
cd /opt/filetrust-reporter
sudo .venv/bin/python update.py --check
sudo .venv/bin/python upgrade.py prepare
sudo .venv/bin/python upgrade.py apply --service
```

Use sudo for a system service; user services add `--user-service`. Stop and
update checks preserve identities and working data. Docker uses `docker.sh
update` and `rollback` instead of the native environment updater.

## Network settings updates

Code releases and network settings are checked separately. The node checks for
network changes daily alongside code update checks. Checks only notify; they
never change contracts, ABIs, storage allocation, identities or running work.
A normal restart uses the saved settings.

```sh
python3 network-config.py check
python3 network-config.py status
```

Review the reported changes. Stop the node normally before applying:

```sh
python3 network-config.py apply
# Start the node again using its usual service or launcher command.
```

Use the installed application's Python environment and the account that owns its
settings (or sudo where required). Public Guardian and Vaultkeeper commands use
their installed state directories by default; `--home PATH` selects another node.
Application and proof-artifact compatibility checks remain mandatory. If a change
requires a new application or signed artifact release, install that release first.
To undo the last settings activation while stopped:

```sh
python3 network-config.py rollback
```

Previous settings and ABI generations are retained in the node's private
`.network-updates` directory. Wallets, transport keys, shares, pieces and capacity
state are preserved. Failed checks keep the last working settings. User-selected
Discovery peers remain unchanged; `network_config_manage_discovery: true` opts
into managing that list from the network service.
