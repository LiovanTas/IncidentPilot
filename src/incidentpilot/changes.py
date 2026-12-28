"""Everything people do to a running system, on one timeline.

Most incidents start with a change, and a commit is only one kind. Deploys, feature flags, config
edits, infrastructure and scaling all land here, from whichever tool did them. Each is dated by
when it took effect.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .models import _encode, parse_ts, utcnow

KINDS = ("deploy", "rollback", "flag", "config", "infra", "scale", "migration", "other")


@dataclass
class ChangeEvent:
    at: datetime                    # when it took effect
    kind: str
    title: str
    service: str = ""               # empty when it touches everything, or nobody said
    actor: str = ""
    version: str = ""
    sha: str = ""                   # for a deploy: the commit now running...
    previous_sha: str = ""          # ...and the one it replaced
    url: str = ""
    detail: str = ""
    id: str = field(default="")

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            self.kind = "other"
        if not self.id:
            key = f"{self.at.isoformat()}|{self.kind}|{self.service}|{self.title}|{self.sha}"
            self.id = f"{self.kind}-{hashlib.sha1(key.encode()).hexdigest()[:10]}"

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(asdict(self), default=_encode))

    @property
    def line(self) -> str:
        where = f" to {self.service}" if self.service else ""
        what = f" {self.version or self.sha[:10]}" if (self.version or self.sha) else ""
        who = f" by {self.actor}" if self.actor else ""
        return f"{self.at:%Y-%m-%d %H:%M:%S} [{self.id}] {self.kind}{where}{what}: {self.title}{who}"


def _first(d: dict[str, Any], *names: str) -> str:
    return next((str(d[n]) for n in names if d.get(n) not in (None, "")), "")


def from_generic(p: dict[str, Any]) -> list[ChangeEvent]:
    title = _first(p, "title", "message", "description")
    if not title and not _first(p, "sha", "version"):
        raise ValueError("a change needs a title, a version or a sha")
    kind = _first(p, "kind", "type").lower() or "other"
    return [ChangeEvent(
        at=parse_ts(p.get("at") or p.get("timestamp") or utcnow()), kind=kind,
        title=title or f"{kind} {_first(p, 'version', 'sha')[:12]}", service=_first(p, "service", "app"),
        actor=_first(p, "actor", "author", "user"), version=_first(p, "version"),
        sha=_first(p, "sha", "commit"), previous_sha=_first(p, "previous_sha"),
        url=_first(p, "url", "link"), detail=_first(p, "detail", "body")[:4000], id=_first(p, "id"),
    )]


def from_github(event: str, p: dict[str, Any], environments: tuple[str, ...] = ("production", "prod")) -> list[ChangeEvent]:
    """GitHub webhooks: finished deployments to production, and published releases."""
    repo = (p.get("repository") or {}).get("name", "")
    if event == "deployment_status":
        status, deployment = p.get("deployment_status") or {}, p.get("deployment") or {}
        environment = _first(status, "environment") or _first(deployment, "environment")
        if status.get("state") != "success" or environment.lower() not in environments:
            return []
        extra = deployment.get("payload")
        extra = extra if isinstance(extra, dict) else {}
        return [ChangeEvent(
            at=parse_ts(status.get("created_at") or utcnow()), kind="deploy",
            title=_first(deployment, "description") or f"Deployed {_first(deployment, 'ref')} to {environment}",
            service=_first(extra, "service") or repo, actor=(deployment.get("creator") or {}).get("login", ""),
            version=_first(extra, "version") or _first(deployment, "ref"), sha=_first(deployment, "sha"),
            url=_first(status, "log_url", "target_url", "environment_url"), id=f"deploy-gh{deployment.get('id', '')}")]
    if event == "release" and p.get("action") == "published":
        r = p.get("release") or {}
        return [ChangeEvent(
            at=parse_ts(r.get("published_at") or utcnow()), kind="deploy", title=_first(r, "name", "tag_name"),
            service=repo, actor=(r.get("author") or {}).get("login", ""), version=_first(r, "tag_name"),
            url=_first(r, "html_url"), id=f"deploy-ghr{r.get('id', '')}")]
    return []


def from_argocd(p: dict[str, Any]) -> list[ChangeEvent]:
    """An Argo CD Application, as its notifications send it."""
    app = p.get("app") or p
    meta, status = app.get("metadata") or {}, app.get("status") or {}
    operation, history = status.get("operationState") or {}, status.get("history") or []
    if operation.get("phase") not in (None, "Succeeded"):
        return []
    sync = operation.get("syncResult") or status.get("sync") or {}
    return [ChangeEvent(
        at=parse_ts(operation.get("finishedAt") or utcnow()), kind="deploy",
        title=f"Argo CD synced {meta.get('name', 'application')}", service=str(meta.get("name", "")),
        sha=str(sync.get("revision", "")),
        previous_sha=str(history[-2].get("revision", "")) if len(history) > 1 else "",
        actor=str(((operation.get("operation") or {}).get("initiatedBy") or {}).get("username", "")))]


def from_launchdarkly(p: dict[str, Any]) -> list[ChangeEvent]:
    member = p.get("member") or {}
    who = " ".join(x for x in (member.get("firstName"), member.get("lastName")) if x) or member.get("email", "")
    at = p.get("date")
    return [ChangeEvent(
        at=parse_ts(at / 1000 if isinstance(at, (int, float)) else at or utcnow()), kind="flag",
        title=_first(p, "title", "titleVerb") or f"flag {_first(p, 'name')} changed", actor=who,
        detail=_first(p, "description", "shortDescription")[:4000],
        url=str(((p.get("_links") or {}).get("site") or {}).get("href", "")))]


def from_kubernetes(p: dict[str, Any]) -> list[ChangeEvent]:
    """A Kubernetes Event, or a list of them, for the reasons that change or explain something."""
    kinds = {"ScalingReplicaSet": "scale", "SuccessfulRescale": "scale", "Killing": "infra", "NodeNotReady": "infra",
             "Evicted": "infra", "OOMKilling": "infra", "BackOff": "infra", "FailedScheduling": "infra",
             "Unhealthy": "infra", "Preempted": "infra"}
    out = []
    for e in p.get("items") or [p]:
        reason, target = e.get("reason", ""), e.get("involvedObject") or e.get("regarding") or {}
        if reason not in kinds:
            continue
        name = str(target.get("name", ""))
        labels = target.get("labels") or (e.get("metadata") or {}).get("labels") or {}
        service = labels.get("app.kubernetes.io/name") or labels.get("app") or _workload(name, target.get("kind", ""))
        at = e.get("lastTimestamp") or e.get("eventTime") or (e.get("metadata") or {}).get("creationTimestamp")
        out.append(ChangeEvent(at=parse_ts(at or utcnow()), kind=kinds[reason], service=str(service),
                               title=f"{reason}: {_first(e, 'message', 'note')}"[:300],
                               id=f"{kinds[reason]}-k8s-{(e.get('metadata') or {}).get('uid', '')}"
                               if (e.get("metadata") or {}).get("uid") else ""))
    return out


def _workload(name: str, kind: str) -> str:
    """'cart-7d9f8b6c5-x2x4z' is a pod of 'cart'."""
    parts = name.split("-")
    drop = {"Pod": 2, "ReplicaSet": 1}.get(kind, 0)
    return "-".join(parts[:-drop]) if drop and len(parts) > drop else name


def parse_change(payload: dict[str, Any], github_event: str = "") -> list[ChangeEvent]:
    """Any supported webhook body. An event that is not a change gives an empty list."""
    if github_event:
        return from_github(github_event, payload)
    if "app" in payload and isinstance(payload["app"], dict) or payload.get("kind") == "Application":
        return from_argocd(payload)
    if "_links" in payload and "member" in payload:
        return from_launchdarkly(payload)
    if "involvedObject" in payload or "regarding" in payload or payload.get("kind") == "EventList":
        return from_kubernetes(payload)
    rows = payload.get("changes")
    if isinstance(rows, list):
        return [c for row in rows for c in from_generic(row)]
    return from_generic(payload)
