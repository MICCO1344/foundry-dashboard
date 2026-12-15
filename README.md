# Foundry Usage & Cost Dashboard

这是一个基于 Flask 的 Azure AI Foundry 成本和 Token 指标仪表板。它从 Azure Monitor 获取估算成本，可持续监控阈值，并通过 Teams、企业微信或邮件发送告警。

> 显示的是 Azure Monitor 估算指标，不是 Azure Cost Management 最终账单。指标按小时聚合，数据可能有延迟。

## 从零部署（Windows）

### 1. 准备环境

- Windows 10/11，并已安装 Conda、Python 3.10+ 和 Azure CLI。
- 当前 Windows 用户有权查询目标 Azure 订阅与资源的 Azure Monitor 指标。
- 部署时可以访问 Python 包索引。
- 将整个项目目录放在不会随意移动的位置。

在 PowerShell 中确认 Conda 环境和 Azure CLI：

```powershell
conda env list
conda run -n foundry-dashboard python --version
az --version
```

如果环境名不是 `foundry-dashboard`，后续命令都替换为实际 Conda 环境名。如果没有 Azure CLI 登录，先执行：

```powershell
az login --use-device-code
az account show
```

### 2. 安装依赖并注册后台任务

在 PowerShell 中切换到项目目录，然后运行：

```powershell
Set-Location 'C:\path\to\foundry-dashboard'
conda run -n foundry-dashboard powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy.ps1
```

部署脚本会：

1. 在 Conda 环境中检查 Python 版本并安装 `requirements.txt` 依赖。
2. 检查 Azure CLI 登录；未登录时启动设备代码登录。
3. 在 Windows 任务计划程序注册并启动仪表板和监控任务。
4. 尝试打开 `http://127.0.0.1:5000`。

如果不使用 Conda，可在已安装 Python 的 PowerShell 中运行 `.\deploy.ps1`；脚本会在项目目录创建 `.venv`。仪表板默认只监听本机 `127.0.0.1:5000`。

### 3. 验证部署

浏览器打开 [http://127.0.0.1:5000](http://127.0.0.1:5000)，或在 PowerShell 验证：

```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5000
Get-ScheduledTask -TaskName 'FoundryCostMonitor-*' |
    Select-Object TaskName, State
```

应能访问仪表板，并看到 `FoundryCostMonitor-Dashboard` 和 `FoundryCostMonitor-Worker` 任务处于运行状态。

### 4. 启用默认后台成本监控

如需先启动成本采集、稍后再配置告警渠道，在项目目录执行：

```powershell
conda run -n foundry-dashboard python .\configure_monitor.py
```

该脚本仅在尚无配置文件时写入默认配置，不会覆盖已存在的配置：

- 默认订阅：`b69f7adf-a70f-4436-bd2c-67c65598b227`
- 范围：订阅中全部 Cognitive Services 资源
- 统计最近 7 天，刷新间隔 5 分钟
- 告警阈值 `$1 USD`，持续超阈值时每 30 分钟重复告警
- 初始不选择通知渠道：后台会采集成本，但不会发送告警

如果刚才已打开仪表板，运行完此命令后请刷新网页以载入新配置。

### 5. 配置告警渠道

1. 在仪表板选择资源范围、时间范围、刷新间隔、阈值和重复告警间隔。
2. 选择 Teams、企业微信或邮件，并在对应字段填写 Webhook/SMTP 凭据。
3. 点击“保存配置到本机”。

取消勾选某个通知渠道并保存后，后台将停止向该渠道发送自动告警，其他仍勾选的渠道不受影响；取消全部渠道则只采集、不推送。监控任务会自动读取保存后的配置，无需重启任务或保持网页打开；通常在 30 秒内生效。仅修改勾选状态但未保存，不会更改后台告警配置。

配置保存在 `%LOCALAPPDATA%\FoundryCostMonitor\config.json`，日志保存在 `%LOCALAPPDATA%\FoundryCostMonitor\logs`。配置文件包含通知凭据并以本机明文 JSON 保存，请勿分享、提交到版本库或放在共享目录。

## 持续运行条件

- 任务以当前 Windows 用户身份运行；用户需保持登录，设备不能关机或休眠。注销后任务停止，下次登录会自动启动。
- Azure CLI 登录令牌可能过期；如日志显示认证错误，运行 `az login` 后重启监控任务。
- Azure Monitor 成本指标按小时聚合。缩短刷新间隔不会让服务端指标更实时。
- 达到阈值后会按配置间隔重复发送；成本降到阈值以下后，告警冷却状态重置。

## 管理任务

在项目目录的 PowerShell 中执行：

```powershell
# 查看任务状态
Get-ScheduledTask -TaskName 'FoundryCostMonitor-*' |
    Select-Object TaskName, State

# 重新启动任务
Stop-ScheduledTask -TaskName 'FoundryCostMonitor-Dashboard'
Stop-ScheduledTask -TaskName 'FoundryCostMonitor-Worker'
Start-ScheduledTask -TaskName 'FoundryCostMonitor-Dashboard'
Start-ScheduledTask -TaskName 'FoundryCostMonitor-Worker'

# 移除登录启动任务；不会删除项目、虚拟环境或监控配置
.\deploy.ps1 -Uninstall
```

更新项目代码或依赖后，先停止两个任务，再重新运行部署命令：

```powershell
Stop-ScheduledTask -TaskName 'FoundryCostMonitor-Dashboard'
Stop-ScheduledTask -TaskName 'FoundryCostMonitor-Worker'
conda run -n foundry-dashboard powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy.ps1
```

部署脚本更新依赖并重新注册、启动任务。标准输出日志为 `dashboard.log` 和 `monitor.log`，标准错误日志为 `dashboard.stderr.log` 和 `monitor.stderr.log`；每次任务重新启动时，上一份日志会保留为对应的 `.previous` 文件。

## 故障排查

- **网页打不开**：检查 `FoundryCostMonitor-Dashboard` 是否运行，并查看 `%LOCALAPPDATA%\FoundryCostMonitor\logs\dashboard.stderr.log`。
- **监控未读取配置**：确认 `%LOCALAPPDATA%\FoundryCostMonitor\config.json` 存在。首次配置可运行 `configure_monitor.py`；如果配置已经存在，请在网页修改并保存，不要重复运行初始化脚本。
- **Azure 查询失败**：运行 `az account show` 确认登录账号和订阅，再运行 `az login` 重新登录；查看 `monitor.stderr.log`。
- **超过阈值但没有通知**：检查页面是否选中了通知渠道、凭据是否正确并已保存，然后查看 `monitor.stderr.log`。
- **查看日志**：

  ```powershell
  Get-Content "$env:LOCALAPPDATA\FoundryCostMonitor\logs\monitor.stderr.log" -Tail 50
  ```

## 手动启动（不注册任务）

在项目目录打开两个 PowerShell 窗口。Conda 环境下分别运行：

```powershell
conda run -n foundry-dashboard python .\foundry_dashboard.py
conda run -n foundry-dashboard python .\foundry_monitor.py
```

非 Conda 环境可将命令中的 `conda run -n foundry-dashboard python` 替换为 `.\.venv\Scripts\python.exe`。关闭相应进程后，手动启动的服务会停止。

## 指标

- `FoundryModelEstimatedCost`
- `InputTokens`
- `OutputTokens`
- `TotalTokens`
