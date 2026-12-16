"""The pagerless agent's starting digest of an ITBench-AA snapshot.

Runs INSIDE the sandbox (python3, standard library only), reading the
snapshot in the current folder, so it sees exactly what the agent sees.
Handles both snapshot formats in the public set: OpenTelemetry log tables
whose Body column holds Kubernetes JSON, and flat tables with named columns.
Prints a compact summary: files, alerts (first time each fired), warning
events, objects whose spec or data changed (with the changed fields),
pods that restarted or are not running, and error counts by service.
"""

import csv
import glob
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict

csv.field_size_limit(sys.maxsize)
SKIP_STATUS = {"status", "metadata"}


def short(v, n=90):
    s = v if isinstance(v, str) else json.dumps(v, sort_keys=True)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 3] + "..."


def rows(path):
    if not os.path.exists(path):
        return
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        r = csv.reader(f, delimiter="\t")
        header = next(r, None)
        if not header:
            return
        for row in r:
            yield dict(zip(header, row))


def body_json(row):
    for key in ("Body", "body"):
        v = row.get(key)
        if v and v.lstrip().startswith("{"):
            try:
                d = json.loads(v)
            except ValueError:
                return None
            return d.get("object", d) if isinstance(d, dict) else None
    return None


def section(title):
    print(f"\n## {title}")


# ------------------------------------------------------------------ files
section("Files")
metrics = sorted(os.path.basename(p) for p in glob.glob("metrics/*.tsv"))
alerts_files = sorted(glob.glob("alerts/*.json"))
for p in sorted(p for p in glob.glob("*") if os.path.isfile(p) and p != "ground_truth.yaml"):
    print(f"{p} ({os.path.getsize(p) / 1e6:.1f} MB)")
print(f"alerts/: {len(alerts_files)} JSON files")
print(f"metrics/: {len(metrics)} files, e.g. " + ", ".join(metrics[:3]))
pods = [m[4:-8] for m in metrics if m.startswith("pod_")]
print("pods with metrics: " + ", ".join(pods))

# ------------------------------------------------------------------ alerts
section("Alerts (first time each was seen firing)")
first = {}
for p in alerts_files:
    try:
        d = json.load(open(p))
    except ValueError:
        continue
    items = d.get("data", {}).get("alerts", d.get("alerts", [])) if isinstance(d, dict) else d
    for a in items if isinstance(items, list) else []:
        if not isinstance(a, dict) or a.get("state", "firing") not in ("firing", "active"):
            continue
        lab = a.get("labels", {})
        target = lab.get("service_name") or lab.get("service") or lab.get("pod") or lab.get("deployment") or lab.get("job") or ""
        key = (lab.get("alertname", "?"), lab.get("namespace", ""), target)
        when = a.get("activeAt") or a.get("startsAt") or os.path.basename(p)
        if key not in first or str(when) < str(first[key][0]):
            first[key] = (when, short(a.get("annotations", {}).get("description", ""), 120))
for (name, ns, target), (when, desc) in sorted(first.items(), key=lambda x: str(x[1][0]))[:30]:
    print(f"{when}  {name}  {ns}/{target}  {desc}")
if not first:
    print("(none firing)")

# ------------------------------------------------------------------ events
section("Kubernetes events (grouped; Warning first)")
ev = defaultdict(lambda: [0, "", ""])
startup = set()
for row in rows("k8s_events_raw.tsv"):
    o = body_json(row)
    if o:
        typ = o.get("type", "")
        reason = o.get("reason", "")
        obj = o.get("regarding") or o.get("involvedObject") or {}
        kind, name, ns = obj.get("kind", ""), obj.get("name", ""), obj.get("namespace", "")
        msg = o.get("note") or o.get("message") or ""
        ts = row.get("Timestamp") or row.get("timestamp") or ""
        count = o.get("deprecatedCount") or o.get("count") or 1
    else:
        # Flat format: event_kind is Normal/Warning; event_type is the watch
        # verb (ADDED/MODIFIED/DELETED). Each event also comes as a row with
        # no object and no message: skip those, and the DELETED copies.
        if not row.get("object_name") or row.get("event_type") == "DELETED":
            continue
        typ, reason, msg = row.get("event_kind") or row.get("event_type", ""), row.get("reason", ""), row.get("message", "")
        kind, name, ns = row.get("object_kind", ""), row.get("object_name", ""), row.get("object_namespace") or row.get("namespace", "")
        ts = row.get("timestamp", "")
        count = row.get("event_count") or 1
    if typ != "Warning" and reason in ("Pulled", "Pulling", "Created", "Started", "Scheduled", "SuccessfulCreate", "LeaderElection",
                                       "Provisioning", "ExternalProvisioning", "ProvisioningSucceeded", "WaitForFirstConsumer", "SuccessfulAttachVolume"):
        continue
    if typ != "Warning" and reason == "ScalingReplicaSet" and " from 0 to " in msg:
        startup.add(name)  # the initial rollout, not a change
        continue
    e = ev[(typ, reason, kind, ns, name)]
    try:
        e[0] += int(count)
    except ValueError:
        e[0] += 1
    if not e[1] or str(ts) < e[1]:
        e[1], e[2] = str(ts), short(msg, 140)
for (typ, reason, kind, ns, name), (n, ts, msg) in sorted(ev.items(), key=lambda x: (x[0][0] != "Warning", x[0][3] != "otel-demo", x[1][1]))[:25]:
    print(f"{ts[:19]}  {typ} {reason} x{n}  {kind} {ns}/{name}: {msg}")
