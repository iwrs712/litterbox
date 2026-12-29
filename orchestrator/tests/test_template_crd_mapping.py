from __future__ import annotations

from datetime import datetime, timezone

from orchestrator.domain.models import Template, WorkspaceConfigOverride
from orchestrator.infra.repositories import template_from_sandbox_template_cr


def _base_template() -> Template:
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    return Template(
        id="sandbox-agent",
        name="sandbox-agent",
        description="desc",
        image="old-image",
        command="",
        env=["NODE_OPTIONS=--max-old-space-size=1536"],
        cpu_millicores=500,
        memory_mb=2048,
        workspace=WorkspaceConfigOverride(
            enabled=True,
            mount_path="/workspace",
            size="1Gi",
            storage_class="litterbox-workspace-lvm",
        ),
        ttl_seconds=36000,
        metadata={"runtime": "sandbox-agent"},
        created_at=now,
        updated_at=now,
    )


def _sandbox_template_cr() -> dict:
    return {
        "metadata": {
            "name": "sandbox-agent",
            "creationTimestamp": "2026-09-01T03:05:46Z",
        },
        "spec": {
            "podTemplate": {
                "spec": {
                    "runtimeClassName": "kata-fc",
                    "containers": [
                        {
                            "name": "main",
                            "image": "new-image",
                            "command": [],
                            "env": [
                                {"name": "NODE_OPTIONS", "value": "--max-old-space-size=1536"},
                                {"name": "PIP_INDEX_URL", "value": "https://mirror/pypi"},
                            ],
                            "resources": {
                                "limits": {"cpu": "500m", "memory": "2048Mi", "ephemeral-storage": "12Gi"},
                                "requests": {"cpu": "500m", "memory": "2048Mi", "ephemeral-storage": "256Mi"},
                            },
                            "volumeMounts": [
                                {"name": "workspace", "mountPath": "/workspace"},
                                {
                                    "name": "envd",
                                    "mountPath": "/opt/litterbox/envd/sandbox-agent",
                                    "readOnly": True,
                                },
                                {
                                    "name": "host-mount-0",
                                    "mountPath": "/host-data",
                                    "readOnly": True,
                                },
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "envd",
                            "hostPath": {"path": "/opt/litterbox/bin/sandbox-agent", "type": "File"},
                        },
                        {
                            "name": "host-mount-0",
                            "hostPath": {"path": "/data/on/host", "type": "DirectoryOrCreate"},
                        },
                    ],
                }
            },
            "volumeClaimTemplates": [
                {
                    "metadata": {"name": "workspace"},
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "storageClassName": "kata-directvolume",
                        "resources": {"requests": {"storage": "1Gi"}},
                    },
                }
            ],
        },
    }


def test_maps_runtime_fields_from_cr_and_keeps_template_metadata():
    template = template_from_sandbox_template_cr("sandbox-agent", _sandbox_template_cr(), _base_template())

    assert template.id == "sandbox-agent"
    assert template.name == "sandbox-agent"
    assert template.description == "desc"
    assert template.image == "new-image"
    assert template.env == [
        "NODE_OPTIONS=--max-old-space-size=1536",
        "PIP_INDEX_URL=https://mirror/pypi",
    ]
    assert template.cpu_millicores == 500
    assert template.cpu_request is None
    assert template.memory_mb == 2048
    assert template.memory_request is None
    assert template.workspace is not None
    assert template.workspace.enabled is True
    assert template.workspace.mount_path == "/workspace"
    assert template.workspace.size == "1Gi"
    assert template.workspace.storage_class == "kata-directvolume"
    assert template.ttl_seconds == 36000
    assert template.metadata == {"runtime": "sandbox-agent"}
    assert [(m.host_path, m.container_path, m.read_only) for m in template.host_path_mounts] == [
        ("/data/on/host", "/host-data", True)
    ]


def test_maps_cr_without_base():
    template = template_from_sandbox_template_cr("orphan", _sandbox_template_cr(), None)

    assert template.id == "orphan"
    assert template.name == "orphan"
    assert template.image == "new-image"
    assert template.cpu_millicores == 500
    assert template.memory_mb == 2048
    assert template.workspace is not None
    assert template.workspace.storage_class == "kata-directvolume"
    assert template.ttl_seconds is None
    assert template.created_at == datetime(2026, 9, 1, 3, 5, 46, tzinfo=timezone.utc)
