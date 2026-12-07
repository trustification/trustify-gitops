import json
import logging
import re
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from boto3.session import Session
from botocore.config import Config
from flask import Flask, abort, redirect, render_template, request

DATASETS = {"default": ("Default", ""), "ds4": ("DS4", "-ds4"), "small": ("Small", "-small")}
CRONJOBS = {"trustify-dumps-create-dump" + suffix: key for key, (_, suffix) in DATASETS.items()}
BUCKETS = {key: "trustify-dumps" + suffix for key, (_, suffix) in DATASETS.items()}
FILES = {
    "dump.sql.xz": "SQL dump",
    "dump.tar": "Document storage",
    "storage.tar.xz": "Database and storage",
    "dump.log.xz": "Generation log",
}
TIMESTAMP = r"[0-9]{8}T[0-9]{6}Z"
DUMP_KEY = re.compile(rf"({TIMESTAMP})/([^/]+)")
FAILURE_KEY = re.compile(rf"failed/({TIMESTAMP})/job\.log\.xz")
STATE_NAME = "dump-dashboard-history"
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
S3_CREDENTIALS = Path("/var/run/dump-s3")
LOG = logging.getLogger(__name__)


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_stamp(stamp):
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def date_label(value):
    return value.replace("T", " ").removesuffix("Z") + " UTC" if value else "—"


class WatchExpired(Exception):
    pass


class Kubernetes:
    def __init__(self):
        namespace = (SERVICE_ACCOUNT / "namespace").read_text().strip()
        self.batch = f"/apis/batch/v1/namespaces/{namespace}"
        self.core = f"/api/v1/namespaces/{namespace}"
        self.history = f"{self.core}/configmaps/{STATE_NAME}"
        self.tls = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))

    def open(self, path, *, patch=None, timeout=6):
        headers = {"Authorization": f"Bearer {(SERVICE_ACCOUNT / 'token').read_text().strip()}"}
        body = None
        if patch is not None:
            headers["Content-Type"] = "application/merge-patch+json"
            body = json.dumps(patch).encode()
        req = Request(f"https://kubernetes.default.svc{path}", body, headers,
                      method="PATCH" if patch is not None else "GET")
        return urlopen(req, context=self.tls, timeout=timeout)

    def get(self, path):
        with self.open(path) as response:
            return json.load(response)

    def save_history(self, patch):
        with self.open(self.history, patch=patch) as response:
            return json.load(response)

    def changes(self, path, version):
        separator = "&" if "?" in path else "?"
        query = urlencode({
            "watch": "true", "resourceVersion": version, "allowWatchBookmarks": "true",
            "timeoutSeconds": 300,
        })
        try:
            with self.open(f"{path}{separator}{query}", timeout=315) as response:
                for line in response:
                    event = json.loads(line)
                    if event["type"] == "ERROR":
                        if event["object"].get("code") == 410:
                            raise WatchExpired
                        raise RuntimeError(f"Kubernetes watch error: {event['object'].get('reason')}")
                    yield event
        except HTTPError as error:
            if error.code == 410:
                raise WatchExpired from error
            raise


def failure_from_job(job):
    dataset = next(
        (CRONJOBS.get(ref["name"]) for ref in job["metadata"].get("ownerReferences", [])
         if ref["kind"] == "CronJob" and ref.get("controller")), None
    )
    if dataset is None:
        return None
    for condition in job.get("status", {}).get("conditions", []):
        if condition["type"] == "Failed" and condition["status"] == "True":
            return dataset, {
                "time": condition["lastTransitionTime"],
                "reason": condition.get("reason", "Job failed"),
                "message": condition.get("message", "")[:300],
                "job": job["metadata"]["name"],
            }
    return None


def failure_from_event(event):
    ref = event["involvedObject"]
    if ref["name"] not in CRONJOBS or event.get("reason") != "FailedCreate":
        return None
    return CRONJOBS[ref["name"]], {
        "time": event.get("lastTimestamp") or event.get("eventTime") or event["metadata"]["creationTimestamp"],
        "reason": "FailedCreate",
        "message": event.get("message", "")[:300],
    }


