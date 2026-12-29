from __future__ import annotations

import json
import re
import shlex
from datetime import datetime
from typing import Any, Generic, TypeVar

from orchestrator.domain.models import (
    HostPathMount,
    Template,
    Webhook,
    WorkspaceConfigOverride,
)
from orchestrator.infra.kubernetes import KubernetesGateway
from orchestrator.infra.sandbox_crd import (
    TEMPLATE_ANNOTATION,
    TEMPLATE_GROUP,
    TEMPLATE_PLURAL,
    TEMPLATE_VERSION,
    SandboxCRDGateway,
)
from orchestrator.utils import utcnow

ModelT = TypeVar("ModelT")

_LABEL_ILLEGAL_RE = re.compile(r"[^a-zA-Z0-9._-]")
_LABEL_MAX_LEN = 63


def _sanitize_label_value(value: str) -> str:
    """将任意字符串转为合法的 K8s label value。

    - 非法字符（非 [a-zA-Z0-9._-]）替换为 ``_``
    - 首尾非字母数字字符去除（K8s 要求首尾为字母或数字）
    - 截断至 63 字符
    """
    sanitized = _LABEL_ILLEGAL_RE.sub("_", value)
    sanitized = sanitized.strip("._-")
    return sanitized[:_LABEL_MAX_LEN]


class _ConfigMapRepository(Generic[ModelT]):
    prefix = ""
    payload_key = ""
    base_selector = ""

    def __init__(self, gateway: KubernetesGateway) -> None:
        self.gateway = gateway

    def _name(self, identifier: str) -> str:
        return f"{self.prefix}-{identifier}"

    def _save_payload(self, identifier: str, payload: dict, labels: dict[str, str], annotations: dict[str, str] | None = None) -> None:
        self.gateway.create_or_update_json_configmap(
            name=self._name(identifier),
            labels=labels,
            payload_key=self.payload_key,
            payload=payload,
            annotations=annotations,
        )

    def _get_payload(self, identifier: str) -> tuple[object, dict]:
        return self.gateway.get_json_configmap(self._name(identifier), self.payload_key)

    def _list_payloads(self, selector: str | None = None) -> list[tuple[object, dict]]:
        return self.gateway.list_json_configmaps(
            label_selector=selector or self.base_selector,
            payload_key=self.payload_key,
        )

    def _delete_payload(self, identifier: str) -> None:
        self.gateway.delete_configmap(self._name(identifier))


_CPU_MILLI_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*$")
_MEMORY_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
_MEMORY_FACTORS = {
    "": 1.0 / (1024 * 1024),
    "Ki": 1.0 / 1024,
    "Mi": 1.0,
    "Gi": 1024.0,
    "Ti": 1024.0 * 1024.0,
    "K": 1000.0 / (1024 * 1024),
    "M": 1000.0 * 1000.0 / (1024 * 1024),
    "G": 1000.0 * 1000.0 * 1000.0 / (1024 * 1024),
}


