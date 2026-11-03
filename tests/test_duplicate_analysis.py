"""Duplicate analysis is complete, honest when it is not, and off the event loop (F21).

The near-duplicate pass compared every pHash with every other on the request's
event loop: ten thousand rows held every other request for seconds, and above
20,000 rows it returned no near-duplicates at all without saying so.
"""

import asyncio
import os
import random
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-duplicates-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import httpx

import app.core.catalog as catalog_module
import app.main as main
from app.core.catalog import PHASH_FRAME_DECIMAL, PHASH_SPRITE_HEX, Catalog

HASH_BITS = 64
SIMILAR_BITS = catalog_module._PHASH_HAMMING_MAX
SLOW_ANALYSIS_SECONDS = 1.0


def row(index, value, algorithm=PHASH_SPRITE_HEX, oshash=None):
    text = format(value, "016x") if algorithm == PHASH_SPRITE_HEX else str(value)
    return {"path": f"/m/{index}", "oshash": oshash or f"o{index}", "phash": text,
            "phash_algorithm": algorithm, "size": index}


def flip(value, bits, generator):
    for bit in generator.sample(range(HASH_BITS), bits):
        value ^= 1 << bit
    return value


def exhaustive_clusters(rows):
    """The original pairwise comparison, as the reference answer."""
    clusters = []
    for algorithm in {r["phash_algorithm"] for r in rows}:
        base = 16 if algorithm == PHASH_SPRITE_HEX else 10
        items = [(r["path"], r["oshash"], int(r["phash"], base)) for r in rows
                 if r["phash_algorithm"] == algorithm]
        parent = list(range(len(items)))

        def find(index):
            while parent[index] != index:
                index = parent[index]
            return index

        for first in range(len(items)):
            for second in range(first + 1, len(items)):
                if bin(items[first][2] ^ items[second][2]).count("1") <= SIMILAR_BITS:
                    parent[find(second)] = find(first)
        members = {}
        for index in range(len(items)):
            members.setdefault(find(index), []).append(index)
        for group in members.values():
            if len({items[m][1] for m in group}) > 1:
                clusters.append(frozenset(items[m][0] for m in group))
    return set(clusters)


def found_clusters(groups):
    return {frozenset(group["paths"]) for group in groups}


