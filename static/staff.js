"use strict";
const $=id=>document.getElementById(id);
let me=null,active="",revision=0,abort=null;
const panel=$("panel");
const GATEWAY=document.body.dataset.gateway==="true";
if(GATEWAY){$("login-form").hidden=true;$("logout").hidden=true;}
const titles={orders:"Заявки",reviews:"Отзывы",settings:"Настройки",kug:"Календарный учебный график",admin:"Администрирование"};
function el(tag,text,cls){const node=document.createElement(tag);if(text!=null)node.textContent=String(text);if(cls)node.className=cls;return node}
function msg(text="",error=false){$("notice").textContent=text;$("notice").classList.toggle("error",error)}
function setLogin(error=""){revision++;abort?.abort();me=null;panel.replaceChildren();$("workspace").hidden=true;$("login").hidden=false;$("login-error").textContent=GATEWAY?(error||"Откройте МФЦ из единого кабинета университета."):error}
async function api(path,{method="GET",json,form,signal}={}){
 const headers={"X-LK":"1"};let body=form;if(json!==undefined){headers["Content-Type"]="application/json";body=JSON.stringify(json)}
 const res=await fetch("./api/"+path,{method,headers,body,signal,credentials:"same-origin",cache:"no-store"});
 let data={};try{data=await res.json()}catch{}
 if(!res.ok){const e=new Error(data.error||"Ошибка сервера ("+res.status+")");e.status=res.status;if(res.status===401&&path!=="login")setLogin("Сессия истекла. Войдите снова.");throw e}
 return data;
}
function showWorkspace(){
 if(!["staff","admin"].includes(me?.role)){setLogin("Доступ разрешён только сотрудникам МФЦ.");return}
 $("login").hidden=true;$("workspace").hidden=false;$("user-name").textContent=me.name||"Сотрудник";$("user-role").textContent=me.role==="admin"?"Администратор":"Сотрудник";$("admin-link").hidden=me.role!=="admin";
 const page=location.pathname.endsWith("/admin")&&me.role==="admin"?"admin":"orders";open(page);
}
$("login-form").addEventListener("submit",async e=>{e.preventDefault();const f=e.currentTarget,button=f.querySelector("button");button.disabled=true;$("login-error").textContent="";try{const r=await api("login",{method:"POST",json:{login:f.login.value,password:f.password.value}});f.password.value="";if(!["staff","admin"].includes(r.role)){await api("logout",{method:"POST",json:{}});throw Error("У вас нет доступа в кабинет сотрудников.")}me=await api("me");showWorkspace()}catch(e){$("login-error").textContent=e.message}finally{button.disabled=false}});
$("logout").addEventListener("click",async()=>{try{await api("logout",{method:"POST",json:{}});if(location.pathname.endsWith("/admin"))location.assign("./staff");else setLogin()}catch(e){msg(e.message,true)}});
document.querySelectorAll("[data-tab]").forEach(b=>b.addEventListener("click",()=>open(b.dataset.tab)));
async function open(tab){
 if(!me||!(tab in titles)||tab==="admin"&&me.role!=="admin")return;
 active=tab;const seq=++revision;abort?.abort();abort=new AbortController();const signal=abort.signal;
 document.querySelectorAll("[data-tab],#admin-link").forEach(b=>b.setAttribute("aria-current",String((b.dataset.tab||"admin")===tab)));
 $("page-title").textContent=titles[tab];msg();panel.replaceChildren(el("p","Загрузка…","muted"));
 try{const content=await ({orders,reviews,settings,kug,admin})[tab](signal);if(seq===revision&&me)panel.replaceChildren(content)}
 catch(e){if(e.name!=="AbortError"&&seq===revision&&me){panel.replaceChildren(el("p",e.message,"card"));msg(e.message,true)}}
}
function action(text,fn,confirmFirst){
 const b=el("button",text);b.type="button";
 b.addEventListener("click",async()=>{
  try{if(confirmFirst&&!await confirmFirst())return;b.disabled=true;await fn()}
  catch(e){if(me)msg(e.message,true)}
  finally{b.disabled=false}
 });
 return b;
}
function requestConfirmation(title,acceptText,signal){
 if(signal.aborted)return Promise.resolve(false);
 const dialog=el("dialog",null,"confirmation"),heading=el("h2",title);
 heading.id="staff-confirm-title";
 dialog.setAttribute("aria-labelledby",heading.id);
 const buttons=el("div",null,"confirmation-actions");
 const cancel=el("button","Отмена"),accept=el("button",acceptText,"primary");
 cancel.type=accept.type="button";cancel.autofocus=true;
 buttons.append(cancel,accept);dialog.append(heading,buttons);
 return new Promise((resolve,reject)=>{
  const dismiss=()=>dialog.close();
  cancel.addEventListener("click",dismiss);
  accept.addEventListener("click",()=>dialog.close("confirmed"));
  dialog.addEventListener("close",()=>{
   signal.removeEventListener("abort",dismiss);
   dialog.remove();
   resolve(!signal.aborted&&dialog.returnValue==="confirmed");
  },{once:true});
  document.body.append(dialog);
  try{dialog.showModal()}catch(e){dialog.remove();reject(e);return}
  signal.addEventListener("abort",dismiss,{once:true});
 });
}
function field(name,input){const label=el("label",name);label.append(input);return label}
function select(items){const s=el("select");for(const [v,t] of items){const o=el("option",t);o.value=v;s.append(o)}return s}
function card(title){const c=el("div",null,"card");if(title)c.append(el("h2",title));return c}
function table(headers,rows){const wrap=el("div",null,"scroll"),t=el("table"),head=el("thead"),tr=el("tr");headers.forEach(h=>tr.append(el("th",h)));head.append(tr);t.append(head);const body=el("tbody");for(const row of rows){const tr=el("tr");for(const v of row){const td=el("td");td.append(v instanceof Node?v:document.createTextNode(v==null||v===""?"—":String(v)));tr.append(td)}body.append(tr)}t.append(body);wrap.append(t);if(!rows.length)wrap.append(el("p","Ничего не найдено.","muted"));return wrap}
function badge(text,code){const p=el("span",text,"pill");if(["need","error","rej","ready","done","signed","sign","work"].includes(code))p.classList.add(code);return p}
async function orders(signal){
 const root=el("div"),bar=el("form",null,"toolbar");const q=el("input");q.placeholder="Номер или название услуги";
 const status=select([["","Все статусы"],...Object.entries(me.status||{}).map(([k,v])=>[k,v[0]])]);const svc=el("input");svc.placeholder="Код услуги (необязательно)";
 const submit=el("button","Найти","primary");submit.type="submit";const body=card("Реестр заявок");
 let queryVersion=0;
 const refresh=async()=>{const v=++queryVersion;const params=new URLSearchParams({q:q.value.trim(),status:status.value,svc:svc.value.trim()});const data=await api("staff/orders?"+params,{signal});if(signal.aborted||v!==queryVersion)return;const items=data.items||[];body.replaceChildren(el("h2","Реестр заявок"),el("p","Показано: "+items.length+" (до 300 последних записей)","muted"),table(["Номер","Услуга","Статус","Создана","Обновлена","Обмен с 1С","Комментарий"],items.map(o=>[o.onec_number||o.id,o.title,badge(o.status_text||o.status,o.status),o.created,o.updated,badge(({sent:"Передано",queued:"В очереди",error:"Ошибка"})[o.sync]||o.sync,o.sync),el("div",o.comment||"—","detail")])));};
 const sync=action("Синхронизация 1С",async()=>{
  const r=await api("staff/sync",{method:"POST",json:{}});
  if(signal.aborted)return;
  await refresh();
  if(!signal.aborted)msg("Отправлено: "+r.sent+" · обновлено: "+r.changed);
 },()=>requestConfirmation("Запустить обмен заявками с 1С?","Запустить",signal));
 bar.append(field("Поиск",q),field("Статус",status),field("Услуга",svc),submit,action("Обновить",refresh),sync);
 bar.addEventListener("submit",async e=>{e.preventDefault();try{await refresh()}catch(e){if(!signal.aborted)msg(e.message,true)}});root.append(bar,body);await refresh();return root;
}
async function reviews(signal){const r=await api("staff/reviews",{signal}),root=el("div"),metrics=el("div",null,"cards");for(const [label,val] of [["Средняя оценка",r.avg??"—"],["Отзывов",r.n??0]]){const c=card(label);c.append(el("div",val,"metric"));metrics.append(c)}root.append(metrics);const c=card("Отзывы по услугам");c.append(table(["Заявка","Услуга","Оценка","Отзыв","Дата"],(r.items||[]).map(x=>[x.id,x.title,x.rating,el("div",x.review||"—","detail"),x.review_at])));root.append(c);return root}
const numeric={limit:["Лимит заявок",1,3],keep_days:["Дней до архива",0,90],need_days:["Рабочих дней на исправление",0,10],income_days:["Дней для справок о доходах",0,7]};
function dadataCard(signal){
 const root=card("DaData · Справочник организаций");
 const status=el("p","Загружаем настройки…","muted"),key=el("input");
 key.type="password";key.autocomplete="off";key.maxLength=256;
 key.placeholder="Вставьте новый API-ключ";key.spellcheck=false;
 const check=el("button","Проверить подключение"),save=el("button","Сохранить ключ","primary");
 check.type=save.type="button";
 const row=el("div",null,"toolbar"),result=el("p");
 result.setAttribute("role","status");
 row.append(field("API-ключ DaData",key),check,save);
 root.append(status,row,el("p","Оставьте поле пустым для проверки действующего ключа. При сохранении новый ключ проверяется повторно.","muted"),result);
 let ready=false,busy=false,configured=false;
 function controls(){
  key.disabled=busy||!ready;
  check.disabled=key.disabled||(!configured&&!key.value.trim());
  save.disabled=key.disabled||!key.value.trim();
 }
 function report(text,bad=false){
  result.textContent=text;
  result.className=bad?"pill error":"";
 }
 async function run(op=""){
  if(busy||signal.aborted)return;
  busy=true;controls();
  const token=key.value.trim();
  try{
   if(op==="save"&&!await requestConfirmation("Сохранить ключ DaData для всего МФЦ?","Сохранить",signal))return;
   if(signal.aborted)return;
   if(op)report(op==="save"?"Проверяем и сохраняем…":"Проверяем подключение…");
   const data=await api("staff/dadata"+(op?"/"+op:""),op?{method:"POST",json:{token},signal}:{signal});
   if(signal.aborted)return;
   ready=true;configured=data.configured;
   status.textContent=({cabinet:"Ключ задан в личном кабинете",server:"Ключ задан на сервере",
    none:"Ключ ещё не задан",error:"Ошибка чтения ключа на сервере"})[data.source];
   if(op==="save"){key.value="";report("Ключ сохранён. Поиск организаций подключён.")}
   if(op==="check")report(token?"Подключение работает. Новый ключ ещё не сохранён.":"Подключение работает.");
  }catch(e){
   if(signal.aborted)return;
   if(!op)status.textContent="Настройки DaData недоступны";
   report(e.status?e.message:"Ответ сервера не получен. Обновите страницу и проверьте подключение.",true);
  }finally{busy=false;controls()}
 }
 key.addEventListener("input",()=>{report("");controls()});
 check.onclick=()=>run("check");save.onclick=()=>run("save");
 const clear=()=>{key.value="";controls()};
 window.addEventListener("pagehide",clear,{signal});
 signal.addEventListener("abort",clear,{once:true});
 controls();
 if(location.protocol==="https:")run();
 else status.textContent="Для работы с ключом откройте кабинет через HTTPS.";
 return root;
}
async function settings(signal){const r=await api("staff/settings",{signal}),root=el("div"),c=card("Параметры работы");c.append(table(["Настройка","Значение"],Object.entries(numeric).map(([k,v])=>[v[0],r.settings?.[k]])));root.append(c);const catalog=card("Каталог услуг");catalog.append(table(["Код","Услуга","Категория","Доступ"],(r.services||[]).map(s=>[s.id,s.t,s.g,(s.levels||[]).join(", ")])));root.append(catalog);if(me.role==="admin"&&r.can_edit)root.prepend(dadataCard(signal));return root}
async function kug(signal){const r=await api("staff/kug",{signal}),root=el("div"),c=card("Загруженный график");c.append(el("p",r.file?"Файл: "+r.file+" · строк: "+r.rows+" · групп: "+Object.keys(r.groups||{}).length:"График пока не загружен"));const a=el("a","Скачать шаблон XLSX");a.href="./api/staff/kug/template";c.append(a);root.append(c);const rows=Object.entries(r.groups||{}).map(([k,v])=>[k,el("div",JSON.stringify(v),"detail")]);const group=card("Группы");group.append(table(["Группа","График"],rows));root.append(group);if(me.role==="admin"){const upload=card("Загрузка графика"),form=el("form",null,"toolbar"),file=el("input");file.type="file";file.accept=".xlsx,.csv";file.required=true;const b=el("button","Загрузить","primary");form.append(field("Файл XLSX или CSV",file),b);form.addEventListener("submit",async e=>{e.preventDefault();const selected=file.files[0];if(!selected)return;try{if(!await requestConfirmation("Заменить текущий учебный график?","Заменить",signal))return;b.disabled=true;const data=new FormData();data.append("files",selected);const result=await api("staff/kug",{method:"POST",form:data});if(signal.aborted)return;await open(active);msg("Загружено строк: "+result.rows+" · групп: "+result.groups+" · предупреждений: "+(result.warn_total||0))}catch(e){msg(e.message,true)}finally{b.disabled=false}});upload.append(form);root.prepend(upload)}return root}
async function admin(signal){const r=await api("staff/settings",{signal});if(!r.can_edit)throw Error("Требуются права администратора");const root=el("div"),c=card("Параметры МФЦ"),grid=el("div",null,"settings-grid");for(const [key,[label,min,max]] of Object.entries(numeric)){const f=el("form"),input=el("input");input.type="number";input.required=true;input.min=min;input.max=max;input.step=1;input.value=r.settings[key];const b=el("button","Сохранить");f.append(field(label,input),b);f.addEventListener("submit",async e=>{e.preventDefault();b.disabled=true;try{if(!input.checkValidity())return;await api("staff/settings",{method:"POST",json:{key,value:Number(input.value)}});if(!signal.aborted)msg(label+": сохранено")}catch(e){msg(e.message,true)}finally{b.disabled=false}});grid.append(f)}c.append(grid);root.append(c);
 root.prepend(dadataCard(signal));
 root.prepend(inquiryTypesCard(signal));
 const advanced=card("Расширенные настройки"),g=el("div",null,"settings-grid");advanced.append(el("p","Редактирование JSON для опытного администратора. Изменения применяются к каталогу и формам студентов; проверяйте данные перед сохранением.","muted"));
 for(const [key,label] of Object.entries({access:"Доступность услуг",signers:"Подписанты",forms:"Шаблоны заявлений",extra:"Дополнительные заявления",holidays:"Нерабочие дни"})){const f=el("form"),area=el("textarea");area.value=JSON.stringify(r.settings[key],null,2);const b=el("button","Сохранить");f.append(field(label,area),b);f.addEventListener("submit",async e=>{e.preventDefault();try{const value=JSON.parse(area.value);if(!await requestConfirmation("Применить изменения: "+label+"?","Применить",signal))return;b.disabled=true;await api("staff/settings",{method:"POST",json:{key,value}});if(!signal.aborted)msg(label+": сохранено")}catch(e){msg(e.message,true)}finally{b.disabled=false}});g.append(f)}advanced.append(g);root.append(advanced);const k=card("Календарный учебный график");k.append(action("Перейти к загрузке КУГ",()=>open("kug")));root.append(k);return root}
(async()=>{try{me=await api("me");showWorkspace()}catch(e){setLogin(e.status===401?"":e.message)}})();