def _parse_cpu_millicores(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("m"):
            return int(round(float(text[:-1])))
        return int(round(float(text) * 1000))
    except ValueError:
        return None


def _parse_memory_mb(value: Any) -> int | None:
    if value is None:
        return None
    match = _MEMORY_RE.match(str(value))
    if not match:
        return None
    factor = _MEMORY_FACTORS.get(match.group(2))
    if factor is None:
        return None
    return int(round(float(match.group(1)) * factor))


def _parse_k8s_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def template_from_sandbox_template_cr(
    template_id: str,
    cr: dict[str, Any],
    base: Template | None,
) -> Template:
    """Build a Template from a SandboxTemplate CR, keeping metadata from base."""
    metadata = cr.get("metadata") or {}
    annotations = metadata.get("annotations") or {}
    spec = cr.get("spec") or {}
    pod_template = spec.get("podTemplate") or {}
    pod_spec = pod_template.get("spec") or {}
    containers = pod_spec.get("containers") or []
    container = containers[0] if containers else {}

    volume_mounts = container.get("volumeMounts") or []
    mount_by_name = {
        mount.get("name"): mount for mount in volume_mounts if isinstance(mount, dict) and mount.get("name")
    }

    host_path_mounts: list[HostPathMount] = []
    for volume in pod_spec.get("volumes") or []:
        if not isinstance(volume, dict) or "hostPath" not in volume:
            continue
        if volume.get("name") == "envd":
            continue
        mount = mount_by_name.get(volume.get("name"))
        if not mount:
            continue
        host_path_mounts.append(
            HostPathMount(
                host_path=str((volume.get("hostPath") or {}).get("path") or ""),
                container_path=str(mount.get("mountPath") or ""),
                read_only=bool(mount.get("readOnly")),
            )
        )

    workspace: WorkspaceConfigOverride | None = None
    vcts = spec.get("volumeClaimTemplates") or []
    workspace_vct = next(
        (v for v in vcts if isinstance(v, dict) and (v.get("metadata") or {}).get("name") == "workspace"),
        vcts[0] if vcts else None,
    )
    if isinstance(workspace_vct, dict):
        vct_spec = workspace_vct.get("spec") or {}
        size = ((vct_spec.get("resources") or {}).get("requests") or {}).get("storage")
        workspace_mount = mount_by_name.get("workspace") or {}
        workspace = WorkspaceConfigOverride(
            enabled=True,
            mount_path=str(workspace_mount.get("mountPath") or "/workspace"),
            size=str(size) if size is not None else None,
            storage_class=vct_spec.get("storageClassName"),
        )
    elif base is not None:
        workspace = base.workspace

    resources = container.get("resources") or {}
    limits = resources.get("limits") or {}
    requests = resources.get("requests") or {}
    cpu_millicores = _parse_cpu_millicores(limits.get("cpu"))
    memory_mb = _parse_memory_mb(limits.get("memory"))
    cpu_request = _parse_cpu_millicores(requests.get("cpu"))
    memory_request = _parse_memory_mb(requests.get("memory"))
    if cpu_millicores is None and base is not None:
        cpu_millicores = base.cpu_millicores
    if memory_mb is None and base is not None:
        memory_mb = base.memory_mb
    if cpu_request == cpu_millicores:
        cpu_request = None
    if memory_request == memory_mb:
        memory_request = None

    raw_command = container.get("command") or []
    if raw_command:
        command = shlex.join(str(item) for item in raw_command)
    elif base is not None:
        command = base.command
    else:
        command = ""

    raw_env = container.get("env")
    if isinstance(raw_env, list):
        env = [
            f"{item.get('name')}={item.get('value', '')}"
            for item in raw_env
            if isinstance(item, dict) and item.get("name")
        ]
    elif base is not None:
        env = base.env
    else:
        env = []

    created_at = base.created_at if base is not None else (_parse_k8s_time(metadata.get("creationTimestamp")) or utcnow())
    updated_at = (
        base.updated_at
        if base is not None
        else (_parse_k8s_time(annotations.get("litterbox.io/updated-at")) or created_at)
    )

    return Template(
        id=template_id,
        name=base.name if base is not None else template_id,
        description=base.description if base is not None else "",
        image=str(container.get("image") or (base.image if base is not None else "")),
        command=command,
        env=env,
        cpu_millicores=cpu_millicores if cpu_millicores is not None else 0,
        cpu_request=cpu_request,
        memory_mb=memory_mb if memory_mb is not None else 0,
        memory_request=memory_request,
        host_path_mounts=host_path_mounts,
        workspace=workspace,
        ttl_seconds=base.ttl_seconds if base is not None else None,
        lifecycle=base.lifecycle if base is not None else None,
        metadata=base.metadata if base is not None else {},
        created_at=created_at,
        updated_at=updated_at,
    )


class TemplateRepository(_ConfigMapRepository[Template]):
    prefix = "template"
    payload_key = "template.json"
    base_selector = "app=litterbox,component=template"

    def __init__(self, gateway: KubernetesGateway) -> None:
        super().__init__(gateway)
        self.sandbox_templates = SandboxCRDGateway(
            gateway,
            gateway.settings,
            group=TEMPLATE_GROUP,
            version=TEMPLATE_VERSION,
            plural=TEMPLATE_PLURAL,
        )

    def save(self, template: Template) -> Template:
        self._save_payload(
            template.id,
            template.model_dump(mode="json"),
            {"app": "litterbox", "component": "template"},
            annotations={"litterbox.io/updated-at": template.updated_at.isoformat()},
        )
        return template

    def _load_cm_template(self, template_id: str) -> Template:
        cm, payload = self._get_payload(template_id)
        payload["created_at"] = cm.metadata.creation_timestamp
        updated = (cm.metadata.annotations or {}).get("litterbox.io/updated-at")
        payload["updated_at"] = updated or cm.metadata.creation_timestamp
        return Template.model_validate(payload)

    @staticmethod
    def _annotation_base(cr: dict[str, Any]) -> Template | None:
        annotations = (cr.get("metadata") or {}).get("annotations") or {}
        raw = annotations.get(TEMPLATE_ANNOTATION)
        if not raw:
            return None
        try:
            return Template.model_validate(json.loads(raw))
        except Exception:
            return None

    def _base_for_cr(self, template_id: str, cr: dict[str, Any]) -> Template | None:
        base = self._annotation_base(cr)
        if base is not None:
            return base
        try:
            return self._load_cm_template(template_id)
        except Exception:
            return None

    def get(self, template_id: str) -> Template:
        try:
            cr = self.sandbox_templates.get(template_id)
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status", None)
            if status != 404:
                raise
            cr = None
        if cr is None:
            return self._load_cm_template(template_id)
        return template_from_sandbox_template_cr(template_id, cr, self._base_for_cr(template_id, cr))

    def list(self) -> list[Template]:
        templates: list[Template] = []
        for cr in self.sandbox_templates.list():
            template_id = str((cr.get("metadata") or {}).get("name") or "")
            if not template_id:
                continue
            try:
                base = self._base_for_cr(template_id, cr)
                templates.append(template_from_sandbox_template_cr(template_id, cr, base))
            except Exception:
                continue
        return templates

    def delete(self, template_id: str) -> None:
        self._delete_payload(template_id)


class WebhookRepository(_ConfigMapRepository[Webhook]):
    prefix = "webhook"
    payload_key = "webhook.json"
    base_selector = "app=litterbox,component=webhook"

    def save(self, webhook: Webhook) -> Webhook:
        self._save_payload(
            webhook.id,
            webhook.model_dump(mode="json"),
            {
                "app": "litterbox",
                "component": "webhook",
                "litterbox.io/user-id": _sanitize_label_value(webhook.user_id),
            },
        )
        return webhook

    def get(self, webhook_id: str) -> Webhook:
        _, payload = self._get_payload(webhook_id)
        return Webhook.model_validate(payload)

    def list(self, user_id: str = "") -> list[Webhook]:
        selector = self.base_selector
        if user_id:
            selector += f",litterbox.io/user-id={_sanitize_label_value(user_id)}"
        webhooks: list[Webhook] = []
        for _, payload in self._list_payloads(selector):
            try:
                webhooks.append(Webhook.model_validate(payload))
            except Exception:
                continue
        return webhooks

    def delete(self, webhook_id: str) -> None:
        self._delete_payload(webhook_id)
