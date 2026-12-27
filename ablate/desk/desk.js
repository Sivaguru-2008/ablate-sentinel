"use strict";
const $ = s => document.querySelector(s);
const paths = {
  bot:"M4 7h16v13H4zM12 7V3H9M8 12v2m8-2v2m-6 3h4M2 12v3m20-3v3",
  lock:"M4 10h16v11H4zM7 10V7a5 5 0 0 1 10 0v3m-5 4v3",
  inbox:"M3 14 6 5h12l3 9v5H3zm0 0h5l2 3h4l2-3h5",
  approve:"M9 5H5v16h14V5h-4M9 3h6v4H9zM8 14l3 3 5-6",
  activity:"M4 10a8.6 8.6 0 1 1 1 7M4 5v5h5m3-3v6l4 2",
  shield:"M12 2 3.5 5v6q0 7 8.5 11 8.5-4 8.5-11V5ZM8 12l3 3 5-6",
  search:"M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6",
  note:"M5 3h14v12l-6 6H5zm8 18v-6h6M8 8h8m-8 4h4",
  card:"M3 5h18v14H3zM3 10h18M7 15h3",
  close:"m6 6 12 12M6 18 18 6",next:"M4 12h16m-6-6 6 6-6 6",
  arrow:"m9 6 6 6-6 6",back:"M20 12H4m6-6-6 6 6 6",plus:"M12 5v14M5 12h14",
  check:"M4 12l5 5L20 6",download:"M12 3v12l-5-5m5 5 5-5M4 16v5h16v-5",
  order:"m3 7 9-5 9 5v10l-9 5-9-5Zm0 0 9 5 9-5m-9 5v10M8 5l9 5",
  clock:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v6l4 2",
  receipt:"M5 3h14v18l-4-2-3 2-3-2-4 2ZM9 9h6m-6 4h4",
  mail:"M3 5h18v14H3zM3 6l9 7 9-7",
  refresh:"M20 10a8 8 0 1 0-1 7M20 4v6h-6",
  copy:"M8 8h12v13H8zM4 16V3h12",
  help:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M9.5 9a2.5 2.5 0 1 1 3.4 2.4q-.9.4-.9 1.6m0 3h.01",
  alert:"M12 3 2 20h20ZM12 9v4m0 3h.01",
};
paths.protection=paths.shield;
const ic = key => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[key]}"/></svg>`;
const esc = v => String(v??"").replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";");
const money = n => "$"+(n/100).toFixed(2);
const clock = n => new Date(n*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});
const date = n => new Date(n*1000).toLocaleString([], {month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});
const statuses = {new:"New",approval:"Needs approval",uncertain:"Check payment",changed:"Retry blocked",refunded:"Refunded",closed:"Closed",denied:"Over limit",rejected:"Declined"};
const badge = c => `<span class="badge ${c.status}">${statuses[c.status]}</span>`;
const btn = (a,t,k="secondary",icon="") => `<button type="button" data-act="${a}" class="${k}" aria-label="${esc(t)}">${icon?ic(icon):""}${esc(t)}</button>`;
const primary = (a,t) => `<button type="button" data-act="${a}" class="primary">${esc(t)} ${ic("next")}</button>`;
const avatar = c => `<span class="avatar tone${c.product}">${esc(c.name.split(/\s+/).slice(0,2).map(w=>w[0]).join("").toUpperCase())}</span>`;
const image = id => `<span class="product p${id}" aria-hidden="true"></span>`;
const modal = $("#modal");
const main = $("#main");
let cases=[], products=[], folder="inbox", filter="open", selected="", busy=false, noticeTimer;
// Keep unfinished sandbox replies in this tab when moving between workbench and inbox.
const drafts = new Map();
const draftKey = c => "ablate.reply."+c.operation;
function saveDraft(c, value){
  if(value===null)drafts.delete(c.ref);
  else drafts.set(c.ref,value);
  try{
    if(value===null)sessionStorage.removeItem(draftKey(c));
    else sessionStorage.setItem(draftKey(c),value);
  }catch{/* Private browsing may only allow in-memory drafts. */}
}
if(location.pathname==="/refunds"){
  const brand=$(".brand");
  brand.href="/workbench";
  brand.title="Back to workbench";
  brand.insertAdjacentHTML("afterend",'<a class="home-link" href="/workbench">'+ic("back")+' Workbench</a>');
}
const item = () => cases.find(c=>c.ref===selected);
const latest = c => c.events.findLast(e=>e.receipt);
const names = {inbox:"Inbox",approve:"Approvals",activity:"Activity",protection:"Protection"};
const headings = {inbox:"Refund inbox",approve:"Approvals",activity:"Activity",protection:"Protection"};
$("#help").innerHTML=ic("help");
$("#new").innerHTML=ic("plus")+"New";
$("#search-icon").innerHTML=ic("search");
function toast(text,error=false){
  const t=$("#toast");
  t.textContent=text;
  t.hidden=false;t.className=error?"error":"";
  clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>t.hidden=true,error?6500:3500);
}
function visible() {
  const q=$("#query").value.trim().toLowerCase().replace(/^#/,"");
  return cases.filter(c=>{
    if(folder==="approve"&&c.status!=="approval")return false;
    if(folder==="inbox"&&filter!=="all"&&((filter==="closed")!==(c.status==="closed")))return false;
    return [c.ref,c.name,c.reason,c.refund,products[c.product][0],c.payment].join(" ").toLowerCase().includes(q);
  });
}
function renderList(){
  const approvals=cases.filter(c=>c.status==="approval").length;
  $("#nav").innerHTML=Object.entries(names).map(([k,label])=>
    `<a href="#${k}" ${folder===k?'aria-current="page"':""}>${ic(k)}${label}${k==="approve"&&approvals?`<b>${approvals}</b>`:""}</a>`).join("");
  $("#folder").textContent=headings[folder];
  $("#filters").innerHTML=folder==="inbox"?["open","closed","all"].map(k=>
    `<button data-filter="${k}" aria-pressed="${filter===k}">${k[0].toUpperCase()+k.slice(1)}${k==="open"?" <small>"+cases.filter(c=>c.status!=="closed").length+"</small>":""}</button>`).join(""):"";
  const matches=visible();
  if(folder==="activity")matches.sort((a,b)=>b.events.at(-1).at-a.events.at(-1).at);
  $("#list").innerHTML=matches.map(c=>
    `<button class="thread" data-ref="${esc(c.ref)}" aria-pressed="${selected===c.ref}">
     ${avatar(c)}<span class="preview"><span class="row"><strong>${esc(c.name)}</strong><span class="price">${money(c.amount)}</span></span>
     <span class="subject">${folder==="activity"?esc(c.events.at(-1).label):"#"+esc(c.ref)+" · "+esc(c.reason)}</span>
     <span class="row">${badge(c)}<time>${clock(c.events.at(-1).at)}</time></span></span></button>`).join("") ||
    `<div class="blank">${ic("inbox")}<b>${$("#query").value?"No matching requests":folder==="approve"?"No pending approvals":"No requests here"}</b>${btn("clear","Show all requests","text")}</div>`;
}
function field(label,content){return `<label class="field"><span>${esc(label)}</span>${content}</label>`}
function amountField(n,id="amount"){
  return `<div class="amount"><span>$</span><input aria-label="Amount in dollars" name="${id}" inputmode="decimal" required maxlength="8" pattern="[0-9]+([.][0-9]{1,2})?" value="${(n/100).toFixed(2)}"><small>USD</small></div>`;
}
function panel(c){
  let title,copy,controls="",theme="green",icon="shield",tag="Sentinel protection";
  const paid=money(c.amount);
  if(badProof(c))return `<section class="protection">${routePanel(c)}<h3>Review a mismatch</h3>
    <p>The stored receipt or payment failed verification. Check the records before continuing.</p>
    <div class="actions">${primary("trace","Review checks")}</div></section>`;
  if(c.status==="new"||c.status==="denied"){
    const needs=c.amount>7500;
    title=c.status==="new"?"Prepare refund":"Adjust refund amount";
    copy=c.status==="denied"?"The $200 limit blocked this request. No refund was issued.":"Check the amount and the original payment method before you proceed.";
    controls=`<form id="refund">${field("Refund amount",amountField(c.amount))}
      <div id="policy-text" class="hint"></div>
      <label class="checkline"><input type="checkbox" name="lose">Simulate a lost confirmation</label>
      <div class="actions"><button class="primary" id="review">${needs?"Review request":"Review refund"}${ic("next")}</button>${btn("reject","Decline","text")}</div></form>`;
  }else if(["uncertain","changed"].includes(c.status)){
    const changed=c.status==="changed";
    title=changed?"Second refund blocked":"Did the refund go through?";
    copy=changed?`The AI agent tried ${money(c.changed)} after losing confirmation of the ${paid} refund. Sentinel stopped that second attempt. Check whether the first refund went through.`:
      `The AI agent requested ${paid} and lost the confirmation. Sentinel paused further refunds. Check the payment to see if ${esc(c.name.split(" ")[0])} was already refunded.`;
    controls=`<div class="actions">${primary("check","Check payment")}${btn("inspect","View receipt","text")}</div>`;
  }else if(c.status==="approval"){
    title="Review this refund";
    tag="Supervisor review · Sandbox";theme="amber";icon="approve";
    copy=`${paid} exceeds the $75 automatic refund limit. No money has moved. Review the return before approving or declining it.`;
    controls=`<div class="actions">${primary("approve","Approve "+paid)}${btn("reject","Decline")}</div>`;
  }else{
    const closed=c.status==="closed";
    const recovered=hasRecovery(c);
    const repeated=latest(c)?.receipt.decision==="SUPPRESSED_DUPLICATE";
    icon=closed?"check":c.refund?"shield":"alert";
    title=closed?"Request closed":repeated?"Duplicate prevented":c.refund?(recovered?"Original refund found":paid+" refunded"):"Refund declined";
    copy=repeated?`Sentinel returned the original ${paid} refund, ${esc(c.refund)}. No second refund was issued.`:
      c.refund?`${paid} confirmed on the original payment. ${recovered?"Sentinel stopped the retry. Only one refund was issued.":"One refund issued for this order."}`:"No refund was issued for this request.";
    controls=`<div class="actions">${latest(c)?btn("inspect","View receipt","secondary","receipt"):""}${closed?btn("next","Next open request","text","arrow"):c.refund&&!repeated?btn("repeat","Test exact retry","text","refresh"):latest(c)?btn("download","Download","text","download"):""}</div>`;
  }
  return `<section class="protection ${theme}">${routePanel(c)}<div class="tag">${ic(icon)}${tag}</div><h3>${title}</h3><p>${copy}</p>${proofSummary(c)}${controls}</section>`;
}
function response(c){
  if(badProof(c)&&c.status!=="closed")return "";
  if(!["refunded","rejected","closed"].includes(c.status))return "";
  const closed=c.status==="closed";
  if(!closed&&!drafts.has(c.ref)){
    try{
      const saved=sessionStorage.getItem(draftKey(c));
      if(saved!==null)drafts.set(c.ref,saved);
    }catch{/* Use the default reply when storage is disabled. */}
  }
  const draft=drafts.get(c.ref)??`Hi ${c.name.split(" ")[0]}, ${c.refund?`I’ve confirmed your ${money(c.amount)} refund for order #${c.ref}. It was issued once to your original payment method. Your reference is ${c.refund}.`:`We couldn’t approve the refund for order #${c.ref}. No refund has been issued. Please contact us if you have additional return details.`}`;
  return `<section class="reply"><h3>${ic("mail")}${closed?"Saved reply":"Reply to "+esc(c.name.split(" ")[0])}</h3>
   ${closed?`<p class="message">${esc(c.reply)}</p><div class="actions">${btn("copy","Copy reply","secondary","copy")}</div>`:
   `<form id="reply"><textarea aria-label="Customer reply" name="reply" maxlength="2000" required rows="5">${esc(draft)}</textarea>
    <div class="actions"><button class="primary">Save reply &amp; close ${ic("check")}</button>${btn("copy","Copy reply","text","copy")}</div></form>`}
   <p class="hint">Sandbox only. Replies are saved here and never emailed.</p></section>`;
}
function timeline(c){
  return `<section class="timeline"><h3>Activity</h3><ol>${c.events.map((e,i)=>
    `<li><span class="pin">${ic(e.note?"note":e.receipt?e.verified?"shield":"alert":"check")}</span><div>
      ${e.receipt?`<button class="event" data-event="${i}">${esc(e.label)} ${ic("arrow")}</button>`:`<b>${esc(e.label)}</b>`}
      ${e.note?`<p class="message">${esc(e.note)}</p>`:""}
      <small>${date(e.at)}${e.amount?" · "+money(e.amount):""}</small>
    </div></li>`).join("")}</ol></section>`;
}
function details(c){
  const [name,variant]=products[c.product];
  return `<div class="details">
    <section class="order"><h3>${ic("order")}Order details</h3>
    <div class="item">${image(c.product)}<div><b>${esc(name)}</b><p>${esc(variant)} · Qty 1</p></div></div>
    <dl><div><dt>Paid</dt><dd>${money(c.paid)}</dd></div>
    <div><dt>Method</dt><dd>${ic("card")} Visa •• 4242</dd></div>
    <div><dt>Refunded</dt><dd>${c.refund?money(c.amount):["uncertain","changed"].includes(c.status)?"Unconfirmed":"$0.00"}</dd></div></dl>
    ${btn("payment","Payment details","text","arrow")}</section>
    ${timeline(c)}</div>`;
}
function renderCase(){
  $("#workspace").classList.toggle("monitor-mode",folder==="protection");
  if(folder==="protection"){protectionView();return}
  const c=item();
  if(!c){
    main.innerHTML=`<div class="blank large">${ic("inbox")}<h2>${folder==="approve"?"All caught up":"Choose a request"}</h2>${btn("clear","Back to inbox","secondary","back")}</div>`;
    return;
  }
  main.innerHTML=`<div class="case-head">
   <div class="inline"><button class="back" data-act="list" aria-label="All requests">${ic("back")}</button><h2>Order #${esc(c.ref)}</h2>${badge(c)}</div>
   <div class="inline">${c.status==="closed"?"":btn("note","Add note","secondary compact","note")}<button class="icon-btn" title="Refresh" data-act="reload" aria-label="Refresh">${ic("refresh")}</button></div>
   </div>
   <div class="content">
    <div class="work">
     <section class="customer">
      <div class="row"><div class="inline">${avatar(c)}<div><b>${esc(c.name)}</b><p>${esc(c.reason)}</p></div></div><time>${date(c.events[0].at)}</time></div>
      <p class="message">${esc(c.message)}</p>
     </section>
     <div class="mobile-order">${image(c.product)}<span>${esc(products[c.product][0])}</span><b>${money(c.paid)}</b></div>
     ${panel(c)}${response(c)}
     ${c.status==="uncertain"&&!badProof(c)?`<details class="advanced"><summary>Try a different amount</summary><p>See what happens if the agent asks for one cent more before the original refund is confirmed.</p>${btn("drift","Try "+money(c.amount+1),"secondary","refresh")}</details>`:""}
    </div>
    ${details(c)}
   </div>`;
  if($("#refund"))updateAmount();
  main.scrollTop=0;
}
function render(){
  renderList();renderCase();
}
function openCase(ref) {
  if(folder==="inbox"&&location.hash.startsWith("#order/"))history.replaceState(null,"","#order/"+ref);
  selected=ref;render();$("#workspace").classList.add("reading");
  main.focus({preventScroll:true});window.scrollTo(0,0);
}
function navigate(){
  if(modal.open)modal.close();
  const hash=location.hash.slice(1);
  const direct=hash.startsWith("order/")?cases.find(c=>c.ref===hash.slice(6)):null;
  folder=Object.hasOwn(names,hash)?hash:"inbox";
  filter="open";$("#query").value="";
  if(direct){
    if(direct.status==="closed")filter="closed";
    openCase(direct.ref);return;
  }
  selected=visible()[0]?.ref||"";
  $("#workspace").classList.remove("reading");
  render();
}
function popup(title,html){
  modal.innerHTML=`<div class="row"><h2 id="dialog-title">${esc(title)}</h2><button data-act="dismiss" aria-label="Close" class="icon-btn">${ic("close")}</button></div>${html}`;
  if(!modal.open)modal.showModal();
  modal.scrollTop=0;
}
function cents(v){
  const s=v.trim();
  if(!/^\d+(\.\d{1,2})?$/.test(s))return 0;
  const [n,d=""]=s.split(".");
  return Number(n)*100+Number(d.padEnd(2,"0"));
}
function updateAmount(){
  const c=item(),n=cents($("#refund").elements.amount.value);
  $("#review").disabled=n<=0||n>c.paid;
  $("#policy-text").textContent= n<=0?"Enter a positive amount in dollars.":n>c.paid?"Only "+money(c.paid)+" was paid.":n>20000?"Above the $200 policy limit. Sentinel will block this amount.":n>7500?"Requires supervisor approval above $75.":"Within the $75 automatic approval limit.";
}
function create(){
  popup("New refund request",`<p>Use sample information. This creates a local test order and opens it for review.</p>
  <form id="create">
  <div class="fields">${field("Customer",'<input name="name" required maxlength="60" placeholder="Alex Rivera" autocomplete="off">')}
   ${field("Order number",'<input name="ref" required maxlength="22" value="'+(Math.max(10482,...cases.map(c=>/^\d{1,7}$/.test(c.ref)?Number(c.ref):0))+1)+'">')}</div>
  ${field("Product",'<select name="product">'+products.map(([name],i)=>`<option value="${i}">${esc(name)}</option>`).join("")+'</select>')}
  <div class="fields">${field("Payment amount",amountField(products[0][2],"paid"))}
  ${field("Reason",'<select name="reason"><option>Returned item</option><option>Size issue</option><option>Damaged item</option><option>Missing delivery</option><option>Other</option></select>')}</div>
  ${field("Customer message",'<textarea name="message" required maxlength="1000" rows="3">I returned this item. Could you refund my original payment?</textarea>')}
  <button class="primary">Create request ${ic("next")}</button></form>`);
  $("#create").elements.name.focus();
}
function inspect(e){if(e)receiptDetail(item(),e)}
function download(e){
  const a=document.createElement("a");
  a.href=URL.createObjectURL(new Blob([JSON.stringify(e.receipt,null,2)],{type:"application/json"}));
  a.download=e.receipt.receipt_id+".json";a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
let pending=null;
function confirmAction(action,n,lose=false){
  const c=item();
  const title={submit:n>20000?"Check policy":n>7500?"Request approval":"Issue refund",approve:"Approve and refund",reject:"Decline request"}[action];
  pending={ref:c.ref,version:c.version,action,amount:n,lose};
  popup(title,`<p>Order #${esc(c.ref)} · ${esc(c.name)}</p>
    <div class="confirm">${image(c.product)}<div><b>${esc(products[c.product][0])}</b><p>Visa •• 4242</p></div><strong>${money(n)}</strong></div>
    <p>${action==="reject"?"The request will be declined. No refund will be issued.":action==="submit"&&n>7500?"Sentinel checks the amount before any simulated refund.": "This will refund the original simulated payment."}
    ${lose?" The confirmation will time out.":""} No real money moves.</p>
    <div class="actions">${primary("confirm",title)}${btn("dismiss","Cancel")}</div>`);
}
async function request(data=null,recheck=false){
  if(busy)return;
  busy=true;
  document.body.setAttribute("aria-busy","true");
  try{
    const res=await fetch("/desk",data?{method:"POST",headers:{"Content-Type":"application/json","X-Desk":"1"},body:JSON.stringify(data)}:{cache:"no-store"});
    const payload=await res.json();
    if(!res.ok)throw Error(payload.error||"Unable to load the workspace.");
    cases=payload.cases;products=payload.products;integrity=payload.integrity;
    if(recheck){
      render();
      if(modal.open&&item())trace(item(),true);
      return;
    }
    if(modal.open)modal.close();
    if(!data&&!selected){navigate();return}
    if(data){
      selected=payload.selected;
      if(data.action==="create"||folder==="approve"&&item().status!=="approval"){
        history.replaceState(null,"","#inbox");folder="inbox";filter="open";$("#query").value="";
      }
      if(data.action==="close"){
        saveDraft(item(),null);filter="closed";
      }
      $("#workspace").classList.add("reading");
    }
    render();
    if(data){toast(item().events.at(-1).label);window.scrollTo(0,0)}
    else toast("Inbox refreshed");
  }catch(e){
    const msg=e.message==="Failed to fetch"?"Connection lost. Refresh before trying again.":e.message;
    if(modal.open){
      modal.querySelector(".warning")?.remove();
      const p=document.createElement("p");p.className="warning";p.role="alert";p.textContent=msg;
      modal.append(p);p.scrollIntoView({block:"nearest"});
    }else toast(msg,true);
    if(!cases.length)$("#list").innerHTML='<div class="blank">Inbox unavailable.'+btn("reload","Try again")+"</div>";
  }finally{busy=false;document.body.removeAttribute("aria-busy")}
}
function send(action,extra={}){
  const c=item();
  return request({ref:c.ref,version:c.version,action,...extra});
}
$("#query").oninput=()=>{
  const matches=visible();
  if(!matches.some(c=>c.ref===selected)){
    selected=matches[0]?.ref||"";
    renderCase();
  }
  renderList();
};
$("#nav").addEventListener("click",e=>{
  if(e.target.closest("a")?.getAttribute("href")===location.hash)navigate();
});
$(".brand").addEventListener("click",()=>{if(location.hash==="#inbox")navigate()});
window.addEventListener("hashchange",navigate);
document.addEventListener("keydown",e=>{
  if(folder!=="protection"&&e.key==="/"&&!modal.open&&!e.target.matches("input,textarea,select")){
    e.preventDefault();$("#workspace").classList.remove("reading");$("#query").focus();
  }
});
document.addEventListener("input",e=>{
  const field=e.target;
  if(field.name==="amount")updateAmount();
  if(field.name==="reply")saveDraft(item(),field.value);
  if(field.name==="product")$("#create").elements.paid.value=(products[Number(field.value)][2]/100).toFixed(2);
});
document.addEventListener("submit",e=>{
  e.preventDefault();
  const form=e.target,d=Object.fromEntries(new FormData(form));
  if(form.id==="refund")confirmAction("submit",cents(d.amount),!!d.lose);
  if(form.id==="create")request({...d,action:"create",product:Number(d.product),paid:cents(d.paid)});
  if(form.id==="reply")send("close",{reply:d.reply});
  if(form.id==="note")send("note",{note:d.note});
});
document.addEventListener("click",async e=>{
  if(e.target===modal){modal.close();return}
  const b=e.target.closest("button");
  if(!b||busy)return;
  const d=b.dataset,c=item(),a=d.act;
  if(d.jump)return focusOrder(d.jump);
  if(d.screen){protectionTab=d.screen;protectionView();return}
  if(d.order){selected=d.order;inspect(item().events[Number(d.index)]);return}
  if(d.test)return showExperiment(d.test);
  if(a==="agent")return showAgent();
  if(a==="trace")return trace(c);
  if(a==="reverify")return request(null,true);
  if(a==="retry-tests")return showRecordings();
  if(d.ref)return openCase(d.ref);
  if(d.filter){filter=d.filter;selected=visible()[0]?.ref||"";render();return}
  if(d.event)return inspect(c.events[Number(d.event)]);
  if(d.save)return download(c.events[Number(d.save)]);
  if(a==="dismiss")return modal.close();
  if(a==="list"){
    if(location.hash.startsWith("#order/"))history.replaceState(null,"","#inbox");
    return $("#workspace").classList.remove("reading");
  }
  if(a==="new"&&products.length)return create();
  if(a==="reload"){recording=null;return request()}
  if(a==="clear"||a==="next"){
    history.replaceState(null,"","#inbox");navigate();
    if(a==="next"&&selected)openCase(selected);
    else if(a==="clear"){filter="all";selected=visible()[0]?.ref||"";render()}
    return;
  }
  if(a==="inspect")return inspect(latest(c));
  if(a==="download")return download(latest(c));
  if(a==="repeat")return popup("Test an exact retry",`<p>Replay the same ${money(c.amount)} request for order #${esc(c.ref)}. Sentinel will check the saved operation. This sandbox check cannot issue another refund.</p>
    <div class="actions">${primary("check","Replay request")}${btn("dismiss","Cancel")}</div>`);
  if(a==="approve"||a==="reject")return confirmAction(a,c.amount,c.lose);
  if(a==="confirm")return request(pending);
  if(a==="check"||a==="drift")return send(a);
  if(a==="copy"){
    try{await navigator.clipboard.writeText(c.reply||$("#reply").elements.reply.value);toast("Reply copied")}
    catch{toast("Select the reply text to copy it.",true)}
  }
  if(a==="note")popup("Add internal note",`<form id="note">${field("Visible in this request’s activity",'<textarea autofocus name="note" rows="4" maxlength="1000" required></textarea>')}<button class="primary">Save note</button></form>`);
  if(a==="policy")popup("Refund sandbox",`<p>Sentinel protects customers from duplicate refunds when an AI agent loses a payment confirmation. Practice with sample orders here. Payments and replies stay local.</p>
    <h3>How to work a request</h3><p>Select a customer or create a request. Check a missing confirmation before retrying. For a new return, review the amount and confirm the refund. Save the reply to close the case.</p>
    <h3>Refund rules</h3><p>Up to $75 can be refunded directly. Above $75, review the request in Approvals. Over $200 is blocked. You can play both roles in this isolated workspace.</p>
    <p>Requests are saved locally for this browser. Use fictional data only.</p>${btn("dismiss","Got it","primary")}`);
  if(a==="payment")popup("Payment details",`<h3>Order #${esc(c.ref)} · ${money(c.paid)}</h3><p>Visa ending 4242 · Sandbox</p>
    <dl><div><dt>Payment</dt><dd><code>${esc(c.payment)}</code></dd></div><div><dt>Refund ID</dt><dd>${esc(c.refund||"Not confirmed")}</dd></div>
    <div><dt>Status</dt><dd>${badge(c)}</dd></div></dl>${latest(c)?btn("inspect","Latest receipt","secondary","receipt"):""}`);
});
request();
