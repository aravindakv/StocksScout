"""Adds and removes replicas of the running Compose project. Docker Compose has no autoscaler.

  python scripts/autoscale.py            run until Ctrl+C
  python scripts/autoscale.py --dry-run  only print the decisions

Gateway, screener and market data follow CPU use; the worker follows the length of the job queue. It runs on
the host, because a container that controls Docker would have full control of your computer.
"""

import argparse
import json
import math
import subprocess
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Policy:
    minimum: int
    maximum: int
    target: float  # CPU percent per replica, or waiting jobs per replica


POLICIES = {
    "gateway": Policy(2, 4, 60),
    "screener": Policy(2, 4, 60),
    "marketdata": Policy(1, 3, 60),
    "worker": Policy(1, 4, 2),
}
TOLERANCE = 0.1  # ignore deviations of less than 10%
CALM_CHECKS = 6  # scale in only after this many checks in a row agreed


def desired(policy: Policy, replicas: int, load_per_replica: float) -> int:
    """The formula of the Kubernetes Horizontal Pod Autoscaler: replicas * load / target."""
    ratio = load_per_replica / policy.target
    wanted = replicas if abs(ratio - 1) <= TOLERANCE else math.ceil(replicas * ratio)
    return max(policy.minimum, min(policy.maximum, wanted))


class Decider:
    """Scales out at once, and in only after a calm period, so that replicas do not flap."""

    def __init__(self) -> None:
        self.calm: dict[str, int] = {}

    def decide(self, service: str, replicas: int, load_per_replica: float) -> int:
        wanted = desired(POLICIES[service], replicas, load_per_replica)
        if wanted >= replicas:
            self.calm[service] = 0
            return wanted
        self.calm[service] = self.calm.get(service, 0) + 1
        if self.calm[service] < CALM_CHECKS:
            return replicas
        self.calm[service] = 0
        return replicas - 1  # one at a time


def compose(*args: str) -> str:
    done = subprocess.run(
        ["docker", "compose", *args], capture_output=True, text=True, check=True, timeout=300
    )
    return done.stdout


def running(service: str) -> list[str]:
    return compose("ps", "--status", "running", "--quiet", service).split()


def cpu_percent(ids: list[str]) -> float:
    done = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    values = [float(json.loads(line)["CPUPerc"].rstrip("%")) for line in done.stdout.splitlines()]
    return sum(values) / len(values)


def queue_depth() -> int:
    command = 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli xlen jobs:research'
    return int(compose("exec", "-T", "redis", "sh", "-c", command).strip())


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--interval", type=float, default=10)
    args = parser.parse_args()
    decider = Decider()
    while True:
        for service in POLICIES:
            try:
                ids = running(service)
                if not ids:
                    continue  # stopped on purpose, or still starting
                load = queue_depth() / len(ids) if service == "worker" else cpu_percent(ids)
                wanted = decider.decide(service, len(ids), load)
                if wanted != len(ids):
                    now = time.strftime("%H:%M:%S")
                    print(f"{now} {service}: load {load:.1f} per replica, {len(ids)} -> {wanted}", flush=True)
                    if not args.dry_run:
                        compose("scale", "--no-deps", f"{service}={wanted}")
            except (subprocess.SubprocessError, ValueError, ZeroDivisionError) as exc:
                print(f"{service}: skipped this check ({type(exc).__name__})", flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("stopped")
