#!/usr/bin/env bash
# BEGIN FILETRUST INSTALL BANNER — from root singature.txt
filetrust_install_banner() {
  local banner_dir banner_version='unknown' banner_line
  banner_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -r "$banner_dir/VERSION" ]]; then
    IFS= read -r banner_version < "$banner_dir/VERSION" || [[ -n $banner_version ]]
    banner_version=${banner_version%$'\r'}
  fi
  cat <<'FILETRUST_BANNER_TOP'
███████╗██╗██╗     ███████╗████████╗██████╗ ██╗   ██╗███████╗████████╗
██╔════╝██║██║     ██╔════╝╚══██╔══╝██╔══██╗██║   ██║██╔════╝╚══██╔══╝
█████╗  ██║██║     █████╗     ██║   ██████╔╝██║   ██║███████╗   ██║
██╔══╝  ██║██║     ██╔══╝     ██║   ██╔══██╗██║   ██║╚════██║   ██║
██║     ██║███████╗███████╗   ██║   ██║  ██║╚██████╔╝███████║   ██║
╚═╝     ╚═╝╚══════╝╚══════╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝


Author: Ali Farahpoor
Company: Electra Sphere Innovations (ElectraSI.es)
Location: Barcelona, Spain
Contact: support@filetrust.io

FILETRUST_BANNER_TOP
  printf 'Version: %s %s\n' 'Reporter' "$banner_version"
  cat <<'FILETRUST_BANNER_BOTTOM'
Release Date: 26 October 2026

Documentation: https://docs.filetrust.io
Website: https://www.filetrust.io
FILETRUST_BANNER_BOTTOM
  printf '\n'
}
if [[ ${FILETRUST_INSTALL_BANNER_SHOWN:-0} != 1 ]]; then filetrust_install_banner; fi
unset -f filetrust_install_banner
# END FILETRUST INSTALL BANNER
#
# One-command setup for a FileTrust reporter.
#
#   ./install.sh             set up and keep it running: a service that starts
#                            with the machine and comes back if it ever stops
#   ./install.sh --no-service  set up only; you start it yourself
#   ./install.sh --user      install the service for this user rather than the
#                            machine (no root needed)
#   ./install.sh --rpc URL   the blockchain node to read and send through
#   ./install.sh --network-config URL
#                            read the chain address, the contract addresses and
#                            the contract ABIs from the network config service,
#                            e.g. --network-config http://1.2.3.4:8989/v1/network-config
#   ./install.sh --private-key KEY
#                            use a wallet you already have, instead of making
#                            a new one. Also read from the environment variable
#                            FILETRUST_REPORTER_KEY, which keeps it out of your
#                            shell history.
#   ./install.sh --dry-run   show what would happen, change nothing
#   ./install.sh --verbose   show every check, not only what needs doing
#
# A reporter watches the guardians. Each proof period it wakes once, finds the
# guardians that did not prove in time, and submits the penalty. Nobody has to
# let you do this: there is no registration and no stake, and the slash reward
# goes to whoever sent the transaction. What you do need is a wallet with
# enough native token to pay the gas.
#
# Give it a key you already have with --private-key, and it uses that account.
# Give it nothing and it makes a new one and prints the address -- a new wallet
# is empty, so put some native token in it before you start.

set +x
set -euo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$APP_DIR/.venv"
# Preserve all installer options when selecting the Docker backend.
DOCKER_MODE=""
DOCKER_ARGUMENTS=()
for option in "$@"; do
  case "$option" in
    --docker) DOCKER_MODE=docker ;;
    *) DOCKER_ARGUMENTS+=("$option") ;;
  esac
done
if [[ -n $DOCKER_MODE ]]; then
  if [[ $DOCKER_MODE == browser ]]; then DOCKER_ARGUMENTS=(--mode browser "${DOCKER_ARGUMENTS[@]}"); fi
  FILETRUST_INSTALL_BANNER_SHOWN=1 exec bash "$APP_DIR/docker.sh" install "${DOCKER_ARGUMENTS[@]}"
