"use strict";
/* Выбор доступного типа заявления напрямую из GetInquiryTypes. */
function inquiryTypesCard(signal){
 const root=card("Виды справок · справочник 1С");
 root.append(el("p","UID загружаются из GetInquiryTypes. Вводить идентификаторы вручную не требуется. Выберите зачётную книжку для проверки доступных видов.","muted"));
 const program=el("input");program.placeholder="Код зачётной книжки из 1С";program.maxLength=64;
 const choices=el("datalist");choices.id="inquiry-book-options";program.setAttribute("list",choices.id);
 const load=el("button","Получить из 1С");load.type="button";
 const bar=el("div",null,"toolbar");bar.append(field("Программа обучения",program),choices,load);
 const status=el("p","", "muted"),items=el("div",null,"settings-grid");
 status.setAttribute("role","status");root.append(bar,status,items);
 let busy=false,version=0;
 const services=[["call","Справка-вызов"],["study:gerb","Гербовая справка"]];
 async function refresh(withTypes){
  const v=++version;
  if(busy||signal.aborted)return;
  busy=true;load.disabled=true;status.textContent="Получаем список из 1С…";
  try{
   const book=program.value.trim();
   const data=await api("staff/inquiry-types"+(withTypes&&book?"?program="+encodeURIComponent(book):""),{signal});
   if(signal.aborted||v!==version)return;
   if(!withTypes&&data.books?.length){for(const b of data.books){const opt=el("option");opt.value=b;choices.append(opt)}program.value=data.books[0]}
   items.replaceChildren();
   if(!withTypes){status.textContent="Введите или выберите код зачётной книжки и нажмите «Получить из 1С».";return}
   if(!book){status.textContent="Укажите код зачётной книжки.";return}
   if(!data.items.length){status.textContent="По данной программе 1С не вернула доступных видов заявлений.";return}
   status.textContent="Получено видов: "+data.items.length+". Сопоставления сохраняются для всех программ и проверяются по данным 1С при каждой заявке.";
   for(const [key,label] of services){
    const block=el("div"),selectType=select([["","Автоматическое сопоставление"],...data.items.map(t=>[t.uid,(t.name||t.predefined||"Вид без названия")+" · "+t.code])]);
    selectType.value=data.mapping?.[key]||"";
    const note=el("p",data.recommended?.[key]?"Текущий разрешённый UID подтверждён для этой программы.":"Автоматически определить вид для данной программы не удалось.","muted");
    const save=el("button","Сохранить сопоставление");save.type="button";
    block.append(field(label,selectType),note,save);items.append(block);
    save.addEventListener("click",async()=>{
     if(signal.aborted||busy)return;
     if(!await requestConfirmation("Сохранить выбранный вид для услуги «"+label+"»?","Сохранить",signal))return;
     busy=true;save.disabled=true;
     try{
      await api("staff/inquiry-types",{method:"POST",json:{program:book,service:key,uid:selectType.value},signal});
      if(!signal.aborted){msg(label+": сопоставление сохранено");note.textContent=selectType.value?"Выбранный вид получен и проверен в 1С.":"Включено автоматическое сопоставление."}
     }catch(e){if(!signal.aborted)msg(e.message,true)}
     finally{busy=false;save.disabled=false}
    });
   }
  }catch(e){if(!signal.aborted){status.textContent=e.message;items.replaceChildren();msg(e.message,true)}}
  finally{busy=false;load.disabled=false}
 }
 load.onclick=()=>refresh(true);
 refresh(false);
 return root;
}
