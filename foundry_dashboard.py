from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import tempfile
from typing import Any

import requests
import os
import smtplib
from pathlib import Path
from threading import Lock
from email.message import EmailMessage
from azure.identity import AzureCliCredential, DefaultAzureCredential
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)
DEFAULT_RESOURCE_ID = "/subscriptions/b69f7adf-a70f-4436-bd2c-67c65598b227/resourceGroups/test/providers/Microsoft.CognitiveServices/accounts/micco0902"
METRIC_URL = "https://management.azure.com{resource}/providers/Microsoft.Insights/metrics"
METRIC_NAMESPACE = "Microsoft.CognitiveServices/accounts"
METRICS = {"Estimated Cost (USD)": "FoundryModelEstimatedCost", "Input Tokens": "InputTokens", "Output Tokens": "OutputTokens", "Total Tokens": "TotalTokens"}
ALERT_STATE = {"last_sent_at": None, "last_cost": 0.0}
ALERT_LOCK = Lock()


def get_monitor_config_path() -> Path:
    override = os.environ.get("FOUNDRY_MONITOR_CONFIG")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path.home() / ".config"
    return base / "FoundryCostMonitor" / "config.json"


MONITOR_CONFIG_PATH = get_monitor_config_path()


def load_monitor_config() -> dict[str, Any] | None:
    if not MONITOR_CONFIG_PATH.exists():
        return None
    try:
        with MONITOR_CONFIG_PATH.open("r", encoding="utf-8") as config_file:
            config = json.load(config_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"读取监控配置失败：{MONITOR_CONFIG_PATH}: {exc}") from exc
    if not isinstance(config, dict):
        raise RuntimeError(f"监控配置格式无效：{MONITOR_CONFIG_PATH}")
    return config


