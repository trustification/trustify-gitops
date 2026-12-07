import unittest
from types import SimpleNamespace

from dashboard import (
    artifact_catalog, classify, create_app, failure_from_event, failure_from_job, newest_failures,
)


class FailureTests(unittest.TestCase):
    def test_records_failed_job_for_its_cronjob(self):
        job = {
            "metadata": {"name": "failed-job", "ownerReferences": [
                {"kind": "CronJob", "name": "trustify-dumps-create-dump-ds4", "controller": True}
            ]},
            "status": {"conditions": [
                {"type": "FailureTarget", "status": "True"},
                {"type": "Failed", "status": "True", "reason": "DeadlineExceeded",
                 "lastTransitionTime": "2026-12-07T06:00:00Z"},
            ]},
        }
        dataset, failure = failure_from_job(job)
        self.assertEqual(dataset, "ds4")
        self.assertEqual(failure["reason"], "DeadlineExceeded")
        self.assertEqual(newest_failures({dataset: failure}, [
            (dataset, {**failure, "time": "2026-12-06T06:00:00Z"})
        ]), {dataset: failure})

    def test_cronjob_creation_failure_and_later_success(self):
        dataset, failure = failure_from_event({
            "involvedObject": {"kind": "CronJob", "name": "trustify-dumps-create-dump-small"},
            "reason": "FailedCreate", "lastTimestamp": "2026-12-06T06:00:00Z",
        })
        self.assertEqual(dataset, "small")
        self.assertEqual(classify({}, {}, failure, {}), "Failed")
        status = {"lastScheduleTime": "2026-12-07T06:00:00Z"}
        self.assertEqual(classify({}, status, failure, {}), "Awaiting outcome")
        status["lastSuccessfulTime"] = "2026-12-07T06:01:00Z"
        self.assertEqual(classify({}, status, failure, {}), "Succeeded")

    def test_distinguishes_waiting_from_running(self):
        status = {"active": [{"uid": "job1"}]}
        self.assertEqual(classify({}, status, None, {}), "Pending")
        self.assertEqual(classify({}, status, None, {"job1": ["Pending", "Running"]}), "Running")


class CatalogTests(unittest.TestCase):
    def test_reads_all_pages_and_hides_incomplete_or_unrecognized_dumps(self):
        pages = [
            {"Contents": [{"Key": key} for key in [
                "20261207T060000Z/dump.sql.xz", "20261207T060000Z/dump.tar",
                "20261206T060000Z/dump.sql.xz", "tests/dump.sql.xz",
                "20261207T060000Z/private.txt", "failed/20261205T060000Z/job.log.xz",
            ]]},
            {"Contents": [{"Key": key} for key in [
                "20261207T060000Z/dump.sql.xz.sha256", "failed/20261206T060000Z/job.log.xz",
                "20261301T060000Z/dump.sql.xz", "20261301T060000Z/dump.sql.xz.sha256",
            ]]},
        ]
        client = SimpleNamespace(get_paginator=lambda _: SimpleNamespace(paginate=lambda **_: pages))
        artifacts, failure = artifact_catalog(client, "test")
        self.assertEqual(list(artifacts), ["20261207T060000Z"])
        self.assertEqual(list(artifacts["20261207T060000Z"]), ["dump.sql.xz", "dump.sql.xz.sha256"])
        self.assertEqual(failure, ("20261206T060000Z", "failed/20261206T060000Z/job.log.xz"))

    def test_only_signs_expected_bucket_and_key_shapes(self):
        calls = []
        client = create_app(
            kube=SimpleNamespace(),
            s3=SimpleNamespace(generate_presigned_url=lambda *args, **kwargs: (
                calls.append(kwargs["Params"]) or "https://s3.example.test/download"
            )),
            observe=False,
        ).test_client()
        path = "/download?dataset=small&key="
        response = client.get(path + "20261207T060000Z/dump.sql.xz")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "https://s3.example.test/download")
        self.assertEqual(calls, [{"Bucket": "trustify-dumps-small", "Key": "20261207T060000Z/dump.sql.xz"}])
        self.assertEqual(client.get(path + "private.txt").status_code, 404)
        self.assertEqual(client.get(path + "20261207T060000Z/../private.txt").status_code, 404)
        self.assertEqual(client.get("/download?dataset=unknown&key=20261207T060000Z/dump.sql.xz").status_code, 404)

    def test_serves_html_and_escapes_failure_details(self):
        kube = SimpleNamespace(
            batch="/batch", core="/core", history="/history",
            get=lambda path: {
                "/batch/cronjobs": {"items": []},
                "/core/pods": {"items": []},
                "/history": {"data": {"failures": (
                    '{"small":{"time":"2026-12-07T06:00:00Z","reason":"Failed",'
                    '"message":"<script>unsafe</script>"}}'
                )}},
            }[path],
        )
        s3 = SimpleNamespace(get_paginator=lambda _: SimpleNamespace(paginate=lambda **_: [{
            "Contents": [
                {"Key": "20261207T060000Z/dump.sql.xz"},
                {"Key": "20261207T060000Z/dump.sql.xz.sha256"},
            ],
        }]))
        client = create_app(kube, s3, observe=False).test_client()
        response = client.get("/?dataset=small")
        self.assertEqual(response.status_code, 200)
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertIn(b"Dataset dumps", response.data)
        self.assertIn(b"&lt;script&gt;unsafe&lt;/script&gt;", response.data)
        self.assertIn(b"<th>Dump ID</th>", response.data)
        self.assertIn(b"<code>20261207T060000Z</code>", response.data)
        default = client.get("/").data
        self.assertIn(b'href="/?dataset=default" aria-current="page"', default)
        self.assertIn(b'dataset=default&amp;key=', default)
        self.assertNotIn(b'dataset=small&amp;key=', default)
        all_datasets = client.get("/?dataset=all").data
        self.assertIn(b'href="/?dataset=all" aria-current="page"', all_datasets)
        self.assertIn(b'dataset=default&amp;key=', all_datasets)
        self.assertIn(b'dataset=small&amp;key=', all_datasets)


if __name__ == "__main__":
    unittest.main()
