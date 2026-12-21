"use strict";
const $ = id => document.getElementById(id);
const state = {overview:null,nid:null,need:null,mode:"pool",offset:0,limit:50,total:0,selected:null,request:0,busy:false,loading:false,items:[],checked:new Set(),activeId:null,activeIndex:0,lastQuick:null};
const labels = {relevant:"Релевантный",not_relevant:"Нерелевантный",unknown:"Неизвестно",unjudged:"Не проверен"};
const reviewNames = {in_progress:"В процессе",pool_reviewed:"Пул проверен",catalog_exhaustive:"Весь каталог проверен"};
const actions = {pin:"Добавлен в пул",judgment:"Оценка изменена",quick_judgment:"Быстрая оценка",quick_undo:"Быстрая оценка отменена",review:"Состояние проверки",review_invalidated:"Проверка переоткрыта"};
function el(tag, text, cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function notice(text,error=false){$("notice").textContent=text;$("notice").className=error?"error":"";}
async function api(url, opts={}){
  const res=await fetch(url,{...opts,headers:{...(opts.headers||{}),...(opts.method?{"Content-Type":"application/json","X-Annotation-Client":"local"}:{})}});
  if(!res.ok){let msg="Ошибка "+res.status;try{const d=await res.json();msg=typeof d.detail==="string"?d.detail:"Некорректные данные";}catch{}throw Error(msg);}
  return res.json();
}
function needPath(nid=state.nid){return "/api/needs/"+encodeURIComponent(nid);}
function drawSidebar(){
  const o=state.overview;
  const done=o.needs.filter(n=>n.review_state!=="in_progress").length;
  $("progress").textContent=done+" из "+o.needs.length+" потребностей проверено";
  $("progress-bar").max=o.needs.length;$("progress-bar").value=done;
  const f=$("need-filter").value.toLocaleLowerCase();
  $("need-list").replaceChildren();
  for(const n of o.needs.filter(n=>(n.need_id+" "+n.information_need+" "+n.need_source).toLocaleLowerCase().includes(f))){
    const b=el("button",undefined,"need-button"+(n.need_id===state.nid?" active":""));b.type="button";
    b.append(el("strong",n.need_id+" · "+reviewNames[n.review_state]),el("span",n.information_need),el("span",n.pool_judged+"/"+n.pool_size+" в пуле","muted"));
    b.addEventListener("click",()=>choose(n.need_id).catch(e=>notice(e.message,true)));$("need-list").append(b);
  }
  const i=o.needs.findIndex(n=>n.need_id===state.nid);
  $("prev-need").disabled=i<=0;$("next-need").disabled=i<0||i>=o.needs.length-1;
}
function applySummary(summary){
  const old=state.overview.needs.find(n=>n.need_id===summary.need_id);Object.assign(old,summary);
  if(state.nid===summary.need_id && state.need){state.need.summary=summary;drawStats();}
  drawSidebar();
}
function drawStats(){
  const s=state.need.summary;
  $("stats").replaceChildren();
  for(const [name,value] of [["Проверено в пуле",s.pool_judged+"/"+s.pool_size],["Релевантных",s.relevant],["Неизвестно",s.unknown],["Просмотрено в каталоге",s.judged+"/"+s.catalog_size]]){
    const c=el("div",undefined,"stat");c.append(el("strong",String(value)),el("span",name));$("stats").append(c);
  }
}
function drawNeed(){
  const {need,queries,summary}=state.need;
  $("need-id").textContent=need.need_id+" · "+need.need_source;
  $("need-title").textContent=need.information_need;
  $("role").textContent=need.user_role+" · "+need.intent_type;
  $("mandatory").textContent=need.mandatory_constraints;
  $("preferences").textContent=need.optional_preferences||"Нет";
  $("need-notes").textContent=need.notes;
  $("query-list").replaceChildren(...queries.map(q=>el("li",q.query_source+": "+q.query_raw)));
  $("review-state").value=summary.review_state;$("review-rationale").value=summary.review_rationale;
  $("history-details").open=false;$("history").replaceChildren();
  for(const id of ["need-panel","candidate-panel","review-panel"])$(id).hidden=false;
  drawStats();drawSidebar();
}
async function choose(nid){
  if(state.busy||$("judge-dialog").open)return;
  state.nid=nid;state.need=null;state.offset=0;state.mode="pool";
  state.checked.clear();state.activeId=null;state.activeIndex=0;state.items=[];
  $("quick-note").value="";$("quick-reason").selectedIndex=0;$("quick-unknown-reason").selectedIndex=0;$("quick-evidence").selectedIndex=0;$("quick-pref").value="not_assessed";
  quickMessage("");
  const request=++state.request;
  for(const id of ["need-panel","candidate-panel","review-panel"])$(id).hidden=true;
  const data=await api(needPath(nid));
  if(request!==state.request)return;
  state.need=data;$("search").value="";$("group").value="";$("label-filter").value="unjudged";
  drawNeed();await loadCandidates();
}
function quickMessage(message,error=false){
  const n=$("quick-message");n.textContent=message;n.className=error?"error":"";
}
function unjudgedItems(){return state.items.filter(x=>x.judgment.label==="unjudged");}
function activeItem(){return unjudgedItems().find(x=>x.product.id===state.activeId);}
function selectedItems(){return unjudgedItems().filter(x=>state.checked.has(x.product.id));}
function quickTargets(){const chosen=selectedItems();return chosen.length?chosen:activeItem()?[activeItem()]:[];}
function syncQuick(){
  const blocked=state.busy||state.loading||!state.need;
  const selected=selectedItems(),active=activeItem(),targets=quickTargets();
  $("selection-count").textContent="Выбрано "+selected.length+" из "+unjudgedItems().length+" непроверенных";
  $("quick-target").textContent=selected.length?"Действие: выбранные "+selected.length+" позиц.":active?"Действие: "+active.product.name:"Нет непроверенных строк";
  $("select-page").disabled=blocked||!unjudgedItems().length;
  $("clear-selection").disabled=blocked||!selected.length;
  for(const label of ["relevant","not_relevant","unknown"])$("batch-"+label).disabled=blocked||!targets.length;
  $("undo-quick").disabled=blocked||!state.lastQuick||state.lastQuick.nid!==state.nid;
  $("quick-pref").disabled=blocked||!state.need?.need.optional_preferences;
  for(const id of ["quick-note","quick-reason","quick-unknown-reason","quick-evidence","page-size","search","group","label-filter","pool-tab","catalog-tab"])$(id).disabled=blocked;
  $("filters").querySelector("button").disabled=blocked;
  $("prev-page").disabled=blocked||state.offset===0;
  $("next-page").disabled=blocked||state.offset+state.limit>=state.total;
  for(const tr of $("candidate-list").querySelectorAll("tr")){
    const id=tr.dataset.pid;
    tr.classList.toggle("quick-active",id===state.activeId);
    tr.classList.toggle("quick-selected",state.checked.has(id));
    const checkbox=tr.querySelector('input[type="checkbox"]');
    if(checkbox){checkbox.checked=state.checked.has(id);checkbox.disabled=blocked;}
    for(const button of tr.querySelectorAll("button"))button.disabled=blocked;
  }
}
function setActive(pid,scroll=false){
  const rows=unjudgedItems(),idx=rows.findIndex(x=>x.product.id===pid);
  if(idx<0)return;
  state.activeId=pid;state.activeIndex=idx;syncQuick();
  if(scroll){
    const tr=Array.from($("candidate-list").rows).find(row=>row.dataset.pid===pid);
    tr?.scrollIntoView({block:"nearest"});
  }
}
function toggleChecked(pid,value){
  if(state.busy||state.loading||!unjudgedItems().some(x=>x.product.id===pid))return;
  if(value)state.checked.add(pid);else state.checked.delete(pid);
  setActive(pid);syncQuick();
}
function highlightNumbers(cell,text){
  // Display only literal numeric fragments; no guessed characteristics or scores.
  const chunks=String(text).split(/(\d+(?:[.,]\d+)?)/g);
  for(let i=0;i<chunks.length;i++)cell.append(i%2?el("mark",chunks[i]):document.createTextNode(chunks[i]));
}
function makeCandidateRow(item){
  const tr=el("tr"),p=item.product;tr.dataset.pid=p.id;
  const check=el("td"),name=el("td");
  highlightNumbers(name,p.name);
  if(item.judgment.label==="unjudged"){
    tr.tabIndex=0;
    const input=el("input");input.type="checkbox";input.setAttribute("aria-label","Выбрать "+p.name);
    input.addEventListener("change",()=>toggleChecked(p.id,input.checked));check.append(input);
    tr.addEventListener("click",e=>{if(!e.target.closest("button,input")){tr.focus({preventScroll:true});setActive(p.id);}});
  }else check.textContent="—";
  const groupCell=el("td");
  if(p.pathName){
    const groupButton=el("button",p.pathName,"secondary group-link");groupButton.type="button";groupButton.title="Фильтр по этой группе";
    groupButton.addEventListener("click",()=>{if(state.busy||state.loading)return;$("group").value=p.pathName;state.offset=0;state.activeId=null;state.activeIndex=0;runCandidates();});
    groupCell.append(groupButton);
  }
  groupCell.append(el("small",[p.code&&"Код: "+p.code,p.article&&"Арт.: "+p.article].filter(Boolean).join(" · "),"muted"));
  tr.append(check,name,groupCell);
  const status=el("td");status.append(el("span",labels[item.judgment.label],"status "+item.judgment.label));tr.append(status);
  const action=el("td"), wrap=el("div",undefined,"row-actions");
  if(item.judgment.label==="unjudged"){
    for(const [label,text,cls] of [["relevant","✓","quick-relevant"],["not_relevant","×","quick-negative"],["unknown","?","quick-unknown"]]){
      const button=el("button",text,cls);button.type="button";button.title=labels[label];button.setAttribute("aria-label",labels[label]+": "+p.name);
      button.addEventListener("click",()=>saveQuick(label,[item]));wrap.append(button);
    }
  }
  const b=el("button",item.judgment.label==="unjudged"?"Подробнее":"Изменить","secondary");b.type="button";
  b.addEventListener("click",()=>openJudge(item));wrap.append(b);action.append(wrap);tr.append(action);
  return tr;
}
async function loadCandidates(){
  if(!state.need)return;
  const request=++state.request,nid=state.nid;state.loading=true;state.checked.clear();state.items=[];
  $("pool-tab").classList.toggle("active",state.mode==="pool");$("catalog-tab").classList.toggle("active",state.mode==="catalog");
  $("scope-hint").textContent=state.mode==="pool"?"Пул — начальный список, а не эталон. Проверьте полноту через весь каталог.":"Поиск по всему неархивному каталогу. Можно добавить товар в пул или оценить сразу.";
  const params=new URLSearchParams({mode:state.mode,query:$("search").value,group:$("group").value,label:$("label-filter").value,offset:state.offset,limit:state.limit});
  $("candidate-list").replaceChildren();$("candidate-total").textContent="Загрузка…";syncQuick();
  try{
    const data=await api(needPath(nid)+"/candidates?"+params);
    if(request!==state.request||nid!==state.nid)return;
    state.total=data.total;
    if(state.offset>=data.total&&state.offset>0){state.offset=Math.max(0,Math.floor((data.total-1)/state.limit)*state.limit);return loadCandidates();}
    state.items=data.items;
    const available=unjudgedItems();
    const found=available.findIndex(x=>x.product.id===state.activeId);
    state.activeIndex=found>=0?found:Math.max(0,Math.min(state.activeIndex,available.length-1));
    state.activeId=available[state.activeIndex]?.product.id||null;
    $("candidate-total").textContent=data.total+" позиций";
    if(!data.total&&state.mode==="pool"&&$("label-filter").value==="unjudged"&&
       state.need.summary.pool_size>0&&state.need.summary.pool_judged===state.need.summary.pool_size)
      $("scope-hint").textContent="Все позиции текущего пула оценены. Проверьте полноту во всём каталоге и сохраните состояние проверки.";
    $("page-info").textContent=data.total?(state.offset+1)+"–"+Math.min(state.offset+state.limit,data.total)+" из "+data.total:"Нет совпадений";
    $("candidate-list").replaceChildren(...data.items.map(makeCandidateRow));
  }finally{if(request===state.request){state.loading=false;syncQuick();}}
}
function quickPayload(label,items){
  const note=$("quick-note").value.trim();
  let rationale,evidence=$("quick-evidence").value,preference="not_assessed";
  if(label==="relevant"){
    rationale="Эксперт подтвердил все обязательные признаки: "+state.need.need.mandatory_constraints+".";
    if(state.need.need.intent_type==="known_item")rationale+=" Идентичность целевой позиции подтверждена экспертом.";
    if(state.need.need.optional_preferences)preference=$("quick-pref").value;
  }else if(label==="not_relevant"){
    rationale=$("quick-reason").value;
    if(!rationale&&!note)throw Error("Введите своё обоснование.");
  }else{
    rationale=$("quick-unknown-reason").value;
    if((!rationale||rationale.includes("другой обязательной"))&&!note)throw Error("Укажите, какой обязательный признак неизвестен.");
    evidence="insufficient";
  }
  if(evidence==="verified_external"&&!note)throw Error("Укажите источник и подтверждённые характеристики в уточнении.");
  if(note)rationale+=(rationale?" ":"")+note;
  return {label,preference,evidence_type:evidence,rationale,items:items.map(x=>({product_id:x.product.id,expected_revision:x.judgment.revision}))};
}
async function saveQuick(label,items=quickTargets()){
  if(state.busy||state.loading||$("judge-dialog").open||!items.length)return;
  if(items.some(x=>x.judgment.label!=="unjudged"||!state.items.includes(x)))return;
  let body;try{body=quickPayload(label,items);}catch(err){quickMessage(err.message,true);return;}
  const nid=state.nid;busy(true);
  try{
    const data=await api(needPath(nid)+"/quick-judgments",{method:"POST",body:JSON.stringify(body)});
    state.lastQuick={nid,batchId:data.batch_id};applySummary(data.summary);
    quickMessage("Сохранено: "+data.count+" · "+labels[label]+". Можно отменить последнее действие.");
    try{await refreshCurrent();}catch(e){quickMessage("Оценки сохранены; не удалось обновить список: "+e.message,true);}
  }catch(e){quickMessage(e.message,true);}
  finally{busy(false);if(items.length===1&&state.activeId)setActive(state.activeId,true);}
}
async function undoQuick(){
  const last=state.lastQuick;
  if(state.busy||state.loading||$("judge-dialog").open||!last||last.nid!==state.nid)return;
  busy(true);
  try{
    const data=await api(needPath(last.nid)+"/quick-judgments/"+encodeURIComponent(last.batchId)+"/undo",{method:"POST"});
    state.lastQuick=null;applySummary(data.summary);quickMessage("Отменено: "+data.count+" оценок.");
    try{await refreshCurrent();}catch(e){quickMessage("Оценки отменены; обновление списка не удалось: "+e.message,true);}
  }catch(e){quickMessage(e.message,true);}finally{busy(false);}
}
function openJudge(item){
  if(state.busy||state.loading)return;
  state.selected={...item,nid:state.nid};const j=item.judgment;
  $("judge-product").textContent=item.product.name;
  $("judge-info").textContent=[item.product.pathName,item.product.code&&"Код: "+item.product.code,"ID: "+item.product.id].filter(Boolean).join(" · ");
  $("judge-need").textContent=state.need.need.mandatory_constraints;
  document.querySelectorAll('input[name="judgment"]').forEach(r=>r.checked=r.value===j.label);
  $("judge-pref").value=j.preference;$("evidence").value=j.evidence_type;$("rationale").value=j.rationale;$("judge-error").textContent="";
  $("pin").disabled=item.in_pool;$("pin").textContent=item.in_pool?"Уже в пуле":"Добавить в пул";syncJudge();
  $("judge-dialog").showModal();
}
function syncJudge(){
  const v=document.querySelector('input[name="judgment"]:checked')?.value;
  $("judge-pref").disabled=v!=="relevant"||!state.need.need.optional_preferences;
  if($("judge-pref").disabled)$("judge-pref").value="not_assessed";
  $("evidence").disabled=v==="unjudged";$("evidence").required=v!=="unjudged";$("rationale").required=v!=="unjudged";
}
function busy(value){state.busy=value;$("save-judge").disabled=value;$("close-judge").disabled=value;$("pin").disabled=value||!!state.selected?.in_pool;syncQuick();}
$("judge-form").addEventListener("submit",async e=>{
  e.preventDefault();if(state.busy)return;busy(true);
  const x=state.selected;const label=document.querySelector('input[name="judgment"]:checked')?.value;
  try{
    const body={label,preference:$("judge-pref").value,evidence_type:label==="unjudged"?"":$("evidence").value,rationale:$("rationale").value,expected_revision:x.judgment.revision};
    const data=await api(needPath(x.nid)+"/judgments/"+encodeURIComponent(x.product.id),{method:"PUT",body:JSON.stringify(body)});
    state.lastQuick=null;applySummary(data.summary);$("judge-dialog").close();notice("Оценка сохранена в локальной базе.");await refreshCurrent();
  }catch(err){$("judge-error").textContent=err.message;notice(err.message,true);}finally{busy(false);}
});
$("pin").addEventListener("click",async()=>{
  if(state.busy)return;busy(true);const x=state.selected;
  try{const res=await api(needPath(x.nid)+"/pins/"+encodeURIComponent(x.product.id),{method:"POST"});x.in_pool=true;applySummary(res.summary);$("pin").textContent="Уже в пуле";notice("Товар добавлен в пул.");await refreshCurrent();}
  catch(e){$("judge-error").textContent=e.message;}finally{busy(false);}
});
async function refreshCurrent(){const nid=state.nid;const data=await api(needPath(nid));if(state.nid!==nid)return;state.need=data;applySummary(data.summary);$("review-state").value=data.summary.review_state;$("review-rationale").value=data.summary.review_rationale;await loadCandidates();if($("history-details").open)await history();}
async function history(){
  const nid=state.nid;const data=await api(needPath(nid)+"/history");if(nid!==state.nid)return;
  $("history").replaceChildren();
  if(!data.events.length)$("history").append(el("p","Изменений пока нет."));
  for(const event of data.events){
    let value={};try{value=JSON.parse(event.new_json||"{}");}catch{}
    $("history").append(el("p",event.timestamp_utc+" · "+(actions[event.action]||event.action)+" · "+(value.label?labels[value.label]:value.state||"")+" "+(value.rationale||"")+(event.product_id?" · ID "+event.product_id:"")));
  }
}
$("review-form").addEventListener("submit",async e=>{e.preventDefault();if(state.busy||state.loading)return;const nid=state.nid,btn=e.target.querySelector("button");btn.disabled=true;try{const s=await api(needPath(nid)+"/review",{method:"PUT",body:JSON.stringify({state:$("review-state").value,rationale:$("review-rationale").value})});applySummary(s);notice("Состояние проверки сохранено.");if(state.nid===nid&&$("history-details").open)await history();}catch(e){notice(e.message,true);}finally{btn.disabled=false;}});
$("history-details").addEventListener("toggle",()=>{if($("history-details").open)history().catch(e=>notice(e.message,true));});
$("close-judge").addEventListener("click",()=>$("judge-dialog").close());
$("judge-dialog").addEventListener("cancel",e=>{if(state.busy)e.preventDefault();});
document.querySelectorAll('input[name="judgment"]').forEach(r=>r.addEventListener("change",syncJudge));
$("need-filter").addEventListener("input",()=>state.overview&&drawSidebar());
function runCandidates(){if(!state.busy)loadCandidates().catch(e=>notice(e.message,true));}
$("select-page").addEventListener("click",()=>{if(state.busy||state.loading)return;state.checked=new Set(unjudgedItems().map(x=>x.product.id));syncQuick();});
$("clear-selection").addEventListener("click",()=>{state.checked.clear();syncQuick();});
for(const label of ["relevant","not_relevant","unknown"])$("batch-"+label).addEventListener("click",()=>saveQuick(label));
$("undo-quick").addEventListener("click",undoQuick);
$("page-size").addEventListener("change",()=>{state.limit=Number($("page-size").value);state.offset=0;runCandidates();});
document.addEventListener("keydown",event=>{
  if(!state.need||$("judge-dialog").open||state.busy||state.loading||event.altKey||event.metaKey||event.repeat)return;
  if(event.target instanceof Element && event.target.closest("input:not([type=checkbox]),textarea,select,[contenteditable=true]"))return;
  if(event.ctrlKey){if(event.key.toLowerCase()==="z"&&state.lastQuick?.nid===state.nid){event.preventDefault();undoQuick();}return;}
  if(event.key==="ArrowUp"||event.key==="ArrowDown"){
    const rows=unjudgedItems();if(!rows.length)return;
    event.preventDefault();const step=event.key==="ArrowUp"?-1:1;
    setActive(rows[Math.max(0,Math.min(rows.length-1,state.activeIndex+step))].product.id,true);return;
  }
  if(event.key===" "&&event.target instanceof Element&&!event.target.closest("button,a,input")){
    const row=activeItem();if(row){event.preventDefault();toggleChecked(row.product.id,!state.checked.has(row.product.id));}return;
  }
  const label={"1":"relevant","2":"not_relevant","3":"unknown"}[event.key];if(label&&quickTargets().length){event.preventDefault();saveQuick(label);}
});
$("filters").addEventListener("submit",e=>{e.preventDefault();state.offset=0;state.activeId=null;state.activeIndex=0;runCandidates();});
$("pool-tab").addEventListener("click",()=>{state.mode="pool";state.offset=0;state.activeId=null;state.activeIndex=0;runCandidates();});
$("catalog-tab").addEventListener("click",()=>{state.mode="catalog";state.offset=0;state.activeId=null;state.activeIndex=0;runCandidates();});
$("prev-page").addEventListener("click",()=>{state.offset=Math.max(0,state.offset-state.limit);state.activeId=null;state.activeIndex=0;runCandidates();});
$("next-page").addEventListener("click",()=>{state.offset+=state.limit;state.activeId=null;state.activeIndex=0;runCandidates();});
for(const [id,delta] of [["prev-need",-1],["next-need",1]])$(id).addEventListener("click",()=>{const i=state.overview.needs.findIndex(n=>n.need_id===state.nid);const next=state.overview.needs[i+delta];if(next)choose(next.need_id).catch(e=>notice(e.message,true));});
async function init(){
  state.overview=await api("/api/overview");
  $("catalog-info").textContent=state.overview.products+" товаров · "+state.overview.queries+" запросов · локальный снимок";
  for(const name of state.overview.groups){const o=el("option",name);o.value=name;$("group").append(o);}
  const first=state.overview.needs.find(n=>n.review_state==="in_progress")||state.overview.needs[0];
  if(first)await choose(first.need_id);
}
init().catch(e=>notice("Не удалось открыть приложение: "+e.message,true));
