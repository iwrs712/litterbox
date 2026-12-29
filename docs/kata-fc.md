# Kata-FC 运行时与块设备方案

当前 Litterbox 沙箱运行在 **kata-fc**（Kata Containers 4.0.0 + Firecracker 1.12.1）上，
`/workspace` 使用 **kata-directvolume** 块设备并预置 golden 卷，rootfs 使用 **containerd devmapper** thin 快照。
架构图见 `docs/imgs/litterbox-sandbox-architecture.mmd`（及导出的 `.svg` / `.png`）。

## 1. 整体链路

```text
客户端 → Traefik → orchestrator-service
  → 创建 SandboxClaim（warmPoolRef = 模板名）
  → SandboxClaim controller 领养 SandboxWarmPool 中的预热 Sandbox（≈87ms）
     或按 SandboxTemplate 冷建（≈3.7s）
  → Sandbox controller 创建 Pod + workspace PVC
  → kubelet → kata-directvolume CSI（PVC）+ containerd devmapper（rootfs）
  → kata-fc runtime → Firecracker microVM
```

orchestrator 通过环境变量选择运行时与存储：

```text
ORCHESTRATOR__KUBERNETES__RUNTIME_CLASS=kata-fc
ORCHESTRATOR__WORKSPACE__STORAGE_CLASS=kata-directvolume
```

模板的 `podTemplate.spec.runtimeClassName` 为 `kata-fc`，`volumeClaimTemplates` 中的 `workspace`
使用 StorageClass `kata-directvolume`（1Gi；plus/pro 分别为 5Gi/10Gi）。

## 2. Guest 内块设备布局

Kata-FC 下每个容器都有一块独立的 rootfs 块设备，再加上 workspace 盘：

| 设备 | 大小 | 内容 | 来源 |
|---|---:|---|---|
| `vda` | 256M | Kata guest 自身 rootfs（VM 启动盘） | 宿主机 `kata-containers.img`，所有 VM 共享 |
| `vdb` | 5G | **pause 容器** rootfs | containerd devmapper Active 快照（父层为 pause 镜像 committed 层） |
| `vdc` | 5G | **业务容器** rootfs（`/`，镜像 + 可写层） | containerd devmapper Active 快照（父层为 sandbox-agent 镜像顶层） |
| `vdd` | 1G | **`/workspace`** | kata-directvolume rawdisk |

说明：

- 5G 是 `base_image_size` 的**虚拟容量**，实际占用按 thin pool 写入块计算；pause 容器内容极小，几乎不占空间。
- 同一 Pod 每多一个 sidecar 容器就会再多一块 5G 虚拟 rootfs 设备。
- `/` 是镜像 ext4（可用 ~4.9G，sandbox-agent 镜像可见内容约 2.6G，剩余 ~2.1G 可写）。
- **rootfs 是临时的**：TTL suspend 删除 Pod 时 devmapper Active 快照被回收，resume 时从镜像 committed 层新建空可写层；
  只有 `/workspace`（`vdd`）在 suspend/resume 后保留数据。

## 3. Rootfs：containerd devmapper

配置文件 `/var/lib/rancher/k3s/agent/etc/containerd/config-v3.toml.d/10-devmapper.toml`
（备份 `10-devmapper.toml.bak-10g`）：

```toml
[plugins."io.containerd.snapshotter.v1.devmapper"]
  pool_name = "devpool"
  root_path = "/var/lib/containerd/devmapper"
  base_image_size = "5GB"
  discard_blocks = true
```

- `devpool` 是基于 loop 文件的 30GiB thin-pool（data/meta 位于 `/var/lib/containerd/devmapper`）。
- 已预解包 5 个镜像的 180 个 committed 层（`sandbox-agent` watch/mcp、`ubuntu:24.04`、
  `pai/agent:1.0`、`pai/hermes-agent:0.17.0-saas-acp`）；新 Pod 只创建 2 个 Active 快照（pause/main）。
- 镜像预解包（以 sandbox-agent 为例）：

```bash
k3s ctr -n k8s.io images pull --local --platform linux/amd64 \
  --snapshotter devmapper --user "$HARBOR_USER_PASS" \
  registry.runlet.cn/litterbox/sandbox-agent:<tag>
```

- devpool 使用量约 12GiB / 30GiB（大部分为预解包镜像层）；扩容/清理前注意水位。

