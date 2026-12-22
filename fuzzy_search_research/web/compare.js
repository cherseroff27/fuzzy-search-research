"use strict";
const $ = id => document.getElementById(id);
const mainMethods = ["token_set", "char_tfidf", "bm25", "hybrid_rrf"];
const labelNames = {relevant:"Релевантный", not_relevant:"Нерелевантный",
                    unknown:"Неизвестно", unjudged:"Не проверен"};
let info = null, result = null, mode = "frozen", requestId = 0;
let selected = new Set(mainMethods);
function el(tag, text, cls) {
  const x = document.createElement(tag);
  if(text !== undefined) x.textContent = text;
  if(cls) x.className = cls;
  return x;
}
function message(text, error=false){
  $("compare-message").textContent=text;
  $("compare-message").classList.toggle("error",error);
}
async function get(path){
  const res=await fetch(path,{cache:"no-store"});
  if(!res.ok){
    let body;
    try{body=await res.json();}catch{}
    throw new Error(typeof body?.detail==="string"?body.detail:"Не удалось получить результаты.");
  }
  return res.json();
}
function setMode(next){
  mode=next; requestId++; result=null;
  $("frozen-controls").hidden=next!=="frozen";
  $("live-controls").hidden=next!=="live";
  for(const name of ["frozen","live"]){
    $(name+"-tab").classList.toggle("active",name===next);
    $(name+"-tab").setAttribute("aria-pressed",String(name===next));
  }
  $("comparison-results").hidden=true; message("");
  $("compare-hint").textContent=next==="frozen"
    ?"Зафиксированные выдачи пилота и оценки из выбранного ZIP. Баллы методов не сравнимы между собой."
    :"Поиск по локальному снимку. Для нового запроса экспертных оценок нет, а замер времени носит демонстрационный характер.";
  if(next==="frozen") loadFrozen();
  else $("live-query").focus();
}
function options(){
  const filter=$("query-filter").value.trim().toLocaleLowerCase();
  const select=$("query-select"), prev=select.value;
  select.replaceChildren();
  for(const source of ["B2","B1a","B1b"]){
    const group=el("optgroup"); group.label=source;
    for(const q of info.queries.filter(q=>q.query_source===source && (q.query_id+" "+q.query_raw).toLocaleLowerCase().includes(filter))){
      const opt=el("option",q.query_id+" — "+q.query_raw); opt.value=q.query_id; group.append(opt);
    }
    if(group.children.length) select.append(group);
  }
  if([...select.options].some(x=>x.value===prev))select.value=prev;
  select.disabled=!select.options.length;
  loadFrozen();
}
async function loadFrozen(){
  const qid=$("query-select").value, id=++requestId;
  $("comparison-results").hidden=true; $("need-description").hidden=true;
  if(!qid){message("Запросы не найдены.");return;}
  message("Загрузка сохранённой выдачи…");
  try{
    const data=await get("/api/compare/frozen/"+encodeURIComponent(qid));
    if(id!==requestId||mode!=="frozen")return;
    result=data;
    $("need-description").textContent=data.need+" · Обязательные признаки: "+data.mandatory;
    $("need-description").hidden=false;
    message(""); show();
  }catch(e){if(id===requestId)message(e.message,true);}
}
async function loadLive(event){
  event.preventDefault();
  const q=$("live-query").value.trim();
  if(!q){message("Введите поисковый запрос.",true);return;}
  const id=++requestId;
  $("comparison-results").hidden=true; $("live-submit").disabled=true;
  message("Поиск по снимку… Первый запрос может занять больше времени из-за построения индексов.");
  try{
    const data=await get("/api/compare/live?"+new URLSearchParams({q}));
    if(id!==requestId||mode!=="live")return;
    result=data; message(""); show();
  }catch(e){if(id===requestId)message(e.message,true);}
  finally{$("live-submit").disabled=false;}
}
function show(){
  $("comparison-title").textContent=result.query;
  $("comparison-context").textContent=result.mode==="frozen"?result.query_id+" · сохранённый Top-10":"Демонстрационная выдача · до 10 товаров";
  $("result-legend").textContent=result.mode==="frozen"
    ?"Зелёный — подтверждено; красный — не подходит; янтарный — недостаточно сведений; серый — не проверен. Пустая ячейка означает отсутствие результата на этой позиции."
    :"Релевантность не размечена. Баллы разных методов имеют разные шкалы. Время одного вызова не является результатом эксперимента.";
  const options=$("method-options"); options.replaceChildren();
  for(const key of Object.keys(result.methods)){
    const label=el("label",undefined,"choice"), input=el("input");
    input.type="checkbox"; input.checked=selected.has(key); input.dataset.method=key;
    input.addEventListener("change",()=>{if(input.checked)selected.add(key);else selected.delete(key);renderTable();});
    label.append(input,document.createTextNode(info.methods[key]));options.append(label);
  }
  $("comparison-results").hidden=false; renderTable();
}
function renderTable(){
  if(!result)return;
  const keys=Object.keys(result.methods).filter(m=>selected.has(m));
  const head=$("compare-head"), body=$("compare-body");
  head.replaceChildren();body.replaceChildren();
  const row=el("tr"); row.append(el("th","Место","compare-rank"));
  for(const key of keys){
    const data=result.methods[key], th=el("th");
    th.append(el("div",info.methods[key],"compare-method-name"));
    if(result.mode==="frozen"){
      const first=data.hits.find(h=>h.label==="relevant");
      const count=data.hits.filter(h=>h.label==="relevant").length;
      th.append(el("div",first?"Первый подтверждённый: "+first.rank:"Нет подтверждённых","muted"),
                el("div",count+" релевантных из "+data.hits.length,"muted"));
    }else{
      th.append(el("div",data.hits.length+" товаров · "+data.elapsed_ms.toFixed(2)+" мс","muted"));
    }
    row.append(th);
  }
  head.append(row);
  if(!keys.length){const tr=el("tr");tr.append(el("td","Выберите хотя бы один алгоритм."));body.append(tr);return;}
  for(let i=0;i<10;i++){
    const tr=el("tr");tr.append(el("td",String(i+1),"compare-rank"));
    for(const key of keys){
      const h=result.methods[key].hits[i], td=el("td");
      if(!h){td.append(el("span","—","muted"));tr.append(td);continue;}
      td.classList.add("compare-hit");
      if(h.label)td.classList.add("hit-"+h.label);
      td.append(el("div",h.name,"compare-product"));
      if(h.code||h.path)td.append(el("div",[h.code,h.path].filter(Boolean).join(" · "),"muted"));
      if(h.label)td.append(el("span",labelNames[h.label]||h.label,"status "+h.label));
      if($("show-scores").checked)td.append(el("div","Балл: "+h.score.toPrecision(5),"muted"));
      tr.append(td);
    }
    body.append(tr);
  }
}
$("frozen-tab").onclick=()=>setMode("frozen");
$("live-tab").onclick=()=>setMode("live");
$("query-filter").addEventListener("input",options);
$("query-select").addEventListener("change",loadFrozen);
$("live-controls").addEventListener("submit",loadLive);
$("show-scores").addEventListener("change",renderTable);
$("select-all-methods").onclick=()=>{selected=new Set(Object.keys(result.methods));show();};
$("select-main-methods").onclick=()=>{selected=new Set(mainMethods);show();};
(async()=>{
  try{
    info=await get("/api/compare");
    $("live-tab").disabled=false;
    $("compare-info").textContent=info.products+" товаров · локальный снимок";
    if(info.frozen){
      $("frozen-tab").disabled=false;
      $("frozen-information").textContent=info.queries.length+" запросов · запуск "+info.frozen.created_utc+" · SHA-256 экспорта "+info.frozen.annotation_sha256.slice(0,12)+"…";
      options();
    }else{
      setMode("live");
      $("compare-hint").textContent+=" Для просмотра пилота перезапустите annotate с --comparison-run и --comparison-archive.";
    }
  }catch(e){message(e.message,true);}
})();
