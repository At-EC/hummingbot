#!/usr/bin/env bash
# Install the current Hummingbot tree as the Apollo bot image and register
# pmm_mister_apollo with an existing Condor / hummingbot-api checkout.
#
# Safe by default: with no --yes it only prints what it would do.
# It does not change the hummingbot-api image.
#
# With --yes, each running bot container is recreated on this image.
# History stays on the existing data mount. Open orders are snapshotted
# before the old process is stopped, and the new process reloads them.
# A live bot (no paper connector) is left running unless --live is set.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${IMAGE:-hummingbot/hummingbot:apollo}"
BOTS_DIR="${CONDOR_BOTS_DIR:-/root/hummingbot-api/bots}"
API_CONTAINER="${CONDOR_API_CONTAINER:-hummingbot-api}"
CONFIRM=0
LIVE=0
SKIP_BOTS=0

usage() {
  cat <<EOF
Usage: scripts/install_apollo.sh [--dry-run] [--yes] [--live] [--skip-bots]

--dry-run    Print the plan and exit (this is the default)
--yes        Build the image, install the controller, and recreate running bots
--live       Allow recreate of bots whose connector is not a paper connector
--skip-bots  Install the image and controller only

Environment:
  IMAGE                 Image tag (default: hummingbot/hummingbot:apollo)
  CONDOR_BOTS_DIR       API bots directory (default: /root/hummingbot-api/bots)
  CONDOR_API_CONTAINER  API container name (default: hummingbot-api)

The hummingbot-api image is not changed. Bot history stays on the current
data mount. Open orders are written to data/apollo_kept_orders.json and
reloaded by the new container. The old process is stopped with SIGKILL after
its restart policy is turned off, so it cannot cancel those orders or start
again during the replace. A bot whose /home/hummingbot/conf directory is not
a mount is left running, because replacing it would drop its keys and config.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      CONFIRM=0
      shift
      ;;
    --yes)
      CONFIRM=1
      shift
      ;;
    --live)
      LIVE=1
      shift
      ;;
    --skip-bots)
      SKIP_BOTS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
done

CONTROLLER_SRC="$ROOT/controllers/generic/pmm_mister_apollo.py"
CONTROLLER_DST="$BOTS_DIR/controllers/generic/pmm_mister_apollo.py"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$BOTS_DIR/controllers/generic/apollo-backups"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

[[ -f "$CONTROLLER_SRC" ]] || die "missing $CONTROLLER_SRC"
[[ -f "$ROOT/Dockerfile" ]] || die "missing $ROOT/Dockerfile"
command -v docker >/dev/null 2>&1 || die "docker is not on PATH"
command -v python3 >/dev/null 2>&1 || die "python3 is not on PATH"

update_running_bots() {
  APPLY="$1" IMAGE="$IMAGE" API_CONTAINER="$API_CONTAINER" LIVE="$LIVE" STAMP="$STAMP" \
    python3 - <<'PY'
import json
import os
import sqlite3
import subprocess
import time
from hashlib import sha256
from pathlib import Path

apply = os.environ["APPLY"] == "1"
image = os.environ["IMAGE"]
api_container = os.environ["API_CONTAINER"]
allow_live = os.environ["LIVE"] == "1"
stamp = os.environ["STAMP"]
terminal = {
    "BuyOrderCompleted",
    "SellOrderCompleted",
    "OrderCancelled",
    "OrderExpired",
    "OrderFailure",
}
order_types = {"MARKET", "LIMIT", "LIMIT_MAKER"}


def run(args, check=True):
    result = subprocess.run(args, text=True, capture_output=True)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"{' '.join(args[:4])} failed: {detail}")
    return result


