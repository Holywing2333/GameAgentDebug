"""Standalone template bundled with Python-only experiment snapshots."""

TEMPLATE = r'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'">
<title>GameAgentDebug · 会话轨迹</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#192c42;font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;--line:#dde5ec;--model:#506bcb;--tool:#008677;--warn:#b54722}
header{background:#142943;color:white;padding:18px 3vw}main{max-width:1800px;margin:auto;padding:18px 3vw}
h1,h2,p{margin:0}h1{font-size:21px}h2{font-size:15px}small,.muted{font-size:12px;color:#5a7087}header small{color:#bad1e4}
.flex{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.spread{justify-content:space-between}
section,article,aside{background:white;border:1px solid var(--line);border-radius:10px;min-width:0;overflow:hidden}
section{padding:15px 18px;margin-bottom:12px}button,select,input{font:inherit;color:inherit;padding:6px 10px;border:1px solid #cad6e2;border-radius:6px;background:white;max-width:100%}
button{cursor:pointer}button:hover{background:#eef4ff;color:#274c9c}header button{background:#234363;border-color:#42627f;color:white}
#metrics{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:12px}
.metric{padding:12px 16px}.metric b{display:block;font-size:23px;letter-spacing:-.5px;font-weight:600;font-variant-numeric:tabular-nums}
#flow{display:grid;grid-template-columns:1.4fr 1fr;gap:28px}#roles{max-height:178px;overflow:auto}
.track{position:relative;height:28px;margin:6px 0 6px 56px;background:repeating-linear-gradient(90deg,#edf1f5 0 1px,#f7f9fc 1px 10%)}
.track span{position:absolute;left:-56px;line-height:28px;font-size:12px}
.track button{position:absolute;top:5px;padding:0;min-width:4px;height:18px;background:#8296ac;border:0;border-radius:2px}
.track button:hover,.track button.focus{outline:2px solid #132d48;z-index:2}.track button.model{background:var(--model)}.track button.tool{background:var(--tool)}.track button.issue{background:#dc6534}
.role{display:grid;width:100%;grid-template-columns:minmax(110px,1.3fr) 1fr 1fr 1fr;text-align:right;font-size:12px;align-items:center;gap:6px;padding:5px 4px;border:none}
.role span:first-child{text-align:left;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.bar{background:#eff2fa;height:7px;border-radius:4px;overflow:hidden}.bar i{display:block;background:var(--model);height:100%}
.active{background:#e8efff;color:#244eaa;border-color:#9ab2eb}#flags{color:var(--warn)}#flags.active{background:#fff0e7;border-color:#dc916a}
#filters{margin:14px 0 10px}input{flex:1;min-width:130px}.split{display:grid;grid-template-columns:1.1fr 1fr;gap:12px}
.heading{border-bottom:1px solid var(--line);padding:10px 14px;min-height:52px}
#list,#detail{height:clamp(410px,57vh,950px);overflow:auto;scrollbar-gutter:stable}
.row{display:grid;grid-template-columns:69px minmax(0,1fr) auto;gap:7px;align-items:center;width:100%;text-align:left;border:0;border-bottom:1px solid #e9edf2;border-radius:0;padding:9px 12px;font-size:13px}
.row.active{box-shadow:inset 3px 0 #3862c3}.row b{font-weight:600}.row.model b{color:var(--model)}.row.tool b{color:var(--tool)}
.row.issue b,.warn{color:var(--warn)}.ellipsis{display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}.mono,pre{font:12px/1.6 Consolas,"Microsoft YaHei",monospace}
#detail{padding:15px}#detail button{font-size:12px;padding:3px 7px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f7fa;border-radius:6px;padding:12px;margin:6px 0 12px}
details{margin:12px 0}summary{cursor:pointer;font-weight:600}.tag{border-radius:5px;padding:3px 7px;background:#e8f4f2;color:#08665e;font-size:12px}
#problem{margin:9px 0;overflow-wrap:anywhere}.empty{padding:24px;color:#617286}footer{padding-top:12px;color:#65778b;font-size:12px}
@media(max-width:980px){#metrics{grid-template-columns:repeat(3,1fr)}#flow,.split{grid-template-columns:1fr}#flow{gap:12px}#list{height:380px}}
@media(max-width:530px){#metrics{grid-template-columns:repeat(2,1fr)}.metric{padding:9px}.metric b{font-size:19px}.row{grid-template-columns:52px minmax(0,1fr)}.row>small:last-child{display:none}}
</style>
<header class="flex spread"><div><small>GAMEAGENTDEBUG　 /　会话轨迹</small><h1 id="title"></h1><small id="meta"></small></div>
<div class="flex"><span id="mode"></span><button id="download">导出问题清单 ↓</button></div></header>
<main>
<div id="metrics"></div>
<section id="flow"><div><div class="flex spread"><h2>执行时间轴</h2><small id="duration"></small></div><div id="tracks"></div></div>
<div><div class="flex spread"><h2>角色用量</h2><small>调用次数　 /　输入　 /　输出</small></div><div id="roles"></div></div></section>
<div id="filters" class="flex">
<button id="all">全部事件</button><button id="flags"></button><button id="graph"></button><select id="stage" aria-label="角色"></select>
<select id="kind" aria-label="事件类型"><option value="">所有类型</option><option value="model">模型</option><option value="tool">工具</option><option value="check">验证与决策</option></select>
<input type="search" id="query" placeholder="搜索回复、参数、路径、错误…" aria-label="搜索">
<button id="next">下个问题 →</button>
</div>
<div class="split">
<article><div class="flex spread heading"><h2>调用链</h2><small id="count"></small></div><div id="list"></div></article>
<aside><div class="flex spread heading"><h2>事件详情</h2><small id="where"></small></div><div id="detail"></div></aside>
</div>
<footer>原始记录来自本地 events.jsonl。问题包含已恢复的异常和复核意见，最终结果以保留版本和独立评测为准。输入、输出均按已报告用量求和，缓存和推理为其中子项。报告可能包含项目源码，请谨慎分享。</footer>
</main>
<script type="application/json" id="payload">__PAYLOAD__</script>
<script>
"use strict";
let data=JSON.parse(document.getElementById("payload").textContent);
const live=__LIVE__, $=id=>document.getElementById(id), fmt=n=>n==null?"—":n.toLocaleString("en-US");
const el=(tag,text="",cls="")=>{const n=document.createElement(tag);n.textContent=text;n.className=cls;return n};
const btn=(text,handler,cls)=>{let n=el("button",text,cls);n.onclick=handler;return n};
const pretty=v=>{if(typeof v==="string"){try{v=JSON.parse(v)}catch{return v}}return JSON.stringify(v,null,2)};
const labels={diagnose:"诊断",repair:"修复",review:"复核",reproduce:"复现",progression:"流程审计",checks:"检查",harness:"编排",
 baseline:"冻结基线",handoff:"交接报告",role_evidence:"图谱证据交接",candidate_checks:"候选复测",reflection_decision:"保留决策",protocol_error:"协议错误",
 exploration_handoff:"探索证据交接",transition_observed:"实测转移",semantic_review:"行为语义核查",route_observed:"路径执行",
 attempt_start:"修复尝试",check_results:"检查结果",scene_trial:"场景试改",baseline_replan:"基线重测",localization:"定位",
 reverse_edit_warning:"反向写入待确认",edit_warning:"执行路径复核",edit_unchanged:"内容未变，保留证据",repair_checkpoint:"修复决策",
 source_guard_preflight:"回归条件预检",source_target_preflight:"修复目标预检",baseline_guard_mismatch:"原版回归条件未确认",
 startup_comparisons:"启动状态差异",startup_review:"启动字段复测",transition_sample:"组件生效时序",component_decision:"组件方案复核",component_trial:"组件试改",branch_analysis:"汇合路径分析",branch_decision:"分支行为核对",scene_discovery_reused:"复用场景调查",scene_discovery:"场景调查",
 reproduction:"输入复现",repair_loop:"修复循环",interaction_objective:"交互目标",scene_decision:"场景决策",probe_deferred:"预留复测",retry_deferred:"停止复修"};
const nameOf=s=>Object.hasOwn(labels,s)?labels[s]:s;
let index,selected,onlyIssues=false,visible=[];
const result=r=>r.result||r.data;
const isCheck=r=>/check|baseline|decision|trial|handoff|attempt|deferred|role_evidence|guard_preflight|edit_unchanged|startup_comparisons|startup_review|transition_sample|scene_discovery|semantic_review|route_observed|transition_observed/.test(r.kind);
function label(r){
 const d=result(r),id=r.call!=null?"#"+r.call+" ":"";
 if(r.kind==="model")return id+nameOf(r.stage)+" · "+(d.model||"请求");
 if(r.kind==="tool")return id+r.label+(d.native_call?" · 引擎":"")+(r.data.isolated?" · 隔离":"")+(r.same_read_as!=null?" · 相同读数":"");
 return nameOf(r.label)+(d.route?" · "+d.route:"")+(d.status?" · "+d.status:"");
}
function hint(r){
 const d=result(r),a=d.args||{};
 if(r.issue)return r.issue;
 if(r.kind==="model")return d.content||"";
 if(r.kind==="route_observed")return "观测 #"+d.observation_id+" · 已达 "+d.depth+"/"+d.order.length+(d.first_unmet?" · 首个未达 "+d.first_unmet:"");
 if(r.kind==="transition_observed")return "观测 #"+d.observation_id+(d.transitions!=null?" · 转移 "+d.transitions:"")+(d.excess!=null?" · 偏差增量 "+d.excess:"");
 if(r.kind==="semantic_review")return d.findings.map(f=>"观测 #"+f.observation_id+" · "+f.status).join(" / ");
 if(r.kind==="role_evidence")return nameOf(r.stage)+" · 源码 "+d.source_files+" · 蓝图 "+d.graph_files+(d.possible_calls?" · 跨文件调用线索 "+d.possible_calls:"")+(d.guard_dependencies?" · 条件写入线索 "+d.guard_dependencies:"")+" · "+fmt(d.chars)+" 字符";
 if(r.kind==="startup_comparisons")return (d.matches||[]).map(m=>m.node+" · "+m.script+" (#"+m.observation_id+")").join(" / ");
 if(r.kind==="component_trial")return d.path+" · "+d.experiment+" · "+(d.reason||d.decision?.reason||d.status);
 if(r.kind==="transition_sample")return (d.measurement?.node||"未测得变化")+" · 观测 #"+d.observation_id;
 if(r.kind==="startup_review"||r.kind.startsWith("scene_discovery"))return d.scene+" · 观测 #"+d.observation_id;
 if(r.kind==="tool")return a.path||a.scene||a.query||d.output||"";
 if(["baseline","candidate_checks"].includes(r.kind))return d.checks.map((v,i)=>i+" "+(v.matched==null?"未测":v.matched?"通过":"失败")).join(" · ");
 return d.report?.summary||d.reason||d.phase||r.stage;
}
function path(r){let p=[];while(r&&p.length<24){p.unshift(r);r=index.get(r.parent)}return p}
function reset(){onlyIssues=false;for(let id of ["query","kind","stage"])$(id).value=""}
function jump(r){reset();selected=r.id;drawList(true)}
function select(r,scroll){
 selected=r?.id;
 document.querySelectorAll(".row.active,.track .focus").forEach(n=>n.classList.remove("active","focus"));
 const line=$("r"+selected);line?.classList.add("active");$("t"+selected)?.classList.add("focus");
 if(scroll&&line)line.scrollIntoView({block:"nearest"});
 const box=$("detail");box.replaceChildren();box.scrollTop=0;
 $("where").textContent=r?"事件 "+r.id+(r.line?" · L"+r.line:""):"";
 if(!r)return;
 const d=result(r),crumbs=el("div","","flex");
 for(let a of path(r).slice(0,-1))crumbs.append(btn(label(a)+" ›",()=>jump(a)));
 box.append(crumbs,el("h2",label(r)));
 const info=[r.start.toFixed(3)+" s",r.end==null?"未结束":((r.end-r.start)*1000).toFixed(0)+" ms"];
 if(r.attempt!=null)info.push("修复轮次 "+r.attempt);
 if(r.tokens)for(let [k,v] of Object.entries(r.tokens))info.push(k+" "+fmt(v));
 box.append(el("small",info.join(" · ")));
 if(r.issue){
  const issue=data.summary.issues.find(i=>i.id===r.id);
  box.append(el("p",r.issue,"warn"),el("small","排查入口 · "+issue.inspect),el("p",issue.hint))
 }
 const links=el("div","","flex");
 if(r.reverses!=null)links.append(btn("上次相反改动 · "+r.reverses,()=>jump(index.get(r.reverses))));
 if(r.reversed_by!=null)links.append(btn("后续相反改动 · "+r.reversed_by,()=>jump(index.get(r.reversed_by))));
 if(r.same_read_as!=null)links.append(btn("同版本首次相同读数 · "+r.same_read_as,()=>jump(index.get(r.same_read_as))));
 for(const other of r.same_reads||[])links.append(btn("再次读取 · "+other,()=>jump(index.get(other))));
 for(let child of data.rows.filter(c=>c.parent===r.id))links.append(btn("↳ "+label(child),()=>jump(child)));
 if(r.kind==="reflection_decision"||r.kind==="candidate_checks"){
  for(let related of data.rows.filter(c=>c.id!==r.id&&c.attempt===r.attempt&&
      ["candidate_checks","check_results","reflection_decision"].includes(c.kind))){
   links.append(btn(nameOf(related.kind)+" ↗",()=>jump(related)))
  }
 }
 if(!r.parent&&r.call!=null&&r.kind!=="model"){
  const request=data.rows.find(c=>c.kind==="model"&&c.call===r.call);
  if(request)links.append(btn(label(request)+" ↗",()=>jump(request)))
 }
 const refs=d.observation_ids||d.report?.replay_events;
 for(let obs of new Set(Array.isArray(refs)?refs:[])){
   let tool=data.rows.find(c=>c.kind==="tool"&&result(c).observation_id===obs);
   if(tool)links.append(btn("读数 "+obs+" ↗",()=>jump(tool)));
 }
 box.append(links);
 function part(title,v,open=true){
  if(v==null)return;
  const panel=el("details");panel.open=open;panel.append(el("summary",title),el("pre",pretty(v)));box.append(panel)
 }
 if(r.kind==="model"){
  part("模型回复",d.content);part("用量明细",d.usage,false);
  for(let [i,key] of (r.data.messages||[]).entries()){let msg=data.messages[key];part("输入 "+(i+1)+" · "+(msg?.role||""),msg?.content,false)}
 }else if(r.kind==="tool"){part("参数",r.data.args);part("返回",d.output)}
 else if(["baseline","candidate_checks"].includes(r.kind)){
  const before=data.rows.find(c=>c.kind==="baseline")?.data.checks;
  for(let [i,c] of d.checks.entries()){
   let status=x=>x==null?"未测":x?"通过":"失败";
   part(i+" · "+c.check.purpose+" · "+(r.kind==="baseline"?"":status(before?.[i]?.matched)+" → ")+status(c.matched),
   {expect:c.check.expect,select:c.check.select,before:before?.[i]?.observation,observation:c.observation,reason:c.unmeasured_reason},c.matched!==true);
  }
 }
 part("原始事件",r.result?[r.data,r.result]:d,!["tool","model","baseline","candidate_checks"].includes(r.kind));
}
function drawList(scroll=false){
 const q=$("query").value.trim().toLowerCase(),s=$("stage").value,k=$("kind").value;
 visible=data.rows.filter(r=>(!onlyIssues||r.issue)&&(!s||r.stage===s)&&(!k||(k==="check"?isCheck(r):r.kind===k))&&
  (!q||(label(r)+JSON.stringify(r)).toLowerCase().includes(q)));
 $("flags").classList.toggle("active",onlyIssues);$("all").classList.toggle("active",!onlyIssues&&!s&&!k&&!q);
 $("count").textContent=visible.length+" / "+data.rows.length;
 const list=$("list"),frag=document.createDocumentFragment(),pos=list.scrollTop;
 for(let r of visible){
  const n=btn("",()=>select(r),"row "+(r.kind==="tool"?"tool":r.kind==="model"?"model":"")+(r.issue?" issue":""));
  n.id="r"+r.id;
  const middle=el("div");middle.style.paddingLeft=Math.min(4,path(r).length-1)*11+"px";
  middle.append(el("b",(r.issue?"! ":"")+label(r),"ellipsis"),el("small",String(hint(r)).slice(0,150),"ellipsis"));
  n.append(el("small",r.start.toFixed(2)+"s","mono"),middle,el("small",r.tokens?fmt(r.tokens.input)+" / "+fmt(r.tokens.output):
   r.end==null?"…":r.end>r.start?(r.end-r.start).toFixed(2)+"s":r.attempt!=null?"R"+r.attempt:""));
  frag.append(n)
 }
 if(!visible.length)frag.append(el("div","暂无匹配事件","empty"));
 list.replaceChildren(frag);list.scrollTop=pos;
 select(visible.find(r=>r.id===selected)||visible[0],scroll)
}
function render(){
 const {meta:m,summary:s,rows}=data;
 index=new Map(rows.map(r=>[r.id,r]));
 $("title").textContent=(m.task||data.run)+"  ·  "+(m.engine||"项目");
 $("meta").textContent=[m.model,m.single?"单角色":"多角色",m.reflection_policy,m.guided_repair?"引导复修":"",m.started_utc,m.status,m.verification?.status].filter(Boolean).join("   /   ");
 $("mode").textContent=live?"● 实时":"本地快照";
 $("metrics").replaceChildren();
 function metric(title,v,note){let card=el("article","","metric");card.append(el("small",title),el("b",v),el("small",note));$("metrics").append(card)}
 const usage=k=>s.known[k]?fmt(s.totals[k]):"—";
 metric("模型请求",fmt(s.calls),"上限 "+fmt(m.limits?.calls));
 for(let [k,t] of [["input","输入"],["output","输出"]])metric(t+" Token",usage(k),"缺报 "+(s.calls-(s.known[k]||0))+" 次");
 metric("缓存命中 / 推理",usage("cached")+" / "+usage("reasoning"),"已报告子项");
 metric("工具调用",fmt(s.tools),"引擎 "+s.native+" / "+fmt(m.limits?.native_calls)+" · 相同读数 "+s.repeated_reads);
 metric("待检查事件",s.issues.length,"含回滚、未测等 · 相反改动 "+s.reverse_edits);
 $("duration").textContent="0 — "+data.seconds.toFixed(2)+" s · 橙色为问题";
 $("tracks").replaceChildren();
 for(let [title,match] of [["模型",r=>r.kind==="model"],["工具",r=>r.kind==="tool"],["决策",r=>r.kind!=="model"&&r.kind!=="tool"&&(isCheck(r)||r.issue)]]){
  let lane=el("div","","track");lane.append(el("span",title));
  for(let r of rows.filter(match)){
   let n=btn("",()=>jump(r),(r.issue?"issue":r.kind));n.title=r.start.toFixed(3)+"s · "+label(r);n.id="t"+r.id;
   n.style.left=Math.min(99.4,100*r.start/(data.seconds||1))+"%";
   n.style.width=100*((r.end??data.seconds)-r.start)/(data.seconds||1)+"%";lane.append(n)
  }$("tracks").append(lane)
 }
 $("roles").replaceChildren();
 const max=Math.max(1,...Object.values(s.stages).map(x=>x.input||0));
 for(let [stage,v] of Object.entries(s.stages)){
  const n=btn("",()=>{reset();$("stage").value=stage;drawList(true)},"role");
  const bar=el("span","","bar"),fill=el("i");fill.style.width=100*(v.input||0)/max+"%";bar.append(fill);
  n.append(el("span",nameOf(stage)+" ×"+v.calls),bar,...["input","output"].map(k=>el("span",fmt(v[k])+((v[k+"_known"]||0)<v.calls?" *":""))));
  $("roles").append(n)
 }
 const selectedStage=$("stage").value;
 $("stage").replaceChildren(new Option("全部阶段",""),...Array.from(new Set(rows.map(r=>r.stage)),s=>new Option(nameOf(s),s)));
 $("stage").value=selectedStage;
 $("flags").textContent="问题 ("+s.issues.length+")";
 $("graph").textContent="图谱 · 查询 "+s.graph.queries+" / 交接 "+s.graph.handoffs;
 $("graph").title="已成功查询 "+s.graph.successful_queries+" 次。交接只统计已记录的跨角色源码和蓝图证据。";
 $("graph").disabled=!s.graph.queries&&!s.graph.handoffs;
 $("graph").onclick=()=>{const hits=rows.filter(r=>r.kind==="role_evidence"||r.label==="query_evidence");
  if(hits.length)jump(hits[(hits.findIndex(r=>r.id===selected)+1)%hits.length])};
 drawList()
}
$("flags").onclick=()=>{reset();onlyIssues=true;drawList(true)};
$("all").onclick=()=>{reset();drawList(true)};
$("next").onclick=()=>{const problems=data.rows.filter(r=>r.issue);let r=problems.find(r=>r.id>selected)||problems[0];if(r)jump(r)};
for(let id of ["stage","kind","query"])$(id).oninput=()=>drawList(true);
$("download").onclick=()=>{
 const blob=new Blob([JSON.stringify({run:data.run,meta:data.meta,...data.summary},null,2)],{type:"application/json"});
 const a=el("a");a.href=URL.createObjectURL(blob);a.download="trajectory.json";a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
};
render();
if(live){
 let stamp=JSON.stringify([data.rows.length,data.seconds,data.meta.status]);
 async function poll(){
  try{
   const response=await fetch("data",{cache:"no-store"}),next=await response.json();
   let key=JSON.stringify([next.rows.length,next.seconds,next.meta.status]);
   if(stamp!==key){data=next;stamp=key;render()}
   $("mode").textContent="● 实时";
  }catch{$("mode").textContent="连接中断 · 正在重试"}
  setTimeout(poll,2000)
 }
 setTimeout(poll,2000)
}
</script></html>'''