def save_monitor_config(config: dict[str, Any]) -> None:
    MONITOR_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=MONITOR_CONFIG_PATH.parent,
            delete=False,
        ) as config_file:
            json.dump(config, config_file, ensure_ascii=False, indent=2)
            config_file.write("\n")
            temp_path = config_file.name
        os.replace(temp_path, MONITOR_CONFIG_PATH)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def normalize_monitor_config(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("配置内容必须是 JSON 对象")
    try:
        days = int(body.get("days", 7))
        threshold = float(body.get("threshold", 1))
        refresh_minutes = int(body.get("refresh_minutes", 5))
        alert_interval_minutes = int(body.get("alert_interval_minutes", 30))
    except (TypeError, ValueError) as exc:
        raise ValueError("天数、阈值及刷新/告警间隔必须是有效数字") from exc
    if not 1 <= days <= 30:
        raise ValueError("时间范围必须在 1 到 30 天之间")
    if not math.isfinite(threshold) or threshold < 0:
        raise ValueError("告警阈值必须是大于或等于 0 的有限数字")
    if not 1 <= refresh_minutes <= 1440:
        raise ValueError("自动刷新间隔必须在 1 到 1440 分钟之间")
    if not 1 <= alert_interval_minutes <= 1440:
        raise ValueError("持续告警间隔必须在 1 到 1440 分钟之间")
    channels = body.get("channels", [])
    if not isinstance(channels, list) or any(
        not isinstance(channel, str) or channel not in {"teams", "wecom", "email"}
        for channel in channels
    ):
        raise ValueError("通知方式必须是 teams、wecom 或 email")
    email_config = body.get("email", {})
    if not isinstance(email_config, dict):
        raise ValueError("邮件配置格式无效")
    resource_id = str(body.get("resource_id", "")).strip()
    subscription_id = str(body.get("subscription_id", "")).strip()
    if not resource_id and not subscription_id:
        raise ValueError("订阅 ID 不能为空")
    return {
        "resource_id": resource_id,
        "subscription_id": subscription_id,
        "days": days,
        "threshold": threshold,
        "refresh_minutes": refresh_minutes,
        "alert_interval_minutes": alert_interval_minutes,
        "channels": list(dict.fromkeys(channels)),
        "teams_webhook": str(body.get("teams_webhook", "")),
        "wecom_webhook": str(body.get("wecom_webhook", "")),
        "email": {
            "host": str(email_config.get("host", "")),
            "port": str(email_config.get("port", 587)),
            "username": str(email_config.get("username", "")),
            "password": str(email_config.get("password", "")),
            "sender": str(email_config.get("sender", "")),
            "recipients": str(email_config.get("recipients", "")),
        },
    }


def get_management_token() -> str:
    try:
        return AzureCliCredential().get_token("https://management.azure.com/.default").token
    except Exception:
        return DefaultAzureCredential().get_token("https://management.azure.com/.default").token


def query_metric(resource_id: str, metric_name: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    token = get_management_token()
    start_text = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_text = end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"api-version": "2018-01-01", "metricnamespace": METRIC_NAMESPACE, "metricnames": metric_name, "timespan": f"{start_text}/{end_text}", "interval": "PT1H", "aggregation": "Total"}
    response = requests.get(METRIC_URL.format(resource=resource_id), params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if not response.ok:
        try:
            detail = response.json()
        except ValueError:
            detail = response.text
        raise RuntimeError(f"Azure Monitor API {response.status_code}: {detail}")
    payload = response.json()
    rows: list[dict[str, Any]] = []
    for metric in payload.get("value", []):
        display_name = metric.get("name", {}).get("localizedValue", metric_name)
        for series in metric.get("timeseries", []):
            for point in series.get("data", []):
                if point.get("total") is not None:
                    rows.append({"timestamp": point.get("timeStamp"), "value": float(point["total"]), "metric": display_name})
    return rows


def list_resources(subscription_id: str) -> list[dict[str, str]]:
    token = get_management_token()
    url = f"https://management.azure.com/subscriptions/{subscription_id}/resources"
    response = requests.get(url, params={"api-version": "2021-04-01", "$filter": "resourceType eq 'Microsoft.CognitiveServices/accounts'"}, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if not response.ok:
        raise RuntimeError(f"资源列表查询失败 {response.status_code}: {response.text}")
    result = []
    for item in response.json().get("value", []):
        result.append({"name": item.get("name", ""), "id": item.get("id", ""), "location": item.get("location", "")})
    return sorted(result, key=lambda item: item["name"].lower())


def collect_data(resource_id: str, days: int) -> dict[str, Any]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    all_rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for label, metric_name in METRICS.items():
        try:
            for row in query_metric(resource_id, metric_name, start, end):
                row["series"] = label
                all_rows.append(row)
        except Exception as exc:
            # Different Cognitive Services resources expose different metric sets.
            # An unsupported metric is expected during subscription-wide scans.
            if "Failed to find metric configuration" not in str(exc):
                errors.append(f"{label}: {exc}")
    totals = {label: sum(row["value"] for row in all_rows if row.get("series") == label) for label in METRICS}
    return {"resource_id": resource_id, "start": start.isoformat(), "end": end.isoformat(), "totals": totals, "rows": sorted(all_rows, key=lambda row: row.get("timestamp", ""), reverse=True), "errors": errors}


def collect_scope_data(resource_ids: list[str], days: int) -> dict[str, Any]:
    combined = {"resource_id": "订阅全部资源", "totals": {label: 0.0 for label in METRICS}, "rows": [], "errors": []}
    for resource_id in resource_ids:
        data = collect_data(resource_id, days)
        for label, value in data["totals"].items():
            combined["totals"][label] += value
        for row in data["rows"]:
            row["resource"] = resource_id.rsplit("/", 1)[-1]
            combined["rows"].append(row)
        combined["errors"].extend(data["errors"])
    combined["rows"].sort(key=lambda row: row.get("timestamp", ""), reverse=True)
    return combined


def send_teams_alert(resource_id: str, cost: float, threshold: float, webhook: str) -> str:
    """Send a simple Teams webhook message. URL is kept server-side in an env var."""
    webhook = webhook.strip()
    if not webhook:
        raise ValueError("未配置 Teams Webhook URL")
    message = {"text": f"Azure Foundry 成本告警\n资源：{resource_id}\n当前 Azure Monitor 估算成本：${cost:,.6f}\n阈值：${threshold:,.6f}"}
    response = requests.post(webhook, json=message, timeout=20)
    response.raise_for_status()
    return "Teams 告警已发送"


def send_wecom_alert(resource_id: str, cost: float, threshold: float, webhook: str) -> str:
    if not webhook.strip():
        raise ValueError("未配置企业微信 Webhook")
    message = {"msgtype": "text", "text": {"content": f"Azure Foundry 成本告警\n资源：{resource_id}\n当前估算成本：${cost:,.6f}\n阈值：${threshold:,.6f}"}}
    response = requests.post(webhook.strip(), json=message, timeout=20)
    response.raise_for_status()
    result = response.json()
    if result.get("errcode", 0) != 0:
        raise RuntimeError(f"企业微信返回错误：{result}")
    return "企业微信告警已发送"


def send_email_alert(resource_id: str, cost: float, threshold: float, config: dict[str, Any]) -> str:
    host = str(config.get("host", "")).strip()
    port = int(config.get("port", 587))
    username = str(config.get("username", "")).strip()
    password = str(config.get("password", ""))
    sender = str(config.get("sender", username)).strip()
    recipients = [x.strip() for x in str(config.get("recipients", "")).split(",") if x.strip()]
    if not host or not username or not password or not sender or not recipients:
        raise ValueError("邮件配置不完整")
    msg = EmailMessage()
    msg["Subject"] = "Azure Foundry 成本告警"
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(f"Azure Foundry 成本告警\n资源：{resource_id}\n当前估算成本：${cost:,.6f}\n阈值：${threshold:,.6f}")
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)
    return "邮件告警已发送"


def send_notifications(resource_id: str, cost: float, threshold: float, config: dict[str, Any]) -> str:
    results = []
    channels = config.get("channels", [])
    if not channels:
        raise ValueError("未选择通知方式")
    if "teams" in channels:
        results.append(send_teams_alert(resource_id, cost, threshold, str(config.get("teams_webhook", ""))))
    if "wecom" in channels:
        results.append(send_wecom_alert(resource_id, cost, threshold, str(config.get("wecom_webhook", ""))))
    if "email" in channels:
        results.append(send_email_alert(resource_id, cost, threshold, config.get("email", {})))
    return "；".join(results)


HTML = r"""
<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Foundry Usage & Cost Monitoring</title>
<style>body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f5f7fb;color:#172033}header{background:#172554;color:#fff;padding:22px 34px}h1{margin:0;font-size:28px}main{max-width:1400px;margin:24px auto;padding:0 20px}.controls,.cards,.panel{background:#fff;border-radius:12px;padding:18px;margin-bottom:18px;box-shadow:0 2px 10px #17255414}.controls{display:flex;gap:12px;align-items:end;flex-wrap:wrap}.control{flex:1;min-width:320px}label{display:block;font-size:13px;color:#5b6475;margin-bottom:6px}input,select,button{padding:10px;border:1px solid #cbd5e1;border-radius:7px;font-size:14px}input{width:100%;box-sizing:border-box}button{background:#2563eb;color:#fff;border:0;cursor:pointer}.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}.card{padding:12px;border-left:4px solid #2563eb}.card span{display:block;color:#64748b;font-size:13px}.card strong{display:block;font-size:25px;margin-top:10px}canvas{width:100%;height:470px;border:1px solid #e2e8f0;border-radius:8px}table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:9px;border-bottom:1px solid #e2e8f0}th{background:#f8fafc}.error{color:#b91c1c;background:#fee2e2;padding:12px;border-radius:8px;margin-bottom:18px;white-space:pre-wrap}@media(max-width:900px){.cards{grid-template-columns:repeat(2,1fr)}}</style></head>
<body><header><h1>Foundry Usage &amp; Cost Monitoring</h1><div>Azure Monitor 指标；估算费用不等于 Cost Management 最终账单</div></header><main>
<section class="controls"><div><label>Subscription ID</label><input id="subscription" value="b69f7adf-a70f-4436-bd2c-67c65598b227"></div><div class="control"><label>资源</label><select id="resourceSelect"><option value="">正在加载资源...</option></select></div><div><label>时间范围（天）</label><select id="days"><option>1</option><option selected>7</option><option>14</option><option>30</option></select></div><div><label>告警阈值（USD）</label><input id="threshold" type="number" min="0" step="0.01" value="1"></div><button onclick="loadData()">查询 / 刷新</button><button onclick="checkAlert()">检查告警</button></section><div id="errors"></div><div id="alertStatus"></div>
<section class="cards"><div class="card"><span>Azure Monitor 原生估算 USD</span><strong id="cost">-</strong></div><div class="card"><span>Input Token</span><strong id="input">-</strong></div><div class="card"><span>Output Token</span><strong id="output">-</strong></div><div class="card"><span>Total Token</span><strong id="total">-</strong></div></section>
<section class="panel"><h2>时间趋势</h2><canvas id="chart" width="1300" height="470"></canvas></section><section class="panel"><h2>原始指标数据</h2><table><thead><tr><th>时间</th><th>指标</th><th>系列</th><th>资源</th><th>值</th></tr></thead><tbody id="rows"></tbody></table></section><section class="panel"><h3>通知配置（不会保存）</h3><label><input type="checkbox" id="useTeams"> Teams</label><input id="teamsWebhook" type="password" placeholder="Teams Webhook URL"><label><input type="checkbox" id="useWecom"> 企业微信</label><input id="wecomWebhook" type="password" placeholder="企业微信机器人 Webhook URL"><label><input type="checkbox" id="useEmail"> 邮件</label><input id="smtpHost" placeholder="SMTP 服务器，例如 smtp.office365.com"><input id="smtpPort" type="number" value="587" placeholder="SMTP 端口"><input id="smtpUser" placeholder="SMTP 用户名"><input id="smtpPassword" type="password" placeholder="SMTP 密码或应用专用密码"><input id="emailSender" placeholder="发件邮箱"><input id="emailRecipients" placeholder="收件邮箱，多个邮箱用逗号分隔"></section></main>
<script>
const panels=[...document.querySelectorAll('.panel')],notificationPanel=panels.find(p=>p.querySelector('h3')?.textContent.includes('通知配置')),rawPanel=panels.find(p=>p.querySelector('h2')?.textContent.includes('原始指标数据'));if(notificationPanel&&rawPanel)rawPanel.before(notificationPanel);
const refreshBox=document.createElement('div');refreshBox.innerHTML='<label>自动刷新（分钟）</label><input id="refreshMinutes" type="number" min="1" step="1" value="5">';document.querySelector('.controls').insertBefore(refreshBox,document.querySelector('.controls button'));const alertFreqBox=document.createElement('div');alertFreqBox.innerHTML='<label>持续告警间隔（分钟）</label><input id="alertFrequencyMinutes" type="number" min="1" step="1" value="30">';document.querySelector('.controls').insertBefore(alertFreqBox,document.querySelector('.controls button'));const labels=["Estimated Cost (USD)","Input Tokens","Output Tokens","Total Tokens"],colors=["#dc2626","#2563eb","#059669","#7c3aed"];
let chartRows=[],chartTimes=[],chartLayout={L:70,R:25,T:25,B:115,W:1300,H:470};
function fmt(v,d=0){return Number(v||0).toLocaleString(undefined,{maximumFractionDigits:d})}
function drawChart(rows){const c=document.getElementById('chart'),x=c.getContext('2d'),W=c.width,H=c.height,L=70,R=25,T=25,B=115;chartRows=rows;chartLayout={L,R,T,B,W,H};x.clearRect(0,0,W,H);const p={};rows.forEach(r=>(p[r.series]??=[]).push(r));const ts=[...new Set(rows.map(r=>r.timestamp))].sort();chartTimes=ts;const vals=rows.map(r=>+r.value||0),max=Math.max(...vals,1);x.font='12px Segoe UI';x.strokeStyle='#e2e8f0';x.fillStyle='#64748b';for(let i=0;i<=5;i++){let y=T+(H-T-B)*i/5;x.beginPath();x.moveTo(L,y);x.lineTo(W-R,y);x.stroke();x.fillText(fmt(max*(1-i/5),4),5,y+4)};const tickCount=Math.min(8,ts.length);for(let i=0;i<tickCount;i++){let idx=Math.round(i*(ts.length-1)/Math.max(tickCount-1,1)),xx=L+(idx/Math.max(ts.length-1,1))*(W-L-R),label=new Date(ts[idx]).toLocaleString();x.strokeStyle='#94a3b8';x.beginPath();x.moveTo(xx,H-B);x.lineTo(xx,H-B+5);x.stroke();x.save();x.translate(xx,H-B+18);x.rotate(-0.35);x.fillStyle='#475569';x.textAlign='right';x.fillText(label,0,0);x.restore()};labels.forEach((s,i)=>{x.strokeStyle=colors[i];x.fillStyle=colors[i];x.beginPath();let first=true;(p[s]||[]).sort((a,b)=>a.timestamp.localeCompare(b.timestamp)).forEach(q=>{let xx=L+(ts.indexOf(q.timestamp)/Math.max(ts.length-1,1))*(W-L-R),yy=T+(H-T-B)*(1-(+q.value||0)/max);if(first){x.moveTo(xx,yy);first=false}else x.lineTo(xx,yy)});x.stroke();x.fillRect(L+i*190,H-35,12,12);x.fillText(s,L+i*190+18,H-25)})}
document.getElementById('chart').addEventListener('mousemove',function(ev){const c=this,rect=c.getBoundingClientRect(),mx=(ev.clientX-rect.left)*c.width/rect.width,my=(ev.clientY-rect.top)*c.height/rect.height,{L,R,T,B,W,H}=chartLayout;if(mx<L||mx>W-R||my<T||my>H-B){c.title='';return}const idx=Math.round((mx-L)/(W-L-R)*Math.max(chartTimes.length-1,1)),time=chartTimes[idx];const near=chartRows.filter(r=>r.timestamp===time).map(r=>`${r.series}: ${fmt(r.value,8)}`).join(' | ');c.title=`${new Date(time).toLocaleString()} | ${near}`});
async function loadData(){const r=encodeURIComponent(document.getElementById('resourceSelect').value),s=encodeURIComponent(document.getElementById('subscription').value),d=document.getElementById('days').value;document.getElementById('errors').textContent='正在查询...';try{const a=await fetch(`/api/data?resource_id=${r}&subscription_id=${s}&days=${d}`),j=await a.json();document.getElementById('errors').innerHTML=(j.errors||[]).map(e=>`<div class="error">${e}</div>`).join('');const t=j.totals||{};document.getElementById('cost').textContent='$'+fmt(t['Estimated Cost (USD)'],6);document.getElementById('input').textContent=fmt(t['Input Tokens']);document.getElementById('output').textContent=fmt(t['Output Tokens']);document.getElementById('total').textContent=fmt(t['Total Tokens']);drawChart(j.rows||[]);document.getElementById('rows').innerHTML=(j.rows||[]).map(q=>`<tr><td>${q.timestamp}</td><td>${q.metric}</td><td>${q.series}</td><td>${q.resource||''}</td><td>${fmt(q.value,8)}</td></tr>`).join('')}catch(e){document.getElementById('errors').innerHTML=`<div class="error">${e}</div>`}}
async function checkAlert(){const channels=[];if(document.getElementById('useTeams').checked)channels.push('teams');if(document.getElementById('useWecom').checked)channels.push('wecom');if(document.getElementById('useEmail').checked)channels.push('email');const payload={resource_id:document.getElementById('resourceSelect').value,subscription_id:document.getElementById('subscription').value,days:document.getElementById('days').value,threshold:document.getElementById('threshold').value,alert_interval_minutes:document.getElementById('alertFrequencyMinutes').value,channels:channels,teams_webhook:document.getElementById('teamsWebhook').value,wecom_webhook:document.getElementById('wecomWebhook').value,email:{host:document.getElementById('smtpHost').value,port:document.getElementById('smtpPort').value,username:document.getElementById('smtpUser').value,password:document.getElementById('smtpPassword').value,sender:document.getElementById('emailSender').value,recipients:document.getElementById('emailRecipients').value}};try{const a=await fetch('/api/check-alert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}),j=await a.json();document.getElementById('alertStatus').textContent=j.message||j.error||''}catch(e){document.getElementById('alertStatus').textContent='告警检查失败：'+e}}
async function loadResources(){try{const s=encodeURIComponent(document.getElementById('subscription').value),a=await fetch(`/api/resources?subscription_id=${s}`),j=await a.json(),sel=document.getElementById('resourceSelect');sel.innerHTML='<option value="">全部资源（订阅汇总）</option>'+(j.resources||[]).map(r=>`<option value="${r.id}">${r.name} (${r.location})</option>`).join('')}catch(e){document.getElementById('errors').innerHTML=`<div class="error">资源加载失败：${e}</div>`}}
loadResources();
let refreshTimer=null,alertTimer=null;function restartAutoRefresh(){if(refreshTimer)clearInterval(refreshTimer);const minutes=Math.max(1,Number(document.getElementById('refreshMinutes').value)||5);refreshTimer=setInterval(loadData,minutes*60000);document.getElementById('alertStatus').textContent=`已设置每 ${minutes} 分钟自动刷新数据`;}function restartAlertSchedule(){if(alertTimer)clearInterval(alertTimer);const minutes=Math.max(1,Number(document.getElementById('alertFrequencyMinutes').value)||30);checkAlert();alertTimer=setInterval(checkAlert,minutes*60000);}document.getElementById('refreshMinutes').addEventListener('change',restartAutoRefresh);document.getElementById('alertFrequencyMinutes').addEventListener('change',restartAlertSchedule);
restartAutoRefresh();restartAlertSchedule();loadData();</script></body></html>
"""

HTML = HTML.replace(
    "</body>",
    r"""<script>
clearInterval(alertTimer);
document.getElementById('alertFrequencyMinutes').removeEventListener('change',restartAlertSchedule);
const configPanel=document.querySelector('.panel h3').parentElement;
configPanel.querySelector('h3').textContent='通知配置（保存到本机）';
const saveButton=document.createElement('button');
saveButton.textContent='保存配置到本机';
saveButton.onclick=saveConfiguration;
const configStatus=document.createElement('span');
configStatus.id='configStatus';
configPanel.append(saveButton,configStatus);
const configWarning=document.createElement('div');
configWarning.textContent='本机配置文件包含通知凭据，请勿分享或提交到版本库。后台监控脚本会读取此配置。';
configPanel.append(configWarning);

function currentConfiguration(){
    const channels=[];
    if(document.getElementById('useTeams').checked)channels.push('teams');
    if(document.getElementById('useWecom').checked)channels.push('wecom');
    if(document.getElementById('useEmail').checked)channels.push('email');
    return {
        resource_id:document.getElementById('resourceSelect').value,
        subscription_id:document.getElementById('subscription').value,
        days:document.getElementById('days').value,
        threshold:document.getElementById('threshold').value,
        refresh_minutes:document.getElementById('refreshMinutes').value,
        alert_interval_minutes:document.getElementById('alertFrequencyMinutes').value,
        channels:channels,
        teams_webhook:document.getElementById('teamsWebhook').value,
        wecom_webhook:document.getElementById('wecomWebhook').value,
        email:{
            host:document.getElementById('smtpHost').value,
            port:document.getElementById('smtpPort').value,
            username:document.getElementById('smtpUser').value,
            password:document.getElementById('smtpPassword').value,
            sender:document.getElementById('emailSender').value,
            recipients:document.getElementById('emailRecipients').value
        }
    };
}
async function saveConfiguration(){
    const status=document.getElementById('configStatus');
    status.textContent='正在保存...';
    try{
        const response=await fetch('/api/config',{
            method:'POST',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify(currentConfiguration())
        });
        const result=await response.json();
        if(!response.ok)throw new Error(result.error||'配置保存失败');
        status.textContent=`已保存到 ${result.path}`;
        restartAutoRefresh();
    }catch(error){
        status.textContent='保存失败：'+error;
    }
}
async function loadSavedConfiguration(){
    try{
        const response=await fetch('/api/config');
        const result=await response.json();
        if(!response.ok)throw new Error(result.error||'读取配置失败');
        const config=result.config;
        if(config){
            document.getElementById('subscription').value=config.subscription_id||'';
            document.getElementById('days').value=String(config.days||7);
            document.getElementById('threshold').value=String(config.threshold??1);
            document.getElementById('refreshMinutes').value=String(config.refresh_minutes||5);
            document.getElementById('alertFrequencyMinutes').value=String(config.alert_interval_minutes||30);
            document.getElementById('useTeams').checked=(config.channels||[]).includes('teams');
            document.getElementById('useWecom').checked=(config.channels||[]).includes('wecom');
            document.getElementById('useEmail').checked=(config.channels||[]).includes('email');
            document.getElementById('teamsWebhook').value=config.teams_webhook||'';
            document.getElementById('wecomWebhook').value=config.wecom_webhook||'';
            const email=config.email||{};
            document.getElementById('smtpHost').value=email.host||'';
            document.getElementById('smtpPort').value=String(email.port||587);
            document.getElementById('smtpUser').value=email.username||'';
            document.getElementById('smtpPassword').value=email.password||'';
            document.getElementById('emailSender').value=email.sender||'';
            document.getElementById('emailRecipients').value=email.recipients||'';
        }
        await loadResources();
        const select=document.getElementById('resourceSelect');
        const resourceId=(config&&config.resource_id)||'';
        if(resourceId&&!Array.from(select.options).some(option=>option.value===resourceId)){
            select.add(new Option(resourceId.split('/').pop()+' (已保存资源)',resourceId));
        }
        select.value=resourceId;
        restartAutoRefresh();
        loadData();
    }catch(error){
        document.getElementById('errors').innerHTML=`<div class="error">配置加载失败：${error}</div>`;
    }
}
loadSavedConfiguration();
</script></body>""",
)


@app.get("/")
def index():
    return render_template_string(HTML, default_resource=DEFAULT_RESOURCE_ID)


@app.get("/api/data")
def api_data():
    resource_id = request.args.get("resource_id", DEFAULT_RESOURCE_ID)
    try:
        days = max(1, min(30, int(request.args.get("days", "7"))))
        if resource_id:
            return jsonify(collect_data(resource_id, days))
        subscription_id = request.args.get("subscription_id", "")
        resources = list_resources(subscription_id)
        return jsonify(collect_scope_data([item["id"] for item in resources], days))
    except Exception as exc:
        return jsonify({"errors": [str(exc)], "rows": [], "totals": {}}), 500


@app.get("/api/resources")
def api_resources():
    try:
        subscription_id = request.args.get("subscription_id", "")
        return jsonify({"resources": list_resources(subscription_id)})
    except Exception as exc:
        return jsonify({"error": str(exc), "resources": []}), 500


@app.get("/api/config")
def api_get_config():
    try:
        return jsonify({"config": load_monitor_config(), "path": str(MONITOR_CONFIG_PATH)})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.post("/api/config")
def api_save_config():
    try:
        config = normalize_monitor_config(request.get_json(silent=True))
        save_monitor_config(config)
        return jsonify({"message": "配置已保存", "path": str(MONITOR_CONFIG_PATH)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.post("/api/check-alert")
def api_check_alert():
    try:
        body = request.get_json(silent=True) or {}
        resource_id = body.get("resource_id", "")
        subscription_id = body.get("subscription_id", "")
        days = max(1, min(30, int(body.get("days", 1))))
        threshold = float(body.get("threshold", 1))
        alert_interval_minutes = max(1, min(1440, int(body.get("alert_interval_minutes", 30))))
        notification_config = body
        if resource_id:
            data = collect_data(resource_id, days)
        else:
            resources = list_resources(subscription_id)
            data = collect_scope_data([item["id"] for item in resources], days)
        cost = float(data["totals"].get("Estimated Cost (USD)", 0) or 0)
        with ALERT_LOCK:
            now = datetime.now(timezone.utc)
            if cost < threshold:
                ALERT_STATE["last_sent_at"] = None
                message = f"当前成本 ${cost:,.6f}，低于阈值 ${threshold:,.6f}，未触发告警。"
            else:
                last_sent_at = ALERT_STATE["last_sent_at"]
                if last_sent_at is None or now - last_sent_at >= timedelta(minutes=alert_interval_minutes):
                    message = send_notifications(resource_id, cost, threshold, notification_config)
                    ALERT_STATE["last_sent_at"] = now
                    ALERT_STATE["last_cost"] = cost
                    return jsonify({"message": message, "cost": cost, "threshold": threshold})
                remaining = timedelta(minutes=alert_interval_minutes) - (now - last_sent_at)
                retry_in_seconds = max(1, int(remaining.total_seconds()))
                message = f"当前成本 ${cost:,.6f}，已达到阈值；距离下次告警还需约 {retry_in_seconds} 秒。"
        return jsonify({"message": message, "cost": cost, "threshold": threshold})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