## 4. `/workspace`：kata-directvolume CSI

### 4.1 组件

- namespace `kata-directvolume` 的 DaemonSet `csi-kata-directvol-plugin`：
  `kata-directvolume` 驱动 + `csi-provisioner` + `node-driver-registrar` + `liveness-probe`。
- 镜像：`registry.runlet.cn/litterbox/kata-directvolume:4.0.0-golden3`
  （基于 Kata 4.0.0 `csi-kata-directvolume` 源码构建，包含下述补丁）。
- 关键启动参数：`--storagepath=/var/lib/kata-directvol-storages`、
  `--goldenimage=/var/lib/kata-directvol-golden/golden-v1.img`。
- 关键 hostPath：`/var/lib/kata-directvol-storages`（rawdisk）、
  `/var/lib/kata-directvol-golden`（golden，只读）、
  `/run/kata-containers/shared/direct-volumes`（mountInfo.json）、kubelet plugins/pods、`/dev`。
- StorageClass `kata-directvolume`：

```yaml
provisioner: directvolume.csi.katacontainers.io
reclaimPolicy: Delete
volumeBindingMode: WaitForFirstConsumer
parameters:
  katacontainers.direct.volume/volumetype: directvol
  katacontainers.direct.volume/fstype: ext4
```

### 4.2 流程

```text
CreateVolume（CSI provisioner）
  └─ 分配 volumeID，记录 state（/csi-persist-data）

NodeStageVolume（kubelet 启动 Pod 时）
  1. CreateDirectBlockDevice：在 /var/lib/kata-directvol-storages/<volumeID>/
     创建 directvol-rawdisk.<size>M（fallocate 预分配）
  2. SeedGoldenImage：若盘上无 ext4 魔数（offset 1080）且配置了 --goldenimage，
     把 golden-v1.img 拷贝进 rawdisk；若盘大于 golden 则 e2fsck -f -y + resize2fs 扩满
  3. 把 rawdisk 所在目录 bind mount 到 staging path
  4. SafeFormatWithFstype：已有 ext4 则跳过 mkfs；空白盘执行 mkfs.ext4 -F -m0

NodePublishVolume
  - 把 staging path bind mount 到 kubelet publish path
  - 写 /run/kata-containers/shared/direct-volumes/<base64(targetPath)>/mountInfo.json
    {"volume-type":"directvol","device":"<rawdisk>","fstype":"ext4","options":["rw"],...}

Kata Go runtime（containerd-shim-kata-v2）
  - container.go 对 bind mount 查询 mountInfo.json，把 source 替换为 rawdisk 设备、fstype=ext4
  - createDeviceInfo → Firecracker hotplugBlockDevice，作为 virtio-mmio 块设备挂给 VM
  - guest 内 kata-agent 以 guest root 挂载 ext4 到 /workspace（容器无需 privileged）
```

### 4.3 相比上游 Kata 4.0.0 CSI 的补丁

- 注入 `main.version`，避免 CSI `GetPluginInfo` 报 `Driver is missing version`；
- `mountInfo.json` 的 `options` 只保留 `rw`/`ro`（去掉 `bind`，否则 Kata 4.0.0 agent 对块设备做 `MS_BIND` mount 失败）；
- `NodeUnstageVolume` 不再删除 rawdisk（原实现会在 Pod 删除时清空 PVC 数据），改由 `DeleteVolume` 通过
  `RemoveDirectBlockDevice` 释放；
- 新增 `--goldenimage` 与 `SeedGoldenImage`（golden 灌盘 + 大卷 resize）。

### 4.4 Golden 卷

- 位置：`/var/lib/kata-directvol-golden/golden-v1.img`（1GiB ext4，稀疏实际约 199M）。
- 内容：

```text
/workspace/.pnpm-store   190M（pnpm store v11）
/workspace/.npm-store
/workspace/.pnpm-cache
```

- 生成方式：临时 kata-fc Pod 挂 1Gi directvolume，把镜像内 `/opt/litterbox/pnpm-store` 拷入
  `/workspace/.pnpm-store` 并 `sync`，删除 Pod 后把 rawdisk 拷出作为 golden 镜像。