if startup:
    print(f"(plus the initial rollout: {len(startup)} deployments scaled up from 0)")
if not ev and not startup:
    print("(no events)")

# ------------------------------------------------------------------ objects
section("Objects whose spec or data changed during the snapshot")


def flat(v, prefix=""):
    if isinstance(v, str) and v.lstrip()[:1] in "{[":
        try:
            v = json.loads(v)
        except ValueError:
            pass
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            out.update(flat(x, f"{prefix}.{k}" if prefix else str(k)))
        return out
    if isinstance(v, list) and v and all(isinstance(x, dict) and "name" in x for x in v):
        out = {}
        for x in v:
            out.update(flat({k: y for k, y in x.items() if k != "name"}, f"{prefix}[{x['name']}]"))
        return out
    return {prefix: v}


versions = defaultdict(list)  # (kind, ns, name) -> [(ts, hash, content)]
pod_status = {}
for row in rows("k8s_objects_raw.tsv"):
    o = body_json(row)
    if not o:
        continue
    meta = o.get("metadata", {})
    kind = o.get("kind") or row.get("object_kind", "")
    key = (kind, meta.get("namespace", row.get("namespace", "")), meta.get("name", row.get("object_name", "")))
    content = {k: v for k, v in o.items() if k not in SKIP_STATUS and k not in ("apiVersion", "kind")}
    h = hashlib.md5(json.dumps(content, sort_keys=True).encode()).hexdigest()
    ts = row.get("Timestamp") or row.get("timestamp") or ""
    if not versions[key] or versions[key][-1][1] != h:
        versions[key].append((ts, h, content))
    if kind == "Pod":
        st = o.get("status", {})
        restarts, notes = 0, set()
        for c in st.get("containerStatuses") or []:
            restarts = max(restarts, c.get("restartCount", 0))
            for state in ("state", "lastState"):
                for phase, info in (c.get(state) or {}).items():
                    if phase != "running" and isinstance(info, dict) and info.get("reason"):
                        notes.add(f"{state}.{phase}={info['reason']}")
        pod_status[key] = (st.get("phase", ""), restarts, notes, ts)
changed = [(k, v) for k, v in versions.items() if len(v) > 1 and k[0] not in ("Event", "Lease", "Endpoints", "EndpointSlice")]
for (kind, ns, name), vs in sorted(changed, key=lambda x: x[1][1][0])[:20]:
    a, b = flat(vs[0][2]), flat(vs[-1][2])
    diffs = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k) and "managedFields" not in k and "resourceVersion" not in k
             and "generation" not in k and "annotations.deployment.kubernetes.io/revision" not in k]
    if not diffs:
        continue
    print(f"{kind} {ns}/{name}: {len(vs)} versions, first change at {vs[1][0][:19]}")
    for k in diffs[:6]:
        print(f"   {k}: {short(a.get(k, '(absent)'), 60)} -> {short(b.get(k, '(absent)'), 60)}")
if not changed:
    print("(no spec or data changes seen)")

section("Feature flags turned on (latest ConfigMap data)")
flags_on = []
for (kind, ns, name), vs in sorted(versions.items()):
    if kind != "ConfigMap":
        continue
    for k, v in flat(vs[-1][2].get("data", {})).items():
        if k.endswith(".defaultVariant") and str(v).lower() not in ("off", "false", "none", "disabled"):
            flags_on.append(f"ConfigMap {ns}/{name}: {k} = {v}")
print("\n".join(flags_on) if flags_on else "(none: every feature flag is off)")

section("Pods that restarted or are not running (latest status)")
shown = 0
for (kind, ns, name), (phase, restarts, notes, ts) in sorted(pod_status.items()):
    if restarts or notes or phase not in ("Running", "Succeeded", ""):
        print(f"{ns}/{name}: phase={phase} restarts={restarts} {' '.join(sorted(notes))}")
        shown += 1
if not shown:
    print("(all pods running, no restarts)")

# ------------------------------------------------------------------ errors
section("Error spans and error logs by service")
spans, errs = Counter(), Counter()
for row in rows("otel_traces_raw.tsv"):
    svc = row.get("ServiceName") or row.get("service_name") or "?"
    spans[svc] += 1
    if (row.get("StatusCode") or row.get("status_code") or "").lower() in ("error", "status_code_error", "2"):
        errs[svc] += 1
logs = Counter()
for row in rows("otel_logs_raw.tsv"):
    sev = (row.get("SeverityText") or row.get("severity_text") or "").upper()
    if sev.startswith(("ERR", "FATAL", "CRIT")):
        logs[row.get("ServiceName") or row.get("service_name") or "?"] += 1
for svc, n in errs.most_common(12):
    print(f"traces {svc}: {n} error spans of {spans[svc]}")
for svc, n in logs.most_common(12):
    print(f"logs {svc}: {n} error lines")
if not errs and not logs:
    print("(no error spans or error logs)")

section("Column headers (for awk -F'\\t')")
for p in ["k8s_events_raw.tsv", "k8s_objects_raw.tsv", "otel_logs_raw.tsv", "otel_traces_raw.tsv"] + sorted(glob.glob("metrics/pod_*.tsv"))[:1] + sorted(glob.glob("metrics/service_*.tsv"))[:1]:
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            cols = f.readline().rstrip("\n").split("\t")
        print(f"{p}: " + " ".join(f"${i}={c}" for i, c in enumerate(cols, 1)))