class FailureHistory:
    def __init__(self, kube):
        self.kube = kube
        self.lock = threading.Lock()
        self.connected = set()

    def save(self, failures):
        with self.lock:
            state = self.kube.get(self.kube.history)
            data = state.get("data", {})
            recorded = json.loads(data.get("failures", "{}"))
            updates = newest_failures(recorded, filter(None, failures))
            if updates != recorded or "observedSince" not in data:
                self.kube.save_history({
                    "metadata": {"resourceVersion": state["metadata"]["resourceVersion"]},
                    "data": {"failures": json.dumps(updates),
                             "observedSince": data.get("observedSince") or utcnow()},
                })

    def follow(self, source, path, extract_failure):
        version = None
        retry = 1
        while True:
            try:
                if version is None:
                    snapshot = self.kube.get(path)
                    self.save(extract_failure(item) for item in snapshot["items"])
                    version = snapshot["metadata"]["resourceVersion"]
                self.connected.add(source)
                for change in self.kube.changes(path, version):
                    event = change["object"]
                    if change["type"] != "BOOKMARK":
                        failure = extract_failure(event)
                        if failure:
                            self.save([failure])
                    version = event["metadata"]["resourceVersion"]
                    retry = 1
            except WatchExpired:
                self.connected.discard(source)
                version = None
            except Exception:
                self.connected.discard(source)
                LOG.exception("Lost the Kubernetes %s watch", source)
                time.sleep(retry)
                retry = min(retry * 2, 30)

    def start(self):
        query = urlencode({"fieldSelector": "involvedObject.kind=CronJob,type=Warning"})
        for source, path, extract in (
            ("job", f"{self.kube.batch}/jobs", failure_from_job),
            ("event", f"{self.kube.core}/events?{query}", failure_from_event),
        ):
            threading.Thread(target=self.follow, args=(source, path, extract), daemon=True).start()


def newest_failures(history, failures):
    updated = dict(history)
    for dataset, failure in failures:
        if dataset not in updated or updated[dataset]["time"] < failure["time"]:
            updated[dataset] = failure
    return updated


def classify(spec, status, failure, pod_phases):
    if spec.get("suspend"):
        return "Suspended"
    if status.get("active"):
        phases = {phase for ref in status["active"] for phase in pod_phases.get(ref["uid"], [])}
        return "Running" if "Running" in phases else "Pending"
    success = status.get("lastSuccessfulTime")
    scheduled = status.get("lastScheduleTime")
    if failure and failure["time"] >= max(success or "", scheduled or ""):
        return "Failed"
    if success and success >= (scheduled or ""):
        return "Succeeded"
    return "Awaiting outcome" if scheduled else "Awaiting first run"


def artifact_catalog(client, bucket):
    runs = {}
    failed_logs = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            failure = FAILURE_KEY.fullmatch(key)
            artifact = DUMP_KEY.fullmatch(key)
            match = failure or artifact
            if not match:
                continue
            try:
                parse_stamp(match[1])
            except ValueError:
                continue
            if failure:
                failed_logs.append((failure[1], key))
            elif artifact[2].removesuffix(".sha256") in FILES:
                runs.setdefault(artifact[1], {})[artifact[2]] = key
    artifacts = {}
    for stamp, files in runs.items():
        pairs = {name: key for name, key in files.items()
                 if name in FILES and name + ".sha256" in files}
        if "dump.sql.xz" in pairs:
            artifacts[stamp] = {**pairs, **{name + ".sha256": files[name + ".sha256"] for name in pairs}}
    return artifacts, max(failed_logs, default=None)


def s3_failure(log):
    if not log:
        return None
    stamp, key = log
    when = parse_stamp(stamp)
    return {"time": when.isoformat().replace("+00:00", "Z"), "reason": "Failure log uploaded", "key": key}


def load_cluster(kube):
    cronjobs = kube.get(f"{kube.batch}/cronjobs")["items"]
    pods = kube.get(f"{kube.core}/pods")["items"]
    data = kube.get(kube.history).get("data", {})
    phases = {}
    for pod in pods:
        for ref in pod["metadata"].get("ownerReferences", []):
            if ref["kind"] == "Job" and ref.get("controller"):
                phases.setdefault(ref["uid"], []).append(pod.get("status", {}).get("phase"))
    current = {CRONJOBS[job["metadata"]["name"]]: job for job in cronjobs
               if job["metadata"]["name"] in CRONJOBS}
    return current, json.loads(data.get("failures", "{}")), phases, data.get("observedSince")