class NearDuplicateSearchTest(unittest.TestCase):
    def library(self, seed, scenes, copies_per_scene):
        generator = random.Random(seed)
        rows = []
        for _ in range(scenes):
            original = generator.getrandbits(HASH_BITS)
            for _ in range(copies_per_scene):
                distance = generator.choice([0, 1, SIMILAR_BITS - 1, SIMILAR_BITS, SIMILAR_BITS + 1, 20])
                rows.append(row(len(rows), flip(original, distance, generator)))
        return rows

    def test_matches_the_exhaustive_comparison(self):
        for seed in range(12):
            rows = self.library(seed, scenes=25, copies_per_scene=4)
            rows += [row(len(rows) + index, int(r["phash"], 16) ^ 1, PHASH_FRAME_DECIMAL)
                     for index, r in enumerate(rows[:30])]
            groups, complete = Catalog._phash_groups(rows)
            self.assertTrue(complete)
            self.assertEqual(found_clusters(groups), exhaustive_clusters(rows), f"seed {seed}")

    def test_the_similarity_boundary_is_exact(self):
        generator = random.Random(7)
        original = generator.getrandbits(HASH_BITS)
        at_limit = flip(original, SIMILAR_BITS, generator)
        past_limit = flip(original, SIMILAR_BITS + 1, generator)
        groups, _ = Catalog._phash_groups([row(0, original), row(1, at_limit)])
        self.assertEqual(len(groups), 1)
        groups, _ = Catalog._phash_groups([row(0, original), row(1, past_limit)])
        self.assertEqual(groups, [])

    def test_exact_copies_alone_are_left_to_the_oshash_pass(self):
        groups, complete = Catalog._phash_groups([row(0, 5, oshash="same"), row(1, 5, oshash="same")])
        self.assertEqual((groups, complete), ([], True))

    def test_values_that_are_not_a_64_bit_hash_are_ignored(self):
        rows = [row(0, 9), row(1, 9 ^ 1)]
        rows += [dict(row(2, 0), phash="-9"), dict(row(3, 0), phash="1" + "0" * 16)]
        groups, _ = Catalog._phash_groups(rows)
        self.assertEqual(found_clusters(groups), {frozenset({"/m/0", "/m/1"})})

    def test_a_library_past_the_old_cap_still_gets_its_near_duplicates(self):
        rows = self.library(seed=99, scenes=20_001 // 3 + 1, copies_per_scene=3)[:20_001]
        started = time.monotonic()
        groups, complete = Catalog._phash_groups(rows)
        elapsed = time.monotonic() - started
        self.assertTrue(complete)
        self.assertGreater(len(groups), 0)
        print(f"\n  20,001 rows grouped in {elapsed:.2f} s")

    def test_running_out_of_budget_says_so(self):
        rows = self.library(seed=3, scenes=50, copies_per_scene=4)
        with mock.patch.object(catalog_module, "_PHASH_COMPARISON_BUDGET", 10):
            groups, complete = Catalog._phash_groups(rows)
        self.assertFalse(complete)
        real = exhaustive_clusters(rows)
        for group in found_clusters(groups):
            self.assertTrue(any(group <= cluster for cluster in real), "a partial answer only contains real matches")


class FindDuplicatesTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.catalog = Catalog(self.root / "catalog.db")

    def tearDown(self):
        self.catalog.close()
        self.directory.cleanup()

    def add(self, name, oshash, phash=None):
        path = self.root / name
        path.write_bytes(name.encode())
        self.catalog.upsert_scanned([{"path": str(path), "oshash": oshash, "size": path.stat().st_size,
                                      "phash": phash, "phash_algorithm": PHASH_SPRITE_HEX}])
        return str(path)

    def test_reports_both_kinds_and_completeness(self):
        first = self.add("a.mp4", "same")
        second = self.add("b.mp4", "same")
        third = self.add("c.mp4", "x", phash=format(1 << 40, "016x"))
        fourth = self.add("d.mp4", "y", phash=format((1 << 40) | 1, "016x"))
        report = self.catalog.find_duplicates()
        self.assertTrue(report["complete"])
        kinds = {group["kind"]: set(group["paths"]) for group in report["groups"]}
        self.assertEqual(kinds, {"oshash": {first, second}, "phash": {third, fourth}})

    def test_an_unreadable_catalog_is_not_reported_as_no_duplicates(self):
        broken = mock.Mock()
        broken.execute.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch.object(self.catalog, "_conn", broken):
            self.assertEqual(self.catalog.find_duplicates(), {"groups": [], "complete": False})

    def test_files_are_checked_without_holding_the_catalog(self):
        self.add("a.mp4", "same")
        self.add("b.mp4", "same")
        held = []
        real_stat = os.stat

        def watching_stat(path, *arguments, **settings):
            other = threading.Thread(target=lambda: held.append(not self.catalog._lock.acquire(timeout=0.5)
                                                                or self.catalog._lock.release()))
            other.start()
            other.join()
            return real_stat(path, *arguments, **settings)

        with mock.patch.object(catalog_module.os, "stat", watching_stat):
            self.catalog.find_duplicates()
        self.assertEqual(len(held), 2)
        self.assertFalse(any(held), "the catalog was locked while files were checked")


class EndpointTest(unittest.TestCase):
    def test_other_requests_are_answered_while_it_runs(self):
        def slow_analysis():
            time.sleep(SLOW_ANALYSIS_SECONDS)
            return {"groups": [], "complete": True}

        async def scenario():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                started = time.monotonic()
                analysis = asyncio.create_task(client.get("/api/catalog/duplicates"))
                await asyncio.sleep(0.1)
                health = await client.get("/api/health")
                waited = time.monotonic() - started
                report = await analysis
                return health, waited, report

        with mock.patch.object(main.catalog, "find_duplicates", slow_analysis):
            health, waited, report = asyncio.run(scenario())
        self.assertEqual(health.status_code, 200)
        self.assertLess(waited, SLOW_ANALYSIS_SECONDS / 2, "health waited for the analysis")
        self.assertEqual(report.json(), {"groups": [], "complete": True})


if __name__ == "__main__":
    unittest.main()