fi
SERVICE_NAME="filetrust-reporter"
WANT_SERVICE=1
PRIVATE_KEY="${FILETRUST_REPORTER_KEY:-}"
USER_UNIT=0
DRY_RUN=0
VERBOSE=0
RPC_URL=""
NETWORK_CONFIG_URL=""
OBSERVE=0
IMPORT_WALLET=0
NODE_PORT=""
NODE_HOST=""
PUBLIC_URL=""

INSTALL_ARGUMENTS=("$@")
while [ $# -gt 0 ]; do
  case "$1" in
    --observe) OBSERVE=1 ;;
    --import-wallet) IMPORT_WALLET=1 ;;
    --service) WANT_SERVICE=1 ;;
    --no-service) WANT_SERVICE=0 ;;
    --user) USER_UNIT=1 ;;
    --private-key) echo "Use --import-wallet for hidden input; private keys are not accepted as command arguments." >&2; exit 2 ;;
    --rpc) shift; RPC_URL="${1:-}" ;;
    --network-config) shift; NETWORK_CONFIG_URL="${1:-}" ;;
    --dry-run) DRY_RUN=1 ;;
    --verbose|-v) VERBOSE=1 ;;
    -h|--help) printf '%s\n' "Usage: bash install.sh [options]" "Native: --no-service --user --network-config URL --rpc URL --import-wallet --observe" "Docker: bash docker.sh install" "Uninstall: python3 uninstall.py [--purge]"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
step() { [ "$VERBOSE" = 1 ] && say "$*"; return 0; }
note() { [ "$VERBOSE" = 1 ] && printf '%s\n' "$*"; return 0; }
warn() { printf '\033[33m%s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

if [ "$DRY_RUN" = 0 ]; then
  source "$APP_DIR/package_prerequisites.sh"
  filetrust_prerequisites 0 || die "Missing operating-system prerequisites"
  if [ "$WANT_SERVICE" = 1 ] && [ "$USER_UNIT" = 0 ] && [ "$EUID" = 0 ] && [ "${FILETRUST_CONTAINER:-0}" != 1 ] && [ "${FILETRUST_NATIVE_INSTALLED:-0}" != 1 ]; then
    python3 "$APP_DIR/ft_package.py" native-deploy "${INSTALL_ARGUMENTS[@]}"
    exit $?
  fi
fi

# ── Python and its packages ──────────────────────────────────────────────────
step "Checking Python"
command -v python3 >/dev/null 2>&1 || die \
  "python3 is not installed. Install it with your package manager and run this again."
PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 10) else 0)')"
[ "$PY_OK" = 1 ] || die "Python 3.10 or newer is needed. This machine has $(python3 -V 2>&1)."
if [ "$DRY_RUN" = 0 ]; then
  python3 "$APP_DIR/ft_update_bootstrap.py" --installer-check
  command -v flock >/dev/null || die "Install util-linux (flock), then run this installer again."
  exec 9< "$APP_DIR/.filetrust-updates/update.lock"
  flock -n 9 || die "An update or another installer is running."
  exec 8< "$APP_DIR/.filetrust-updates/run.lock"
  flock -n 8 || die "Stop the reporter after its current work before installing."
fi

if [ "$DRY_RUN" = 1 ]; then
  note "  would create $VENV and install requirements.txt"
elif [ "${FILETRUST_CONTAINER:-0}" = 1 ]; then
  "$VENV/bin/python" -m pip check || die "Container dependencies are incomplete"
else
  say "Installing Python packages"
  if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv "$VENV" 2>/dev/null || die \
      "Could not create a virtual environment. On Debian or Ubuntu: apt install python3-venv"
    say "Python packages"
    echo "  created a virtual environment in .venv"
  fi
  "$VENV/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
  if ! "$VENV/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"; then
    die "Installing the Python packages failed. The output above says why."
  fi
  "$VENV/bin/python" -m pip check || die "Python dependencies are inconsistent"
  note "  packages are up to date"
fi

# ── Your settings file ───────────────────────────────────────────────────────
if [ "$DRY_RUN" = 0 ]; then
  python3 "$APP_DIR/ft_update_bootstrap.py"
fi
step "Checking your settings file"
DEFAULT_CONFIG="$APP_DIR/config.default.json"
CONFIG="$APP_DIR/config.json"
if [ "$DRY_RUN" = 1 ]; then
  note "  would create or update config.json"
elif [ ! -f "$DEFAULT_CONFIG" ]; then
  note "  this copy ships config.json directly; nothing to merge"
