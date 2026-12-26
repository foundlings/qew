"""Five paired local HTTP measurements. Run python3 -m tests.measure_targeted_reads."""

import json
import os
import statistics
import time
from dataclasses import replace
from unittest.mock import patch

from tests.test_targeted_reads_walk import ENV, FakeGitHub, World
from qew import cmd_sync, ledger_config


def measure() -> None:
    fake = FakeGitHub().start()
    try:
        mirror = f'\n[[mirror]]\nforge = "github"\nrepo = "{fake.repo_url}"\napi = "{fake.api}"\nforge_retries = 0\n'
        world = World(mirror, schema="9")
        try:
            plan = [{"title": f"Count {n}"} for n in range(32)]
            created = world.run("create", "--from-file", "-", "--json", stdin=json.dumps(plan))
            created.check_returncode()
            ids = sorted(json.loads(created.stdout)["created"].values())
            world.run("sync", "--all", env=ENV).check_returncode()
            config = ledger_config.load(world.code)
            fake.delay = 0.05
            before = [world.events(item) for item in ids]
            for size in (1, 32):
                samples: dict[int, list[float]] = {1: [], 4: []}
                for pair in range(5):
                    for workers in ((1, 4) if pair % 2 == 0 else (4, 1)):
                        selected = replace(config, replication=replace(config.replication, forge_concurrency=workers))
                        fake.requests.clear()
                        fake.max_inflight = 0
                        start = time.perf_counter()
                        cmd_sync.sync_command(selected, None, ids[:size], False)
                        elapsed = time.perf_counter() - start
                        print(size, workers, pair, round(elapsed, 4), len(fake.requests), fake.max_inflight, flush=True)
                        if len(fake.requests) != size or any(m != "GET" for m, _, _ in fake.requests):
                            raise AssertionError(fake.requests)
                        if before != [world.events(item) for item in ids]:
                            raise AssertionError("steady state changed")
                        samples[workers].append(elapsed)
                serial, parallel = (statistics.median(samples[k]) for k in (1, 4))
                print(f"{size} items, medians {serial:.4f}s and {parallel:.4f}s, reduction {1 - parallel / serial:.1%}")
        finally:
            world.close()
    finally:
        fake.stop()


if __name__ == "__main__":
    with patch.dict(os.environ, {**ENV, "QEW_ACTOR": "tester"}):
        measure()
