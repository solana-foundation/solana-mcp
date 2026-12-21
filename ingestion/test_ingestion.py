"""Run with `just ingestion-test` after installing ingestion/requirements-test.txt and Java 17+."""
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from delta import configure_spark_with_delta_pip
from pyspark.sql import SparkSession

NOTEBOOK = Path(__file__).resolve().parent / "crawl_and_index.py"
ROOT = "https://docs.example.com/guide/"
RECONCILE = {"reconcile": True, "content_selector": "div.article"}


def page(text):
    return (
        "<html><head><title>Guide</title></head><body><main>"
        f'<div class="article"><p>{text}</p></div></main></body></html>'
    )


def redirect(status, path):
    return httpx.Response(status, headers={"Location": ROOT + path})


class IngestionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        builder = (SparkSession.builder.master("local[1]")
            .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
            .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
            .config("spark.sql.shuffle.partitions", "1")
            .config("spark.ui.enabled", "false"))
        cls.spark = configure_spark_with_delta_pip(builder).getOrCreate()
        cls.addClassCleanup(cls.spark.stop)

    def seed(self, name, rows):
        self.table = f"delta.`{self.root / name}`"
        self.spark.sql(f"""CREATE TABLE {self.table} (
            id STRING NOT NULL, source_id STRING, url STRING, title STRING,
            heading_path ARRAY<STRING>, content STRING, content_hash STRING,
            fetched_at TIMESTAMP, updated_at TIMESTAMP) USING DELTA""")
        for source_id, path, content in rows:
            self.spark.sql(f"""INSERT INTO {self.table} (id, source_id, url, content)
                VALUES ('{source_id}/{path}/{content}', '{source_id}', '{ROOT}{path}', '{content}')""")

    def ingest(self, responses, urls, sources):
        config = self.root / "sources.yaml"
        config.write_text(json.dumps({"sources": [
            {"id": s, "kind": "web", "ingest_urls": [ROOT + u for u in urls], **options}
            for s, options in sources.items()
        ]}))
        widgets = {
            "target_table": self.table, "sources_path": str(config), "vs_endpoint": "local",
            "vs_index": "local", "only_sources": "", "max_pages_per_source": "20", "crawl_workers": "1",
        }
        dbutils = Mock()
        dbutils.widgets.get.side_effect = widgets.__getitem__

        def respond(request):
            value = responses[request.url.path.removeprefix("/guide/")]
            if isinstance(value, httpx.Response):
                return value
            return httpx.Response(200, text=value, headers={"Content-Type": "text/html; charset=utf-8"})

        client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True)
        with (patch.dict(sys.modules, {"databricks.vector_search.client": Mock()}),
              patch("httpx.Client", return_value=client)):
            runpy.run_path(str(NOTEBOOK), init_globals={"dbutils": dbutils, "spark": self.spark})
        return sorted((r.source_id, r.url.removeprefix(ROOT), r.content) for r in self.spark.table(self.table).collect())

    def test_retires_only_the_refreshed_page(self):
        self.seed("refreshed", [("docs", "a", "old"), ("docs", "b", "old"), ("other", "a", "keep")])
        expected = [("docs", "a", "new"), ("docs", "b", "old"), ("other", "a", "keep")]
        self.assertEqual(self.ingest({"a": page("new")}, ["a"], {"docs": RECONCILE}), expected)
        self.assertEqual(self.ingest({"a": page("new")}, ["a"], {"docs": RECONCILE}), expected)

    def test_source_without_reconcile_keeps_rows(self):
        self.seed("no_reconcile", [("docs", "a", "old")])
        rows = self.ingest({"a": page("new")}, ["a"], {"docs": {}})
        self.assertEqual(rows, [("docs", "a", "new"), ("docs", "a", "old")])

    def test_rejected_pages_keep_existing_rows(self):
        new = page("new")
        cases = {
            "mime": (httpx.Response(200, text=new, headers={"Content-Type": "text/html-x"}), []),
            "content_range": (httpx.Response(200, text=new, headers={
                "Content-Type": "text/html", "Content-Range": "bytes 0-9/99"}), []),
            "temporary_redirect": (redirect(302, "b"), []),
            "redirect_off_filter": (redirect(301, "fr/b"), []),
            "redirect_elsewhere": (redirect(308, "b"), [("docs", "a", "new")]),
            "after_html": (new + "trailing", []),
            "missing_main_close": (new.replace("</main>", ""), []),
            "two_mains": (new.replace("</body>", "<main>more</main></body>"), []),
            "no_title": (new.replace("<title>Guide</title>", ""), []),
            "selector_outside_main": (new.replace("<main>", "<main>nav</main>").replace("</main></body>", "</body>"), []),
            "selector_twice": (new.replace("</main>", '<div class="article">again</div></main>'), []),
            "selector_empty": (new.replace("<p>new</p>", "").replace("<main>", "<main>new"), []),
        }
        for name, (response, extra) in cases.items():
            with self.subTest(name):
                self.seed(name, [("docs", "a", "old")])
                responses = {"a": response, "b": new, "fr/b": new, "ok": page("ok")}
                rows = self.ingest(responses, ["a", "ok"], {"docs": RECONCILE})
                self.assertEqual(rows, sorted([("docs", "a", "old"), ("docs", "ok", "ok"), *extra]))


if __name__ == "__main__":
    unittest.main()