elif [ ! -f "$CONFIG" ]; then
  cp "$DEFAULT_CONFIG" "$CONFIG"
  chmod 600 "$CONFIG" 2>/dev/null || true
  say "Your settings file"
  echo "  created config.json from the shipped defaults"
else
  FT_CONFIG="$CONFIG" FT_DEFAULT="$DEFAULT_CONFIG" python3 <<'SETTINGS_MERGE'
import json, os
from pathlib import Path

mine = Path(os.environ["FT_CONFIG"])
shipped = Path(os.environ["FT_DEFAULT"])
# Your wallet. It is never in the shipped defaults, and the tidy-up below must
# never take it out of your copy: losing it loses the account the rewards are
# paid to.
KEEP_ALWAYS = ("reporter_address", "reporter_private_key")
try:
    current = json.loads(mine.read_text(encoding="utf-8"))
    defaults = json.loads(shipped.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    print(f"  could not read the settings files ({exc}); leaving yours alone")
    raise SystemExit(0)

def is_heading(key):
    # Section titles, not settings. Counting them would tell you that five
    # settings had appeared when nothing of yours had changed at all.
    return key.startswith("##")

added = [k for k in defaults if k not in current and not is_heading(k)]
removed = [k for k in current
           if k not in defaults and k not in KEEP_ALWAYS and not is_heading(k)]
rewritten = [k for k in current if is_heading(k) and k not in defaults]
if not added and not removed and not rewritten:
    raise SystemExit(0)
merged = {key: current.get(key, value) for key, value in defaults.items()}
for key in KEEP_ALWAYS:
    if key in current:
        merged[key] = current[key]
mine.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
if added:
    print(f"  added {len(added)} new setting(s): " + ", ".join(added[:4]))
if removed:
    print(f"  removed {len(removed)} setting(s) the reporter no longer reads")
SETTINGS_MERGE
fi

if [ "$DRY_RUN" = 0 ] && [ -n "$RPC_URL" ]; then
  FT_CONFIG="$CONFIG" FT_RPC="$RPC_URL" python3 - <<'APPLY_RPC'
import json, os
from pathlib import Path
path = Path(os.environ["FT_CONFIG"])
config = json.loads(path.read_text(encoding="utf-8"))
config["rpc_url"] = os.environ["FT_RPC"]
path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
print(f"  reading the chain from {os.environ['FT_RPC']}")
APPLY_RPC
fi

mkdir -p "$APP_DIR/logs"

# ── Current validated network settings ───────────────────────────────────────
if [ "$DRY_RUN" = 0 ]; then
  FT_DIR="$APP_DIR" FT_URL="$NETWORK_CONFIG_URL" "$VENV/bin/python" - <<'CONFIG_SOURCE'
import os,sys
from pathlib import Path
base=Path(os.environ['FT_DIR']);sys.path.insert(0,str(base))
from ft_network_config import read,atomic,https
cfg=read(base/'config.json');cfg['network_config_url']=https(os.environ['FT_URL'] or cfg.get('network_config_url') or 'https://config.filetrust.io/v1/network-config');atomic(base/'config.json',cfg)
CONFIG_SOURCE
  FILETRUST_NETWORK_INSTALL_LOCK_FD=8 "$VENV/bin/python" "$APP_DIR/network-config.py" bootstrap --home "$APP_DIR" || die "Current network settings could not be validated. Retry installation; completed work is retained."
fi

# ── Your wallet ──────────────────────────────────────────────────────────────
# The reward for a penalty goes to whoever sent the transaction, so this key is
# the account that earns. Yours if you have one, a new one if you do not. The
# shipped defaults carry none: a key in a public repository is a key everyone
# has, and the first person to use it is the only one who gets paid.
#
# The file is set to 0600 -- your account can read it, nobody else on the
# machine can. It is deliberately not locked with a passphrase: a reporter has
# to start again after a reboot with nobody there to type one, and a secret
# this machine can unlock on its own is a secret this machine is keeping.
if [ "$IMPORT_WALLET" = 1 ]; then
  [ -t 0 ] || die "Wallet import requires a terminal for hidden input"
  IFS= read -r -s -p 'Wallet private key (hidden): ' PRIVATE_KEY; printf '\n'
fi
if [ "$OBSERVE" = 1 ] && [ "$DRY_RUN" = 0 ]; then
  FT_CONFIG="$CONFIG" "$VENV/bin/python" - <<'OBSERVE_MODE'
import json,os
from pathlib import Path
p=Path(os.environ['FT_CONFIG']);d=json.loads(p.read_text());d['dry_run']=True;p.write_text(json.dumps(d,indent=2)+'\n');p.chmod(0o600)
OBSERVE_MODE
fi
WALLET_ADDRESS=""
WALLET_IS_NEW=0
if [ "$DRY_RUN" = 0 ]; then
  step "Checking you have a wallet"
  WALLET_OUT="$(FT_CONFIG="$CONFIG" FT_KEY="$PRIVATE_KEY" "$VENV/bin/python" - <<'WALLET'
import json, os, sys
from pathlib import Path

path = Path(os.environ["FT_CONFIG"])
config = json.loads(path.read_text(encoding="utf-8"))
given = str(os.environ.get("FT_KEY") or "").strip()
have = str(config.get("reporter_private_key") or "").strip()

if given and have:
    try:
        from eth_account import Account
        if Account.from_key(given).address.lower() != Account.from_key(have).address.lower():
            print('error this installation already has another wallet; no identity changed')
            raise SystemExit(0)
    except Exception:
        print('error wallet input is invalid; existing identity retained')
        raise SystemExit(0)

if not given and have:
    try:
        from eth_account import Account
        account=Account.from_key(have)
        if config.get('reporter_address') and config['reporter_address'].lower()!=account.address.lower():raise ValueError()
        print('existing '+account.address)
    except Exception:
        print('error saved wallet is invalid; restore its matching configuration backup')
    raise SystemExit(0)

try:
    from eth_account import Account
except Exception as exc:
    print(f"error eth_account is not available ({exc})")
    raise SystemExit(0)

if given:
    key = given if given.startswith("0x") else "0x" + given
    try:
        account = Account.from_key(key)
    except Exception as exc:
        print("error that is not a usable private key; nothing changed")
        raise SystemExit(0)
    state = "yours"
else:
    account = Account.create()
    key = account.key.hex()
    key = key if key.startswith("0x") else "0x" + key
    state = "new"

config["reporter_private_key"] = key
config["reporter_address"] = account.address
path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
os.chmod(path, 0o600)
print(f"{state} {account.address}")
WALLET
)"
  case "$WALLET_OUT" in
    error\ *) die "  ${WALLET_OUT#error }" ;;
    new\ *)   WALLET_ADDRESS="${WALLET_OUT#new }";   WALLET_IS_NEW=1 ;;
    yours\ *) WALLET_ADDRESS="${WALLET_OUT#yours }" ;;
    existing\ *) WALLET_ADDRESS="${WALLET_OUT#existing }" ;;
  esac
  if [ -n "$WALLET_ADDRESS" ]; then
    say "Your wallet"
    if [ "$WALLET_IS_NEW" = 1 ]; then
      echo "  made one for you"
    else
      echo "  using the key you gave"
    fi
    echo "      $WALLET_ADDRESS"
    echo "  config.json is readable by your account only (0600)"
  fi
