# Repo Launchpad Agent

给一个公开 Web 仓库，拿到可访问的本机预览和一份经过干净环境验证的试跑包。面向想快速试用项目、不想先在开发机上装一堆依赖的开发者。输入是实际开源仓库，不需要训练数据或故障样本。

## 快速开始

需要 Python 3.11+、Git 和运行 Linux 容器的 Docker Engine / Docker Desktop。Python 应用没有第三方依赖。从仓库根目录运行：

```powershell
python -m launchpad catalog
python -m launchpad launch https://github.com/mendhak/docker-http-https-echo --ttl 900
```

等待 `delivered` 后，输出包含 `preview`、`bundle` 和任务 ID。可以在浏览器打开仅本机可见的 `preview`，或解压 `delivery.zip` 查看 `report.json`、`manifest.json` 和 `replay.py`。执行 `python replay.py delivery.zip` 会加载包内镜像、创建新的网络和容器、重新跑验收，然后清理重放环境。重放不需要 Git、模型或网络下载，但机器需要支持镜像的 CPU 架构。

```powershell
python -m launchpad status <JOB_ID>
python -m launchpad events <JOB_ID>
python -m launchpad stop <JOB_ID>
```

如果 Docker Hub 不可达、但 Docker 官方库的 ECR 镜像可达，可在构建前设置 `LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR=1`（PowerShell 使用 `$env:LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR = '1'`）。这只切换目录显式列出的基础镜像来源。预览代理的 `python:3.12-slim` 会优先使用本机镜像；也可先拉取 Docker 官方库的 ECR 镜像，并用 `docker tag public.ecr.aws/docker/library/python:3.12-slim python:3.12-slim` 赋予本地标签。

## 多 Agent 模式

没有密钥时，默认 `policy` 模式使用目录内的确定性部署规则和验收合同。它不调用模型，也不会假装理解自由文本。配置一个兼容 Chat Completions 的接口后，`model` 模式启用两个独立的模型角色：

```powershell
$env:LAUNCHPAD_MODEL_URL = 'https://your-provider.example/v1/chat/completions'
$env:LAUNCHPAD_MODEL = 'your-model'
# LAUNCHPAD_MODEL_KEY 可由本地密钥管理器注入，localhost 服务可以不设置。
python -m launchpad launch https://github.com/mendhak/docker-http-https-echo --mode model --require 'GET /launchpad 返回 200 且 JSON 含请求方法'
```

- **部署 Agent** 从固定提交的 README、Dockerfile 和少量入口文件生成类型化配置，只能选择受信目录允许的端口和环境变量值。拿到失败证据后最多返工一次，不能改上游源码。
- **验收 Agent** 不依赖部署 Agent 的结论。它根据用户需求和项目文档制定额外的 HTTP 检查，不可删减目录的底线断言；第一轮和返工轮用同一套检查。无法表达为 HTTP GET/POST 断言的要求不属于当前能力。
- **Python Worker** 执行 Git、构建、容器管理、真实 HTTP 验收和打包。模型没有 shell 工具，进程已启动或模型说「成功」都不构成交付条件。

模型配置指向外部服务时会发送公开仓库文本、用户验收要求和第一轮失败的截断证据。模型输入只包含经过选择的片段，不传本机凭证。模型生成的检查只说明这些断言实际通过，不能保证自由文本里的每个要求都被正确翻译。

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
- SQLite 记录阶段与证据，文件锁防止同任务并发恢复。构建完成后持久化镜像 ID；`resume` 可跳过已完成的构建，接受阶段中断则从检查点重新创建沙箱。`cancel` 发出协作式信号，CLI 检测后停止命令并清理容器。中途异常退出后的残留由同一任务 `resume` 清理。
- `delivery.zip` 含应用和代理的镜像归档、镜像校验和、部署配置、原始验收断言、实测记录及独立重放程序。最初的试跑环境会在生成交付物前销毁。预览过期只回收运行环境和工作文件，不删除已交付 ZIP。构建镜像保留作本机缓存，本版不做全局镜像 GC。

### 队列和到期回收

```powershell
# 终端 1
python -m launchpad worker
# 终端 2
python -m launchpad launch https://github.com/mendhak/docker-http-https-echo --enqueue --ttl 120
```

`worker` 是单请求处理循环，也负责清理到期预览；长任务可能推迟下一轮清理。直接使用同步 `launch` 而没有运行 worker 时，用 `gc` 清理已过期的预览，或用 `stop <JOB_ID>` 立即回收。默认工作目录为 `.launchpad/`，也可用 `--state-dir` 隔离状态。

### 面试演示

1. `launch <REPO> --pause-after-build`，展示构建检查点。
2. `resume <JOB_ID>`，展示 `image_reused`、HTTP 证据和 `clean_room`，打开预览。
3. `stop <JOB_ID>`，销毁原预览。再单独运行交付包内的 `replay.py`，用原包重跑通过。

## 测试和扩展

```powershell
python -m unittest discover -s tests -v
python tools/docker_smoke.py --state-dir .launchpad/smoke
```

单测覆盖模型输出边界、HTTP 验收、不跟随重定向、镜像校验和、返工、任务锁和状态恢复。Docker 冒烟测试从真实公开仓库构建，暂停、恢复、打开预览、清理，再从交付包重放。新增项目时复制 `launchpad/catalog.json`，审查具体提交和 Dockerfile，然后用 `python -m launchpad --catalog <PATH> launch <REPO>` 启动。当前支持单服务 HTTP 项目，运行时需要外部服务、特殊凭证、自定义卷或多容器拓扑的仓库不在范围内。