def image_id():
    result = run(["docker", "image", "inspect", "-f", "{{.Id}}", image], check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def bot_containers():
    names = run(["docker", "ps", "-q"]).stdout.split()
    found = []
    for container_id in names:
        raw = run(["docker", "inspect", container_id]).stdout
        info = json.loads(raw)[0]
        name = info["Name"].lstrip("/")
        if name == api_container or "gateway" in name.lower():
            continue
        mounts = info.get("Mounts") or []
        if any(mount.get("Destination") == "/home/hummingbot/data" for mount in mounts):
            found.append(info)
    return found


def mount_source(info, destination):
    for mount in info.get("Mounts") or []:
        if mount.get("Destination") == destination and mount.get("Source"):
            return mount["Source"]
    return ""


def controller_records(info):
    records = []
    # Only this bot's conf. A shared controllers directory holds other bots'
    # files and would make a paper bot look live, or the reverse.
    source = mount_source(info, "/home/hummingbot/conf")
    roots = [Path(source)] if source else []
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.yml"):
            if path in seen:
                continue
            seen.add(path)
            controller_id = ""
            connector = ""
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("id:") and not controller_id:
                    controller_id = stripped.split(":", 1)[1].strip().strip("'\"")
                elif stripped.startswith("connector_name:") and not connector:
                    connector = stripped.split(":", 1)[1].strip().strip("'\"")
            if controller_id:
                records.append((controller_id, connector))
    return records


def is_live(records):
    connectors = [connector for _, connector in records if connector]
    if not connectors:
        return True
    return any("paper" not in connector for connector in connectors)


def choose_controller(records, market):
    matches = []
    for controller_id, connector in records:
        if not controller_id or not connector or not market:
            continue
        if connector == market or connector == f"{market}_paper_trade" or market == f"{connector}_paper_trade":
            matches.append(controller_id)
    unique = list(dict.fromkeys(matches))
    if len(unique) == 1:
        return unique[0]
    if len({controller_id for controller_id, _ in records}) == 1:
        return records[0][0]
    return ""


def snapshot_orders(data_dir, records):
    database = Path(data_dir) / "hummingbot_trades.sqlite"
    orders = []
    if not database.is_file():
        return orders, f"no history database at {database}"
    uri = f"file:{database}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        return orders, f"could not read {database}: {exc}"
    try:
        rows = connection.execute(
            'SELECT id, market, symbol, order_type, amount, price, last_status, leverage, position, '
            '(SELECT status FROM OrderStatus WHERE order_id = "Order".id ORDER BY timestamp ASC LIMIT 1) '
            'FROM "Order"'
        ).fetchall()
    except sqlite3.Error as exc:
        connection.close()
        return orders, f"could not read orders from {database}: {exc}"
    connection.close()
    for order_id, market, symbol, order_type, amount, price, status, leverage, position, first_status in rows:
        if status in terminal or not order_id or not symbol or "-" not in str(symbol):
            continue
        side_source = first_status or status or ""
        if "Buy" in side_source:
            side = "BUY"
        elif "Sell" in side_source:
            side = "SELL"
        else:
            continue
        try:
            if float(amount) <= 0 or float(price) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        kind = order_type if order_type in order_types else "LIMIT"
        try:
            leverage_value = int(float(leverage or 1))
        except (TypeError, ValueError):
            leverage_value = 1
        orders.append({
            "controller_id": choose_controller(records, market or ""),
            "executor_id": "kept" + sha256(str(order_id).encode()).hexdigest()[:20],
            "connector_name": market,
            "trading_pair": symbol,
            "side": side,
            "order_type": kind,
            "price": str(price),
            "amount": str(amount),
            "leverage": max(leverage_value, 1),
            "position": position or "NIL",
            "order_id": order_id,
        })
    return orders, ""


def merge_orders(first, second):
    merged = {order["order_id"]: order for order in first}
    for order in second:
        merged[order["order_id"]] = order
    return list(merged.values())


def pair_orders(orders):
    """Attach a resting close order to the opposite entry it belongs to.

    A close order that is paired is not reloaded as its own position.
    """
    closes = [order for order in orders if order.get("position") == "CLOSE"]
    paired_close_ids = set()
    for close in closes:
        opposite = "SELL" if close["side"] == "BUY" else "BUY"
        best = None
        best_gap = None
        for entry in orders:
            if entry.get("position") == "CLOSE" or entry["order_id"] in paired_close_ids:
                continue
            if entry.get("take_profit_order_id"):
                continue
            if entry["trading_pair"] != close["trading_pair"] or entry["side"] != opposite:
                continue
            if entry.get("connector_name") != close.get("connector_name"):
                continue
            gap = abs(float(entry["price"]) - float(close["price"]))
            if best_gap is None or gap < best_gap:
                best = entry
                best_gap = gap
        if best is not None:
            best["take_profit_order_id"] = close["order_id"]
            paired_close_ids.add(close["order_id"])
    return [order for order in orders if order["order_id"] not in paired_close_ids]


def write_snapshot(data_dir, orders):
    target = Path(data_dir) / "apollo_kept_orders.json"
    temporary = target.with_suffix(".json.tmp")
    payload = {"version": 1, "orders": orders}
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, target)
    return target


