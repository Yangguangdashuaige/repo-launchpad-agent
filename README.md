# Repo Launchpad Agent

给一个公开 Web 仓库，拿到可访问的本机预览和一份经过干净环境验证的试跑包。面向想快速试用项目、不想先在开发机上装一堆依赖的开发者。输入是实际开源仓库，不需要训练数据或故障样本。

## 用窗口启动

Windows 需要 Python 3.11+（包含 Tcl/Tk，且 Python 或 Python Launcher 可从 PATH 找到）、Git 和运行 Linux 容器的 Docker Desktop。不需要安装第三方 Python 包。

1. 打开 Docker Desktop，然后双击项目根目录的 **`Launchpad.vbs`**。如果系统已关联 `.pyw`，也可以双击 `Launchpad.pyw`。
2. 从下拉框选一个仓库。第一次选默认的 HTTP Echo 和 **规则模式（无需模型）**，直接点 **开始试跑**。
3. 在窗口里等到 **已交付**，点 **打开预览** 或 **另存 ZIP**。窗口下方会显示构建、验收及交付记录。
4. 点 **关闭预览** 后，可以用 **重放 ZIP** 选中刚保存的文件。应用会在新沙箱中重新验收，并显示结果。这个过程不需要访问仓库、下载依赖或调用模型。

窗口保存历史任务与检查点。在运行中可以取消，选中历史任务后可以恢复。预览到期会在窗口运行期间自动回收，正常退出也会关闭预览，交付 ZIP 不会被删除。默认数据目录是项目根目录的 `.launchpad/`。

## 多 Agent 模式

第一次打开窗口会从 `.env.example` 创建项目根目录的 **`.env`**。点 **编辑 .env**，替换这几项并保存，不需要在 PowerShell 里设置环境变量：

```dotenv
LAUNCHPAD_MODEL_URL=https://your-provider.example/v1/chat/completions
LAUNCHPAD_MODEL=your-model
LAUNCHPAD_MODEL_KEY=
LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR=0
```

URL 填完整的 Chat Completions 端点。服务需要认证时在本地填写 `LAUNCHPAD_MODEL_KEY`，不需要认证时留空。真实 `.env` 已被 Git 忽略，请勿把密钥写进 `.env.example`。

配置好后点 **刷新配置**，或在模式下拉框选 **模型模式（双 Agent）**。按需在窗口填写验收要求，例如「检查 GET /launchpad 返回 200，且响应包含请求方法」，然后点 **开始试跑**。每次开始或恢复都会重读 `.env`，无需重开窗口。**规则模式**不调用模型，只使用目录内的确定性部署与验收规则。

本机 Docker Hub 不可达时，可在同一个 `.env` 里把 `LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR` 改成 `1`，切换已列出的 Docker 官方基础镜像，并在缺少代理镜像时从 ECR 下载。模型配置指向外部服务时，会向该服务发送公开仓库片段、用户验收要求及有限的失败证据。

- **部署 Agent** 从固定提交的 README、Dockerfile 和少量入口文件生成类型化配置，只能选择受信目录允许的端口和环境变量值。拿到失败证据后最多返工一次，不能改上游源码。
- **验收 Agent** 不依赖部署 Agent 的结论。它根据用户需求和项目文档制定额外的 HTTP 检查，不可删减目录的底线断言；第一轮和返工轮用同一套检查。无法表达为 HTTP GET/POST 断言的要求不属于当前能力。
- **Python Worker** 执行 Git、构建、容器管理、真实 HTTP 验收和打包。模型没有 shell 工具，进程已启动或模型说「成功」都不构成交付条件。

模型生成的检查只说明这些断言实际通过，不能保证自由文本里的每个要求都被正确翻译。

## 隔离、恢复和产物

```text
checkout -> build -> independent acceptance plan -> preview trial
                                                       | rejected
                                                       +-> revise once -> same checks
                                                       |
                                                       v passed
candidate ZIP -> destroy trial -> load ZIP in fresh sandbox -> delivered -> expired
```

- 固定 Git SHA 的受信目录是构建边界。镜像构建可使用默认构建网络下载依赖，不承诺构建出站白名单。项目不执行任意用户提交的陌生 Dockerfile，也不定位为多租户托管或恶意代码隔离系统。
- 应用运行在独立内部网络，根文件系统只读，有限可写 `/tmp`，无宿主机挂载、凭证或 Docker socket。固定目标的 TCP 代理是唯一预览入口，只发布在 `127.0.0.1`；验收和用户访问走同一个入口。运行时限制 CPU、内存、进程数和日志大小。
- SQLite 记录阶段与证据，文件锁防止同一任务并发恢复。构建完成后持久化镜像 ID，恢复时可跳过已完成的构建，中途异常退出后的残留由同一任务恢复时清理。取消操作发出协作式信号，Worker 停止命令并清理容器。
- `delivery.zip` 含应用和代理的镜像归档、镜像校验和、部署配置、原始验收断言、实测记录及独立重放程序。最初的试跑环境会在生成交付物前销毁。预览过期只回收运行环境和工作文件，不删除已交付 ZIP。构建镜像保留作本机缓存，本版不做全局镜像 GC。

### 面试演示

1. 勾选 **构建后暂停**，点 **开始试跑**，展示构建检查点。
2. 点 **恢复任务**，看记录中的 **复用已有镜像** 和 **新沙箱复验**，再打开预览。
3. 点 **关闭预览**，随后 **重放 ZIP**，展示没有原环境也能再次验收通过。

受信项目在 `launchpad/catalog.json` 中维护。新增仓库前应审查其 Dockerfile 并固定提交。当前支持单服务 HTTP 项目，运行时需要外部服务、特殊凭证、自定义卷或多容器拓扑的仓库不在范围内。
