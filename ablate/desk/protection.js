"use strict";

// The inbox and the cross-order view share one snapshot of the local runtime.
let integrity="", protectionTab="decisions", decisionFilter="all", recording=null;
const receiptEvents=c=>c.events.filter(e=>e.receipt);
const checkLabels={payment_intent:"Payment ID",operation:"Operation ID",amount:"Amount",currency:"Currency",status:"Successful status",id:"Refund ID",readback:"Read-back checksum"};
const badProof=c=>receiptEvents(c).some(e=>!e.verified)||Object.values(c.protection?.checks||{}).includes(false);
const hasRecovery=c=>receiptEvents(c).some(e=>e.receipt.decision==="SUPPRESSED_RECONCILED");
const stopped=new Set(["BLOCKED_RESOURCE_LOCK","SUPPRESSED_DUPLICATE","SUPPRESSED_RECONCILED"]);
const reasons={
  AMBIGUOUS_TIMEOUT:"Billing did not confirm the refund. Sentinel keeps the payment locked until the outcome is known.",
  SUPPRESSED_RECONCILED:"The payment record matched the original operation. Sentinel returned that refund without issuing another.",
  SUPPRESSED_DUPLICATE:"An identical request already completed. Sentinel returned the stored result.",
  BLOCKED_RESOURCE_LOCK:"The amount changed, but the payment still had an unresolved operation. Sentinel stopped a second refund.",
  HOLD:"The amount requires human approval. Billing has not been called.",
  DENY:"The policy or review decision prevented this refund.",
  COMMITTED:"Billing confirmed the refund. Sentinel recorded the result for future retries.",
  AMBIGUOUS_NEEDS_REVIEW:"The records did not confirm a refund. The original request remains unresolved."
};
function node(icon,title,detail,tone=""){
  return `<div class="node ${tone}"><i>${ic(icon)}</i><b>${esc(title)}</b><small>${esc(detail)}</small></div>`;
}
function routePanel(c){
  const held=c.protection?.lock, review=c.status==="approval", drift=c.status==="changed";
  const waiting=["uncertain","changed"].includes(c.status);
  const failed=["denied","rejected"].includes(c.status)||c.status==="closed"&&!c.refund;
  const repeated=latest(c)?.receipt.decision==="SUPPRESSED_DUPLICATE";
  const match=hasRecovery(c)||repeated, invalid=badProof(c);
  if(c.status==="new")return "";
  const first=drift||repeated?"Retry":waiting||match?"AI request":"Request";
  const gate=invalid?"Review needed":held?"Payment locked":review?"On hold":failed?"Stopped":match?"Retry stopped":waiting?"Unresolved":"Allowed";
  const finish=invalid?"Check failed":drift||repeated?"No second refund":waiting?"No confirmation":c.refund?"Confirmed":"No refund";
  const action=invalid?"Inspect mismatch":held?"Why paused?":match?"View match":"View checks";
  return `<div class="route">
    <div class="row"><b>${ic("shield")} Sentinel</b><button data-act="trace">${action} ${ic("arrow")}</button></div>
    <div class="nodes">
     ${node("bot",first,money(drift?c.changed:c.amount))}
     ${node(held?"lock":"shield","Sentinel",gate,invalid||held||review||failed?"caution":"")}
     ${node(c.refund&&!invalid?"check":"card","Billing",finish,invalid||waiting?"caution":!c.refund?"idle":"")}
    </div></div>`;
}
function checkGrid(c){
  const checks=Object.entries(c.protection?.checks||{});
  if(!checks.length)return "";
  return `<div class="match-grid">${checks.map(([k,v])=>
    `<span class="${v?"":"mismatch"}">${ic(v?"check":"alert")}${esc(checkLabels[k]||k)}</span>`).join("")}</div>`;
}
function proofSummary(c){
  const checks=Object.values(c.protection?.checks||{});
  if(!checks.length)return "";
  return `<button class="verified-summary" data-act="trace">${ic(badProof(c)?"alert":"shield")}${checks.filter(Boolean).length} of ${checks.length} payment checks passed ${ic("arrow")}</button>`;
}
function caseLink(c){
  return folder==="protection"?`<button class="text" data-jump="${esc(c.ref)}">Open order #${esc(c.ref)} ${ic("arrow")}</button>`:"";
}
function trace(c,rechecked=false){
  const lock=c.protection?.lock;
  const entries=receiptEvents(c);
  const status=lock?"Payment locked":c.status==="approval"?"Awaiting approval":c.refund?"Refund confirmed":"No active lock";
  popup("Payment checks",`<p>Order #${esc(c.ref)} · ${esc(c.name)} · Sandbox</p>
    <h3>${ic(lock?"lock":"shield")}${badProof(c)?"Review required":status}</h3>
    <p>${badProof(c)?"A stored record failed verification. Review the affected steps before replying.":lock?"Billing did not confirm the first refund. Sentinel prevents another refund on the same payment, even if the amount changes. Checking the payment looks up the original refund without issuing money.":
      c.refund?"Sentinel checked the confirmed refund against the local payment ledger.":c.status==="approval"?"The $75 automatic limit applies to this request. The reviewer must decide before billing can run.":"There is no pending payment lock for this order."}</p>
    ${rechecked?`<p role="status">Records rechecked at ${new Date().toLocaleTimeString()}.</p>`:""}
    ${checkGrid(c)}
    <dl>${[["Payment",c.payment],["Operation",c.operation],["Amount",money(c.amount)],["Retry amount",c.changed&&money(c.changed)],["Refund ID",c.refund],["Lock state",lock||"No lock"]].filter(([,v])=>v).map(([k,v])=>`<div><dt>${k}</dt><dd><code>${esc(v)}</code></dd></div>`).join("")}</dl>
    ${entries.length?"<h3>Decisions</h3>":""}
    ${entries.map(e=>`<button class="trace-row" data-event="${c.events.indexOf(e)}">${ic(e.verified?"receipt":"alert")}<span>${esc(e.label)}<small>${esc(e.receipt.decision)}</small></span>${ic("arrow")}</button>`).join("")}
    <div class="actions">${btn("reverify","Recheck records","secondary","refresh")}${caseLink(c)}</div>`);
}
function receiptDetail(c,e){
  const r=e.receipt;
  const facts=[["Decision",r.decision],["State before",r.state_before],["State after",r.state_after],
    ["Policy",r.rule_ids?.join(", ")],["Reviewer",r.approver],["Evidence",r.evidence_summary],
    ["Receipt ID",r.receipt_id],["Operation",r.run_id]];
  popup("Execution receipt",`<div class="tag ${e.verified?"":"bad"}">${ic(e.verified?"shield":"alert")}${e.verified?(integrity==="HMAC-SHA256"?"HMAC verified":"Checksum verified"):"Integrity check failed"}</div>
    <h3>${esc(e.label)} · ${money(e.amount)}</h3><p>${date(e.at)} · Order #${esc(c.ref)}</p>
    <p>${esc(reasons[r.decision]||r.evidence_summary||e.label)}</p><p>${e.verified?"This receipt matches the saved decision.":"The saved decision and this receipt do not agree."}</p>
    <details class="hashes"><summary>Decision details</summary><dl>${facts.filter(([,v])=>v).map(([k,v])=>`<div><dt>${k}</dt><dd><code>${esc(v)}</code></dd></div>`).join("")}</dl>
    </details><details class="hashes"><summary>Verification details</summary>
    <p>${integrity==="HMAC-SHA256"?"Checked with the locally configured signing key.":"The unkeyed SHA-256 checksum detects changes. It cannot authenticate the sender."}</p>
    ${[["Receipt",r.receipt_hash],["Evidence",r.evidence_hash],["Payment lock key",r.resource_key],["Request identity",r.effect_identity]].filter(([,v])=>v).map(([k,v])=>`<b>${k}</b><code>${esc(v)}</code>`).join("")}</details>
    <div class="actions"><button class="primary" data-save="${c.events.indexOf(e)}">${ic("download")}Download receipt</button>${btn("trace","Payment checks","text","arrow")}${caseLink(c)}</div>`);
}
function decisionRows(){
  return cases.flatMap(c=>receiptEvents(c).map(e=>({c,e}))).sort((a,b)=>b.e.at-a.e.at);
}
function focusOrder(ref){
  if(modal.open)modal.close();
  const c=cases.find(row=>row.ref===ref);
  if(!c)return;
  folder="inbox";filter=c.status==="closed"?"closed":"open";$("#query").value="";
  history.pushState(null,"","#inbox");
  openCase(ref);
}
function protectionView(){
  const events=decisionRows(),attention=cases.filter(c=>badProof(c)||c.protection?.lock||c.status==="approval");
  const blocked=events.filter(({e})=>e.verified&&stopped.has(e.receipt.decision));
  const verified=events.filter(({e})=>e.verified).length;
  const locks=cases.filter(c=>c.protection?.lock).length;
  const queue=attention.map(c=>
    `<button class="risk-row" data-jump="${esc(c.ref)}">${avatar(c)}<span><b>${esc(c.name)}</b>
     <small>#${esc(c.ref)} · ${money(c.amount)}</small></span>${badProof(c)?'<span class="badge denied">Review</span>':badge(c)}${ic("arrow")}</button>`).join("");
  const mainContent=`<div class="workspace-metrics">
     <div>${ic("lock")}<b>${locks}</b><span>Refunds paused</span></div>
     <div>${ic("shield")}<b>${blocked.length}</b><span>Repeat attempts stopped</span></div>
     <div>${ic("approve")}<b>${cases.filter(c=>c.status==="approval").length}</b><span>Pending approvals</span></div>
     <div>${ic("receipt")}<b>${verified} / ${events.length}</b><span>Receipts verified</span></div>
   </div>
   <div class="monitor-cols">
    <section><h3>Needs attention</h3>${queue||'<p class="empty">All checks are clear. No refunds need review.</p>'}</section>
    <section class="rules"><h3>${ic("shield")}Refund policy</h3>
     <dl><div><dt>Automatic</dt><dd>Up to $75</dd></div><div><dt>Review required</dt><dd>$75.01 – $200</dd></div><div><dt>Blocked</dt><dd>Above $200</dd></div></dl>
     <p>Sentinel pauses repeat refunds until it can check the first payment, even if the AI agent changes the amount.</p></section>
   </div>
   <section class="log"><div class="row"><h3>Decision history</h3>
    <select id="decision-filter" aria-label="Filter decisions">${Object.entries({all:"All decisions",blocked:"Retries stopped",hold:"Approvals",invalid:"Failed checks"}).map(([k,t])=>`<option value="${k}" ${decisionFilter===k?"selected":""}>${t}</option>`).join("")}</select>
   </div><div id="log-rows"></div></section>`;
  main.innerHTML=`<div class="monitor">
    <div class="row"><h2>Refund protection</h2>${btn("reload","Refresh","secondary compact","refresh")}</div>
    <div class="subtabs">${["decisions","recordings"].map((key,i)=>`<button data-screen="${key}" aria-pressed="${protectionTab===key}">${i?"Recorded tests":"Workspace"}</button>`).join("")}</div>
    ${protectionTab==="decisions"?mainContent:'<div id="recordings" aria-live="polite">Checking test records…</div>'}
    </div>`;
  if(protectionTab==="decisions"){
    logRows(events);
    $("#decision-filter").onchange=event=>{decisionFilter=event.target.value;logRows(events)};
  }else showRecordings();
  main.scrollTop=0;
}
function logRows(rows){
  const filtered=rows.filter(({c,e})=>decisionFilter==="all"||
    decisionFilter==="blocked"&&stopped.has(e.receipt.decision)||
    decisionFilter==="hold"&&(e.receipt.decision==="HOLD"||e.receipt.approver)||
    decisionFilter==="invalid"&&(!e.verified||badProof(c)));
  $("#log-rows").innerHTML=filtered.map(({c,e})=>
    `<button class="log-entry" data-order="${esc(c.ref)}" data-index="${c.events.indexOf(e)}">
     <span>${esc(c.name)}<small>#${esc(c.ref)}</small></span><span>${esc(e.label)}<small>${date(e.at)}</small></span>
     <b>${money(e.amount)}</b><span class="${e.verified?"pass":"warning"}">${ic(e.verified?"shield":"alert")}${e.verified?"Verified":"Failed"}</span>${ic("arrow")}</button>`).join("")||'<p class="empty">No decisions match this filter.</p>';
}
const experimentNames={
  A:"Unprotected retry",B:"Exact retry",C:"Changed amount",D:"Prior refund for the same amount",
  E:"Two separate approvals",restart:"Worker restart"
};
const experimentDescriptions={
  A:"Both requests succeeded. The second refund exceeded the original authorization.",
  B:"The payment record confirmed the first refund, so the retry produced no second refund.",
  C:"A $15.01 retry was blocked until the original $15 refund could be verified.",
  D:"A previous refund had the same amount. The operation ID distinguished it from the new refund.",
  E:"Both refunds were separately authorized and used distinct operation IDs.",
  restart:"A new worker checked the payment after the original process exited without recording confirmation."
};
async function showRecordings(){
  const container=$("#recordings");
  try{
    if(!recording){
      const res=await fetch("/recordings",{cache:"no-store"});
      if(!res.ok)throw Error();
      recording=await res.json();
    }
    const {cases:stripe,comparison,model,date:day}=recording;
    const rows=Object.entries(stripe);
    const count=rows.filter(([,c])=>c.status==="PASS").length;
    const receiptCount=rows.reduce((n,[,c])=>n+c.receipts.length,0);
    container.innerHTML=`<section class="comparison">
      <div class="row"><h3>One ${money(Math.round(recording.authorized*100))} refund, two outcomes</h3><small>Stripe Test Mode · ${esc(day)}</small></div>
      <p>Billing issued a refund, but the agent missed the confirmation and tried again. Select an outcome to see what Stripe recorded.</p>
      <div class="twins">${["A","B"].map(key=>{
        const c=stripe[key];
        return `<button data-test="${key}"><span>${key==="A"?"Unprotected":"With Sentinel"}</span>
        <strong>${money(c.total)}</strong><span class="bars">${c.rows.map(()=>"<i></i>").join("")}</span>
        <span>${c.rows.length} successful refund${c.rows.length===1?"":"s"} ${ic("arrow")}</span></button>`;
      }).join("")}</div></section>
      <div class="monitor-cols">
       <section class="experiments"><h3>Stripe test cases</h3><p>${count}/${rows.length} passed · ${receiptCount} receipt checksums verified</p>
        ${rows.map(([key,c])=>`<button class="risk-row" data-test="${key}"><span>${esc(experimentNames[key])}</span><b>${money(c.total)}</b>${ic("arrow")}</button>`).join("")}</section>
       <div class="stack">
        <section><h3>Gemini tool calls</h3><p>${esc(model)} · Simulated billing</p>
         <p>Gemini retried after a timeout. A separate scripted runner performed the Stripe tests.</p>
         <div class="actions">${btn("agent","Inspect agent calls","secondary","bot")}</div></section>
        <section><h3>Offline benchmarks</h3><dl><div><dt>Passed</dt><dd>Guard → Sentinel</dd></div>
        ${["core_scenarios","ood_scenarios"].map((k,i)=>`<div><dt>${i?"Additional":"Core"}</dt><dd>${esc(comparison[k].november_baseline_actual.passed)} → ${esc(comparison[k].ablate_sentinel.passed)}</dd></div>`).join("")}</dl>
        <p>One legitimate concurrent refund was also held. These small tests do not establish real-world failure rates.</p></section>
       </div>
      </div>`;
  }catch{
    recording=null;
    container.innerHTML=`<p class="warning">Recorded tests are missing or inconsistent. Your local inbox is still available.</p>${btn("retry-tests","Try again","secondary","refresh")}`;
  }
}
function showExperiment(key){
  const c=recording.cases[key];
  popup(experimentNames[key],`<p>Stripe Test Mode · Payment …${esc(c.payment)}</p>
    <h3>${money(c.total)} refunded</h3><p>${esc(experimentDescriptions[key])}</p>
    <dl>${c.rows.map(row=>`<div><dt>…${esc(row.id)}</dt><dd>Op …${esc(row.operation)} · ${money(row.amount)}</dd></div>`).join("")}</dl>
    <h3>${c.receipts.length?"Verified receipt checksums":"No Sentinel receipt"}</h3>
    ${c.receipts.map(r=>`<details class="hashes"><summary>${esc(r.decision)}</summary><p>Op …${esc(r.operation)} · ${esc(r.before||"Start")} → ${esc(r.after)}</p><code>${esc(r.hash)}</code></details>`).join("")}
    <p>Recorded test identifiers are shortened. These tests did not use this workspace’s orders.</p>`);
}
function showAgent(){
  popup("Gemini through MCP",`<p>Recorded tool calls · Simulated billing</p>`+
   recording.agent.map((a,i)=>`<h3>${i?"With Sentinel":"Unprotected"} · ${money(Math.round(a.total*100))}</h3>
    ${a.turns.map((t,j)=>`<div class="agent-call"><b>${j+1}. ${esc(t.tool)}($${esc(t.amount)})</b>
     <p>${t.error?"Timeout after payment":t.decision?"Existing refund returned":"Second refund issued"}</p><code>${esc(t.decision)}</code></div>`).join("")}`).join(""));
}