fi

# ── Keeping it running ───────────────────────────────────────────────────────
if [ "$WANT_SERVICE" = 1 ] && ! command -v systemctl >/dev/null 2>&1; then
  warn "  this machine has no systemd, so nothing can start it for you."
  warn "  start it yourself with: $VENV/bin/python $APP_DIR/reporter.py"
  WANT_SERVICE=0
fi

install_unit() {
  # $1 unit name, $2 Description, $3 the script to run
  local name="$1" description="$2" script="$3" target path body run_as=""
  if [ "$USER_UNIT" = 1 ]; then target="default.target"; else target="multi-user.target"; fi
  if [ "$USER_UNIT" = 0 ]; then
    # A machine-wide unit installed by root would also run as root, and then
    # write its logs and its state into a directory somebody else owns.
    local owner group
    owner="$(stat -c '%U' "$APP_DIR" 2>/dev/null || true)"
    group="$(stat -c '%G' "$APP_DIR" 2>/dev/null || true)"
    if [ -n "${owner:-}" ] && [ "$owner" != "root" ]; then
      run_as="User=$owner
Group=$group"
    fi
  fi
  body="[Unit]
Description=$description
Documentation=https://github.com/FileTrust/Reporter
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
${run_as:+$run_as
}WorkingDirectory=$APP_DIR
ExecStart=$VENV/bin/python -u $APP_DIR/$script
Restart=always
RestartSec=5
TimeoutStopSec=infinity
SendSIGKILL=no
KillMode=mixed
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=$target
"
  if [ "$USER_UNIT" = 1 ]; then
    path="$HOME/.config/systemd/user/$name.service"
    if [ "$DRY_RUN" = 1 ]; then note "  would write $path, enable it, and enable lingering"; return 0; fi
    mkdir -p "$(dirname "$path")"
    printf '%s' "$body" > "$path"
    systemctl --user daemon-reload
    systemctl --user enable "$name" >/dev/null 2>&1 \
      || warn "  could not enable $name; see: systemctl --user status $name"
    # Without this it stops the moment you log out and does not come back at
    # boot, which looks exactly like it was never installed.
    if command -v loginctl >/dev/null 2>&1; then
      loginctl enable-linger "$USER" >/dev/null 2>&1 \
        || sudo loginctl enable-linger "$USER" >/dev/null 2>&1 \
        || warn "  could not enable lingering; it will stop when you log out."
    fi
    echo "  $name installed for $USER, enabled for boot; start it explicitly when ready"
  else
    path="/etc/systemd/system/$name.service"
    if [ "$DRY_RUN" = 1 ]; then note "  would write $path and enable it"; return 0; fi
    if [ "$(id -u)" = 0 ]; then
      printf '%s' "$body" > "$path"
      systemctl daemon-reload
      systemctl enable "$name" >/dev/null 2>&1 \
        || warn "  could not enable $name; see: systemctl status $name"
    elif command -v sudo >/dev/null 2>&1; then
      # -n: never stop at a password prompt. Running under a launcher there is
      # nobody to type one, and a prompt waiting on a closed stdin reads as a
      # hang rather than as "this account cannot install a system service".
      printf '%s' "$body" | sudo -n tee "$path" >/dev/null 2>&1 \
        && sudo -n systemctl daemon-reload \
        && sudo -n systemctl enable "$name" >/dev/null 2>&1 \
        || true
    else
      warn "  installing a machine-wide service needs root. Run this again as"
      warn "  root, or with --user to install it for $USER only."
      return 1
    fi
    # Say it is installed only if it is. This branch used to print success
    # whatever sudo did, so an install that never wrote the unit still
    # reported "installed, starts at boot" -- and nothing started at boot.
    if [ -f "$path" ]; then
      echo "  $name installed, enabled for boot; start it explicitly when ready"
    else
      warn "  $name was NOT installed: writing $path needs root, and this"
      warn "  account could not get it. Run this again as root, or use --user."
      return 1
    fi
  fi
}

if [ "$WANT_SERVICE" = 1 ]; then
  say "Service"
  install_unit "$SERVICE_NAME" "FileTrust reporter" "reporter.py" || WANT_SERVICE=0
fi

say "Done"
if [ "$WALLET_IS_NEW" = 1 ]; then
  warn "  This wallet is empty. Put some native token in it before it can do"
  warn "  anything: every penalty transaction costs gas, and an empty wallet"
  warn "  fails each time."
  warn "      $WALLET_ADDRESS"
fi
if [ "$WANT_SERVICE" = 1 ] && [ "$USER_UNIT" = 1 ]; then
  echo "      systemctl --user status $SERVICE_NAME"
  echo "      journalctl --user -u $SERVICE_NAME -f"
elif [ "$WANT_SERVICE" = 1 ]; then
  echo "      systemctl status $SERVICE_NAME"
  echo "      journalctl -u $SERVICE_NAME -f"
else
  echo "      $VENV/bin/python $APP_DIR/reporter.py"
fi
echo "      tail -f $APP_DIR/logs/reporter.log"

if [ "$DRY_RUN" = 0 ] && [ "$WANT_SERVICE" = 1 ]; then echo "Installed but not started. Start with systemctl start $SERVICE_NAME (add --user for a user service)."; fi
