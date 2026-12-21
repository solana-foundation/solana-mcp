"""Run with python tests/test_ingestion.py and a local Delta-enabled PySpark.

Requires Java 17+, httpx, beautifulsoup4, pyyaml, markdown-it-py, pyspark==4.0.1
and delta-spark==4.0.0. Set PYSPARK_SUBMIT_ARGS to
"--packages io.delta:delta-spark_2.13:4.0.0 pyspark-shell" to fetch the JVM jars.
"""
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from pyspark.sql import SparkSession


NOTEBOOK = Path(__file__).resolve().parents[1] / "ingestion" / "crawl_and_index.py"
ROOT = "https://solana.com/developers/cookbook/"


def article(path, text):
    return (
        '<html><head><title>Cookbook</title></head><body><main id="content-container"><div id="content-area">'
        f'<div id="content" class="mdx-content prose" data-page-href="/developers/cookbook/{path}">'
        f'<p>{text}</p></div></div></main></body></html>'
    )


class IngestionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.spark = (SparkSession.builder.master("local[2]")
            .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
            .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
            .config("spark.sql.warehouse.dir", str(cls.root / "warehouse"))
            .config("spark.sql.shuffle.partitions", "2")
            .config("spark.databricks.delta.snapshotPartitions", "2")
            .config("spark.ui.enabled", "false")
            .getOrCreate())
        cls.addClassCleanup(cls.spark.stop)
        cls.spark.sparkContext.setLogLevel("ERROR")

    def setUp(self):
        self.table = f"delta.`{self.root / self._testMethodName}`"
        self.spark.sql(f"""CREATE TABLE {self.table} (
            id STRING NOT NULL, source_id STRING, url STRING, title STRING,
            heading_path ARRAY<STRING>, content STRING, content_hash STRING,
            fetched_at TIMESTAMP, updated_at TIMESTAMP) USING DELTA""")

    def ingest(self, responses, sources=("solana-docs",)):
        config = self.root / "sources.yaml"
        config.write_text(json.dumps({"sources": [
            {"id": s, "kind": "web", "ingest_urls": [ROOT + p for p in responses]}
            for s in sources
        ]}))
        dbutils = Mock()
        dbutils.widgets.get.side_effect = {
            "target_table": self.table, "sources_path": str(config), "vs_endpoint": "local",
            "vs_index": "local", "only_sources": "", "max_pages_per_source": "20",
            "crawl_workers": "1",
        }.__getitem__

        def respond(request):
            value = responses[request.url.path.split("/")[-1]]
            if callable(value):
                value = value()
            if isinstance(value, httpx.Response):
                return value
            if value is None:
                raise httpx.ReadTimeout("timeout", request=request)
            if isinstance(value, int):
                return httpx.Response(value)
            return httpx.Response(200, text=value, headers={"Content-Type": "text/html"})

        vector = Mock()
        client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True)
        with (patch.dict(sys.modules, {"databricks.vector_search.client": vector}),
              patch("httpx.Client", return_value=client)):
            runpy.run_path(str(NOTEBOOK), init_globals={"dbutils": dbutils, "spark": self.spark})
        vector.VectorSearchClient.return_value.get_index.return_value.sync.assert_called_once()
        stored = self.spark.table(self.table)
        self.assertFalse({"retire", "reconcile_page"}.intersection(stored.columns))
        return sorted((r.source_id, r.url, r.content) for r in stored.collect())

    def test_revisions(self):
        long = article("a", "a" * 2000 + "b" * 2000)
        short = article("a", "updated")
        first = self.ingest({"a": long})
        self.assertEqual(first, [
            ("solana-docs", ROOT + "a", "a" * 2000),
            ("solana-docs", ROOT + "a", "a" * 200 + "b" * 1800),
            ("solana-docs", ROOT + "a", "b" * 400),
        ])
        current = self.ingest({"a": short})
        self.assertEqual(current, [("solana-docs", ROOT + "a", "updated")])
        self.assertEqual(self.ingest({"a": short}), current)
        self.assertEqual(self.ingest({"a": long}), first)

    def test_partial_crawl(self):
        responses = {
            "good": article("good", "new"),
            "failed": 429,
            "empty": article("empty", ""),
            "truncated": article("truncated", "partial").split("</main>")[0],
            "unclosed": article("unclosed", "partial").replace("</div>", "", 1),
            "wrong": article("another", "wrong page"),
            "timeout": None,
            "shell": "<html><title>Error</title><body><main>Unavailable</main></body></html>",
            "missing": article("missing", "bad").replace("data-page-href", "data-other"),
            "fragment": article("fragment", "bad").replace("/developers/cookbook/fragment", "#"),
            "duplicate": article("duplicate", "bad").replace("</main>", '<div id="content">other</div></main>'),
            "mime": httpx.Response(200, text=article("mime", "bad"), headers={"Content-Type": "text/html-extra"}),
            "range": httpx.Response(200, text=article("range", "partial"),
                                    headers={"Content-Type": "text/html", "Content-Range": "bytes 0-9/90"}),
            "redirect": httpx.Response(302, headers={"Location": ROOT + "good"}),
        }
        initial = {p: article(p, "old") for p in [*responses, "skipped"]}
        before = self.ingest(initial, ("solana-docs", "other"))
        self.assertEqual(before, sorted(
            (source, ROOT + path, "old") for source in ("solana-docs", "other") for path in initial
        ))
        before.remove(("solana-docs", ROOT + "good", "old"))
        self.assertEqual(self.ingest(responses), sorted(before + [("solana-docs", ROOT + "good", "new")]))

    def test_existing_history(self):
        self.spark.sql(f"""INSERT INTO {self.table} (id, source_id, url, content) VALUES
            ('old1', 'solana-docs', '{ROOT}a', 'one'),
            ('old1', 'solana-docs', '{ROOT}a', 'one'),
            ('old2', 'solana-docs', '{ROOT}a', 'two'),
            ('old2', 'other', '{ROOT}a', 'keep')""")
        self.assertEqual(self.ingest({"a": article("a", "three")}), [
            ("other", ROOT + "a", "keep"),
            ("solana-docs", ROOT + "a", "three"),
        ])

    def test_permanent_redirect(self):
        rows = self.ingest({
            "alias": httpx.Response(308, headers={"Location": ROOT + "doc"}),
            "doc": article("doc", "real"),
        })
        self.assertEqual(rows, [("solana-docs", ROOT + p, "real") for p in ("alias", "doc")])

    def test_intervening_write(self):
        def slow_response():
            self.spark.sql(f"""INSERT INTO {self.table} (id, source_id, url, content)
                VALUES ('recent', 'solana-docs', '{ROOT}a', 'newer')""")
            return article("a", "older")

        with self.assertRaisesRegex(RuntimeError, "changed during crawl"):
            self.ingest({"a": slow_response})
        self.assertEqual([r.id for r in self.spark.table(self.table).collect()], ["recent"])


if __name__ == "__main__":
    unittest.main()