def status_cards(current, failures, pod_phases, catalogs):
    cards = []
    for dataset, (name, _) in DATASETS.items():
        cronjob = current.get(dataset)
        status = cronjob.get("status", {}) if cronjob else {}
        job_failure = failures.get(dataset)
        run_status = classify(cronjob["spec"], status, job_failure, pod_phases) if cronjob else "Unavailable"
        log_failure = s3_failure(catalogs.get(dataset, ({}, None))[1])
        failure = max(filter(None, (job_failure, log_failure)), key=lambda item: item["time"], default=None)
        cards.append({
            "dataset": dataset, "name": name, "status": run_status,
            "scheduled": status.get("lastScheduleTime"), "success": status.get("lastSuccessfulTime"),
            "active": ", ".join(ref["name"] for ref in status.get("active", [])),
            "failure": failure, "log": log_failure,
        })
    return cards


def catalog_entries(catalogs, selected):
    entries = []
    for dataset, (runs, _) in catalogs.items():
        if selected in ("all", dataset):
            entries.extend((stamp, dataset, files) for stamp, files in runs.items())
    return sorted(entries, reverse=True)


def approved_download(key):
    if FAILURE_KEY.fullmatch(key):
        return True
    match = DUMP_KEY.fullmatch(key)
    return bool(match and match[2].removesuffix(".sha256") in FILES)


def s3_client():
    return Session(
        aws_access_key_id=(S3_CREDENTIALS / "access_key_id").read_text().strip(),
        aws_secret_access_key=(S3_CREDENTIALS / "secret_access_key").read_text().strip(),
    ).client("s3", region_name="eu-west-1", config=Config(
        signature_version="s3v4", connect_timeout=4, read_timeout=8,
        retries={"total_max_attempts": 2}, s3={"addressing_style": "virtual"},
    ))


def create_app(kube=None, s3=None, *, observe=True):
    app = Flask(__name__)
    if kube is None:
        kube = Kubernetes()
    history = FailureHistory(kube)
    if observe:
        history.start()

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'self'; frame-ancestors 'none'"
        return response

    @app.get("/healthz")
    def health():
        return "OK"

    @app.get("/")
    def index():
        selected = request.args.get("dataset", "default")
        if selected != "all" and selected not in DATASETS:
            selected = "default"
        page_number = max(1, request.args.get("page", 1, type=int))
        catalogs = {}
        warnings = []
        try:
            client = s3 if s3 is not None else s3_client()
        except OSError:
            client = None
            warnings.append("Dump catalog credentials unavailable.")
        with ThreadPoolExecutor(max_workers=4) as executor:
            status = executor.submit(load_cluster, kube)
            pending = {key: executor.submit(artifact_catalog, client, bucket)
                       for key, bucket in BUCKETS.items()} if client is not None else {}
            try:
                current, failures, pod_phases, observed = status.result()
            except Exception:
                LOG.exception("Could not read OpenShift status")
                current, failures, pod_phases, observed = {}, {}, {}, None
                warnings.append("OpenShift status unavailable.")
            for key, result in pending.items():
                try:
                    catalogs[key] = result.result()
                except Exception:
                    LOG.exception("Could not read the %s artifact catalog", key)
                    warnings.append(f"{DATASETS[key][0]} catalog unavailable.")
        if observe and len(history.connected) < 2:
            warnings.append("Failure tracking is reconnecting.")
        entries = catalog_entries(catalogs, selected)
        page_size = 25
        pages = max(1, (len(entries) + page_size - 1) // page_size)
        page_number = min(page_number, pages)
        entries = entries[(page_number - 1) * page_size:page_number * page_size]
        return render_template(
            "index.html", cards=status_cards(current, failures, pod_phases, catalogs),
            datasets=DATASETS, files=FILES, entries=entries, selected=selected, warnings=warnings,
            page=page_number, pages=pages, checked=utcnow(), observed=observed, date=date_label,
            stamp_date=lambda stamp: parse_stamp(stamp).strftime("%Y-%m-%d %H:%M:%S UTC"),
        )

    @app.get("/download")
    def download():
        dataset, key = request.args.get("dataset"), request.args.get("key", "")
        if dataset not in BUCKETS or not approved_download(key):
            abort(404)
        params = {"Bucket": BUCKETS[dataset], "Key": key}
        try:
            client = s3 if s3 is not None else s3_client()
            location = client.generate_presigned_url("get_object", Params=params, ExpiresIn=900)
        except Exception:
            LOG.exception("Could not sign an artifact download")
            abort(503)
        return redirect(location, code=302)

    return app