def restart_policy(info):
    policy = (info.get("HostConfig") or {}).get("RestartPolicy") or {}
    name = policy.get("Name") or "no"
    try:
        maximum = int(policy.get("MaximumRetryCount") or 0)
    except (TypeError, ValueError):
        maximum = 0
    if name == "on-failure" and maximum > 0:
        return f"on-failure:{maximum}"
    return name


def set_restart(name, policy):
    return run(["docker", "update", f"--restart={policy}", name], check=False)


def run_args(info):
    name = info["Name"].lstrip("/")
    config = info.get("Config") or {}
    host = info.get("HostConfig") or {}
    args = ["docker", "run", "-d", "--name", name]
    if host.get("Privileged"):
        args.append("--privileged")
    restart = (host.get("RestartPolicy") or {}).get("Name") or ""
    if restart and restart != "no":
        args.extend(["--restart", restart])
    network = host.get("NetworkMode") or ""
    if network and network not in {"default"}:
        args.extend(["--network", network])
    for extra in host.get("ExtraHosts") or []:
        args.extend(["--add-host", extra])
    for dns in host.get("Dns") or []:
        args.extend(["--dns", dns])
    for mount in info.get("Mounts") or []:
        destination = mount.get("Destination")
        if not destination:
            continue
        if mount.get("Type") == "bind" and mount.get("Source"):
            spec = f"{mount['Source']}:{destination}"
        elif mount.get("Type") == "volume" and mount.get("Name"):
            spec = f"{mount['Name']}:{destination}"
        else:
            continue
        mode = mount.get("Mode") or ""
        if mode:
            spec = f"{spec}:{mode}"
        args.extend(["-v", spec])
    for container_port, bindings in (host.get("PortBindings") or {}).items():
        for binding in bindings or []:
            published = ""
            host_ip = binding.get("HostIp") or ""
            host_port = binding.get("HostPort") or ""
            if host_ip:
                published += host_ip + ":"
            if host_port:
                published += host_port + ":"
            published += container_port
            args.extend(["-p", published])
    # The new image supplies its own interpreter path. Copying the old PATH
    # can point the new process at libraries that are not in this image.
    for env in config.get("Env") or []:
        key = env.split("=", 1)[0]
        if key in {"PATH", "PYTHONPATH", "PYTHONHOME", "HOSTNAME"}:
            continue
        args.extend(["-e", env])
    workdir = config.get("WorkingDir") or ""
    if workdir:
        args.extend(["-w", workdir])
    for key, value in (config.get("Labels") or {}).items():
        if key.startswith(("com.docker.", "org.opencontainers.")):
            continue
        args.extend(["--label", f"{key}={value}"])
    entry = config.get("Entrypoint") or []
    if entry:
        args.extend(["--entrypoint", entry[0]])
    args.append(image)
    if len(entry) > 1:
        args.extend(entry[1:])
    args.extend(config.get("Cmd") or [])
    return args


def rollback(name, backup):
    if run(["docker", "inspect", backup], check=False).returncode != 0:
        raise RuntimeError(f"previous container {backup} is missing, so {name} was left in place")
    run(["docker", "rm", "-f", name], check=False)
    renamed = run(["docker", "rename", backup, name], check=False)
    if renamed.returncode != 0:
        raise RuntimeError(f"could not restore the previous container for {name}")
    started = run(["docker", "start", name], check=False)
    if started.returncode != 0:
        raise RuntimeError(f"could not start the previous container for {name}")