- 仅对**新建卷**生效：已有 ext4 签名的卷（suspend→resume）跳过拷贝，不会覆盖用户数据。
- 大于 golden 的卷（2Gi/5Gi/10Gi）会自动 `resize2fs` 撑满。
- 模板环境变量（通过模板 API 写入 `SandboxTemplate`）：

```text
LITTERBOX_PNPM_STORE_DIR=/workspace/.pnpm-store   # 模板脚本 pnpm --store-dir 使用
npm_config_cache=/workspace/.npm-store            # npm cache
```

  pnpm 11 默认 store 位于 workspace 同盘的 `/workspace/.pnpm-store/v11`，无需额外配置。
- 代价：每个新建 workspace 拷贝约 1GiB（实测约 2s），每个沙箱 rawdisk 仍占约 1GiB 真实磁盘；
  存储当前在宿主 ext4（不支持 reflink），后续可迁移到 XFS reflink 实现零拷贝。

## 5. envd 注入

- Pod 模板通过 hostPath 挂载 `/opt/litterbox/bin/sandbox-agent` 到
  `/opt/litterbox/envd/sandbox-agent`（readOnly），postStart 启动
  `sandbox-agent daemon --host 0.0.0.0 --port 49983 --filesystem-root /`。
- kata-fc 下该 hostPath 文件会被 Kata 复制到 guest 的只读 tmpfs（`tmpfs on /opt/litterbox/envd/sandbox-agent`），
  容器无 privileged、无 volumeDevices。
- orchestrator 的 envd 代理直连 Pod IP `:49983`（Pod IP 缓存 5s + httpx 连接池）。

## 6. TTL 与生命周期

- TTL 扫描由 Celery Beat（`orchestrator-beat`，每 2s）发 `ttl_sweep` 任务，`orchestrator-worker` 执行，
  Redis 锁 `litterbox:ttl-sweep:lock` 防并发；API 挂掉不影响回收。
- 一阶段（TTL 到期）：把 `Sandbox.spec.operatingMode` 改为 `Suspended` 并给 Claim 打
  `litterbox.io/ttl-suspended-at`；agent-sandbox controller 删除 Pod，保留 Sandbox / PVC（vdd）。
- 二阶段（暂停满 `suspended_retention_seconds`，默认 7 天）：删除 Claim → 级联删除 Sandbox、Pod、PVC，
  CSI `DeleteVolume` 删除 rawdisk。
- resume：`operatingMode=Running`，controller 重建 Pod 并挂回同名 PVC；golden 不会重新灌入。

## 7. 已验证指标（同镜像 / 同 envd / 500m·2Gi）

| 场景 | kata-fc | kata-clh |
|---|---:|---:|
| 池化领养 | ≈87ms | — |
| 冷建（经 orchestrator） | ≈3.7s | ≈4.6s |
| rootfs 2 万空文件创建 / 删除 | 280 / 109 ms | 2226 / 1283 ms |
| rootfs 小文件写+fsync（200 个） | 41 ms | 827 ms |
| rootfs 4K 随机读 | 32.7k IOPS | 9.4k IOPS |
| /workspace 2 万空文件创建 / 删除 | 214 / 119 ms | 2221 / 1319 ms |
| /workspace 4K 写后 fsync | 0.14 ms | 51.3 ms |
| 空闲宿主 PSS | 268 MiB（2 进程） | 355 MiB（4 进程） |
| envd 执行 `echo ok` 往返 | 1.47 ms | 6.99 ms |

## 8. 已知限制 / 注意事项

- kata-fc 无 balloon/FPR，firecracker RSS 随 guest 页缓存只涨不降，按历史高水位规划单机密度。
- devpool 30GiB 与 directvolume rawdisk 都在宿主 NVMe 根分区；每个 workspace 约 1GiB，
  注意 suspended 沙箱保留 7 天带来的磁盘水位。
- 新建 workspace 的 golden 拷贝走 ext4 实拷贝（~2s）；迁移 XFS reflink 可消除。
- `lrb7s` 等历史 PVC 不会自动迁移到 golden；新建模板需要手动带上
  `LITTERBOX_PNPM_STORE_DIR` / `npm_config_cache` 环境变量。
- 2026-12 起集群所有模板均已切换 `kata-fc` + `kata-directvolume`，旧的
  `litterbox-workspace-lvm`（OpenEBS LVM）StorageClass 保留但未使用。
