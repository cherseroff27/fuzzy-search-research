"use strict";
const $ = id => document.getElementById(id);
const state = {overview:null,nid:null,need:null,mode:"pool",offset:0,limit:25,total:0,selected:null,request:0,busy:false};
const labels = {relevant:"Релевантный",not_relevant:"Нерелевантный",unknown:"Неизвестно",unjudged:"Не проверен"};
const reviewNames = {in_progress:"В процессе",pool_reviewed:"Пул проверен",catalog_exhaustive:"Весь каталог проверен"};
const actions = {pin:"Добавлен в пул",judgment:"Оценка изменена",review:"Состояние проверки",review_invalidated:"Проверка переоткрыта"};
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
  const request=++state.request;
  for(const id of ["need-panel","candidate-panel","review-panel"])$(id).hidden=true;
  const data=await api(needPath(nid));
  if(request!==state.request)return;
  state.need=data;$("search").value="";$("group").value="";$("label-filter").value="all";
  drawNeed();await loadCandidates();
}
async function loadCandidates(){
  if(!state.need)return;
  const request=++state.request;const nid=state.nid;
  $("pool-tab").classList.toggle("active",state.mode==="pool");$("catalog-tab").classList.toggle("active",state.mode==="catalog");
  $("scope-hint").textContent=state.mode==="pool"?"Пул — начальный список, а не эталон. Проверьте полноту через весь каталог.":"Поиск по всему неархивному каталогу. Можно добавить товар в пул или оценить сразу.";
  const params=new URLSearchParams({mode:state.mode,query:$("search").value,group:$("group").value,label:$("label-filter").value,offset:state.offset,limit:state.limit});
  $("candidate-list").replaceChildren();$("candidate-total").textContent="Загрузка…";
  const data=await api(needPath(nid)+"/candidates?"+params);
  if(request!==state.request||nid!==state.nid)return;
  state.total=data.total;
  if(state.offset>=data.total&&state.offset>0){state.offset=Math.max(0,Math.floor((data.total-1)/state.limit)*state.limit);return loadCandidates();}
  $("candidate-total").textContent=data.total+" позиций";
  $("page-info").textContent=data.total?(state.offset+1)+"–"+Math.min(state.offset+state.limit,data.total)+" из "+data.total:"Нет совпадений";
  $("prev-page").disabled=state.offset===0;$("next-page").disabled=state.offset+state.limit>=data.total;
  for(const item of data.items){
    const tr=el("tr");const p=item.product;
    tr.append(el("td",p.name),el("td",[p.pathName,p.code&&"Код: "+p.code,p.article&&"Арт.: "+p.article].filter(Boolean).join(" · ")||"—"));
    const status=el("td");status.append(el("span",labels[item.judgment.label],"status "+item.judgment.label));tr.append(status);
    const action=el("td");const b=el("button",item.judgment.label==="unjudged"?"Оценить":"Изменить","secondary");b.type="button";
    b.addEventListener("click",()=>openJudge(item));action.append(b);tr.append(action);$("candidate-list").append(tr);
  }
}
function openJudge(item){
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
function busy(value){state.busy=value;$("save-judge").disabled=value;$("close-judge").disabled=value;$("pin").disabled=value||!!state.selected?.in_pool;}
$("judge-form").addEventListener("submit",async e=>{
  e.preventDefault();if(state.busy)return;busy(true);
  const x=state.selected;const label=document.querySelector('input[name="judgment"]:checked')?.value;
  try{
    const body={label,preference:$("judge-pref").value,evidence_type:label==="unjudged"?"":$("evidence").value,rationale:$("rationale").value,expected_revision:x.judgment.revision};
    const data=await api(needPath(x.nid)+"/judgments/"+encodeURIComponent(x.product.id),{method:"PUT",body:JSON.stringify(body)});
    applySummary(data.summary);$("judge-dialog").close();notice("Оценка сохранена в локальной базе.");await refreshCurrent();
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
$("review-form").addEventListener("submit",async e=>{e.preventDefault();const nid=state.nid,btn=e.target.querySelector("button");btn.disabled=true;try{const s=await api(needPath(nid)+"/review",{method:"PUT",body:JSON.stringify({state:$("review-state").value,rationale:$("review-rationale").value})});applySummary(s);notice("Состояние проверки сохранено.");if(state.nid===nid&&$("history-details").open)await history();}catch(e){notice(e.message,true);}finally{btn.disabled=false;}});
$("history-details").addEventListener("toggle",()=>{if($("history-details").open)history().catch(e=>notice(e.message,true));});
$("close-judge").addEventListener("click",()=>$("judge-dialog").close());
$("judge-dialog").addEventListener("cancel",e=>{if(state.busy)e.preventDefault();});
document.querySelectorAll('input[name="judgment"]').forEach(r=>r.addEventListener("change",syncJudge));
$("need-filter").addEventListener("input",()=>state.overview&&drawSidebar());
function runCandidates(){loadCandidates().catch(e=>notice(e.message,true));}
$("filters").addEventListener("submit",e=>{e.preventDefault();state.offset=0;runCandidates();});
$("pool-tab").addEventListener("click",()=>{state.mode="pool";state.offset=0;runCandidates();});
$("catalog-tab").addEventListener("click",()=>{state.mode="catalog";state.offset=0;runCandidates();});
$("prev-page").addEventListener("click",()=>{state.offset=Math.max(0,state.offset-state.limit);runCandidates();});
$("next-page").addEventListener("click",()=>{state.offset+=state.limit;runCandidates();});
for(const [id,delta] of [["prev-need",-1],["next-need",1]])$(id).addEventListener("click",()=>{const i=state.overview.needs.findIndex(n=>n.need_id===state.nid);const next=state.overview.needs[i+delta];if(next)choose(next.need_id).catch(e=>notice(e.message,true));});
async function init(){
  state.overview=await api("/api/overview");
  $("catalog-info").textContent=state.overview.products+" товаров · "+state.overview.queries+" запросов · локальный снимок";
  for(const name of state.overview.groups){const o=el("option",name);o.value=name;$("group").append(o);}
  const first=state.overview.needs.find(n=>n.review_state==="in_progress")||state.overview.needs[0];
  if(first)await choose(first.need_id);
}
init().catch(e=>notice("Не удалось открыть приложение: "+e.message,true));