def wait_until_running(name):
    """Return True when the container stays running, False when it has exited."""
    deadline = time.time() + 15
    saw_running = False
    while time.time() < deadline:
        result = run(["docker", "inspect", "-f", "{{.State.Status}}", name], check=False)
        status = (result.stdout or "").strip()
        if status == "running":
            if saw_running:
                return True
            saw_running = True
            time.sleep(2)
            continue
        if status in {"exited", "dead"}:
            return False
        time.sleep(1)
    return False


def recreate(info, data_dir, restart):
    name = info["Name"].lstrip("/")
    backup = f"{name}.apollo-prev-{stamp}"
    if run(["docker", "inspect", backup], check=False).returncode == 0:
        backup = f"{backup}-{int(time.time())}"
    renamed = False
    try:
        run(["docker", "rename", name, backup])
        renamed = True
        run(run_args(info))
        if not wait_until_running(name):
            logs = run(["docker", "logs", "--tail", "40", name], check=False)
            detail = (logs.stdout or logs.stderr or "").strip()
            print(f"NEW CONTAINER FAILED {name}\n{detail}")
            raise RuntimeError(f"{name} did not stay running; the previous container will be started again")
    except Exception:
        if renamed:
            rollback(name, backup)
            set_restart(name, restart)
        raise
    print(f"RECREATED {name} on {image}")
    print(f"HISTORY {data_dir} is mounted again. Previous container kept as {backup}.")


target_id = image_id()
bots = bot_containers()
if not bots:
    print("No running bot containers with /home/hummingbot/data were found.")
    raise SystemExit(0)

failures = 0
skipped_live = 0
for info in bots:
    name = info["Name"].lstrip("/")
    current = info.get("Image") or ""
    data_dir = mount_source(info, "/home/hummingbot/data")
    conf_dir = mount_source(info, "/home/hummingbot/conf")
    records = controller_records(info)
    live = is_live(records)
    same_image = bool(target_id) and current == target_id
    print(f"BOT {name} data={data_dir or 'missing'} live={str(live).lower()} image_current={current[:19]}")
    if not data_dir:
        print(f"SKIP {name}: history mount /home/hummingbot/data has no host path")
        failures += 1
        continue
    if not conf_dir:
        print(f"SKIP {name}: /home/hummingbot/conf is not a mount, so a new container would lose keys and strategy config")
        failures += 1
        continue
    if same_image:
        print(f"SKIP {name}: already running {image}")
        continue
    if live and not allow_live:
        print(f"SKIP {name}: live bot. Re-run with --live to recreate it and keep its orders.")
        skipped_live += 1
        continue
    try:
        orders, warning = snapshot_orders(data_dir, records)
    except OSError as exc:
        print(f"SKIP {name}: could not read history: {exc}")
        failures += 1
        continue
    if warning.startswith("could not"):
        print(f"SKIP {name}: {warning}")
        failures += 1
        continue
    if warning:
        print(f"WARN {name}: {warning}")
    print(
        f"OPEN ORDERS {name}: {len(pair_orders([dict(order) for order in orders]))} "
        f"will be written to {data_dir}/apollo_kept_orders.json"
    )
    if not apply:
        print(f"WOULD disable restart, SIGKILL {name}, then start {image} with the same mounts, env, and network.")
        continue
    restart = restart_policy(info)
    updated = set_restart(name, "no")
    if updated.returncode != 0:
        print(f"SKIP {name}: could not disable restart, so it was left running")
        failures += 1
        continue
    killed = False
    try:
        print(f"STOP {name}: SIGKILL. A normal stop cancels open orders.")
        run(["docker", "kill", "--signal=KILL", name])
        killed = True
        later, later_warning = snapshot_orders(data_dir, records)
        if not later_warning.startswith("could not"):
            orders = merge_orders(orders, later)
        orders = pair_orders(orders)
        write_snapshot(data_dir, orders)
        print(f"OPEN ORDERS {name}: saved {len(orders)}")
        recreate(info, data_dir, restart)
    except Exception as exc:
        print(f"ERROR {name}: {exc}")
        if not killed:
            set_restart(name, restart)
        else:
            exists = run(["docker", "inspect", name], check=False).returncode == 0
            running = exists and run(
                ["docker", "inspect", "-f", "{{.State.Running}}", name], check=False
            ).stdout.strip() == "true"
            if exists and not running:
                run(["docker", "start", name], check=False)
                set_restart(name, restart)
                print(f"RESTORED {name} on its previous image.")
        failures += 1

if skipped_live:
    print(f"LIVE BOTS LEFT RUNNING: {skipped_live}. Re-run with --live to move them without cancelling orders.")
if not apply:
    print("Dry run only. No bot was stopped.")
    raise SystemExit(0)
raise SystemExit(1 if failures else 0)
PY
}

echo "Source:     $ROOT"
echo "Image:      $IMAGE"
echo "Controller: $CONTROLLER_DST"
echo "API:        $API_CONTAINER (checked only; its image is not changed)"

if [[ "$CONFIRM" -ne 1 ]]; then
  cat <<EOF

Dry run. No image will be built and no bot will be stopped.
Re-run with --yes to install. Add --live before touching a non-paper bot.

Would run:
  docker build -t $IMAGE $ROOT
  docker run --rm --entrypoint python $IMAGE -c '<import PMMisterApollo>'
  mkdir -p $(dirname "$CONTROLLER_DST")
  backup $CONTROLLER_DST to $BACKUP_DIR when it already exists
  cp $CONTROLLER_SRC $CONTROLLER_DST
EOF
  if [[ "$SKIP_BOTS" -eq 1 ]]; then
    echo "Would not recreate running bots (--skip-bots)."
  else
    update_running_bots 0
  fi
  exit 0
fi

[[ -d "$BOTS_DIR" ]] || die "bots directory not found: $BOTS_DIR"

echo "Building $IMAGE"
docker build -t "$IMAGE" "$ROOT"

echo "Checking the image can import Apollo"
docker run --rm --entrypoint python "$IMAGE" -c \
  'from controllers.generic.pmm_mister_apollo import PMMisterApollo; from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard; print(PMMisterApollo.__name__)'

mkdir -p "$(dirname "$CONTROLLER_DST")" "$BACKUP_DIR"
if [[ -f "$CONTROLLER_DST" ]]; then
  backup="$BACKUP_DIR/pmm_mister_apollo.py.$STAMP"
  cp -a "$CONTROLLER_DST" "$backup"
  echo "Backed up existing controller to $backup"
fi
cp -a "$CONTROLLER_SRC" "$CONTROLLER_DST"
echo "Installed $CONTROLLER_DST"

if docker ps --format '{{.Names}}' | grep -qx "$API_CONTAINER"; then
  docker exec "$API_CONTAINER" python -c \
    'from utils.file_system import fs_util; names=[f for f in fs_util.list_files("controllers/generic") if f.endswith(".py")]; print("CONTROLLER_PRESENT", "pmm_mister_apollo.py" in names)'
else
  echo "API container $API_CONTAINER is not running; skipped the catalog check."
fi

if [[ "$SKIP_BOTS" -eq 1 ]]; then
  cat <<EOF

Apollo is installed.
Image: $IMAGE
Controller: $CONTROLLER_DST

Running bots were not recreated. Re-run without --skip-bots to move them onto
this image while keeping their history mount and open orders.
The hummingbot-api image was not changed.
EOF
  exit 0
fi

echo "Updating running bots onto $IMAGE"
set +e
update_running_bots 1
status=$?
set -e
if [[ "$status" -ne 0 ]]; then
  die "one or more bots were not moved. History mounts were not removed."
fi

cat <<EOF

Apollo is installed. Each bot listed above was either recreated on $IMAGE or left running.
History stayed on each bot's existing data mount.
Open orders were saved to data/apollo_kept_orders.json and the new process reloads that file.
The hummingbot-api image was not changed.
EOF
