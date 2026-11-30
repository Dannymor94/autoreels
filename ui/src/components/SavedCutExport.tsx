import {useEffect,useRef,useState} from "react";
import {api,type CutDemoView} from "../api/client";
import {abortable,savedCutPlan,renderSavedCut,type CutExportPlan} from "../savedCutExport";

export function SavedCutExport({view,disabled,compact=false}:{view:CutDemoView;disabled:boolean;compact?:boolean}){
  let plan:CutExportPlan|undefined,reason="";
  try{plan=savedCutPlan(view);}catch(e){reason=e instanceof Error?e.message:"План недоступен.";}
  const [busy,setBusy]=useState(false),[done,setDone]=useState(0),[message,setMessage]=useState("");
  const [file,setFile]=useState<Blob|null>(null),[url,setUrl]=useState<string|null>(null);
  const current=useRef<AbortController|null>(null),alive=useRef(true);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;current.current?.abort();};},[]);
  useEffect(()=>{if(!file){setUrl(null);return;}const next=URL.createObjectURL(file);setUrl(next);return()=>URL.revokeObjectURL(next);},[file]);
  const same=(fresh:CutDemoView,expected:CutExportPlan)=>JSON.stringify(savedCutPlan(fresh))===JSON.stringify(expected);
  async function run(){
    if(!plan||disabled||current.current)return;
    const expected=plan,controller=new AbortController();current.current=controller;
    setBusy(true);setDone(0);setFile(null);setMessage("");
    const timer=setTimeout(()=>controller.abort(),35000);
    try{
      if(!same(await abortable(api.syntheticCut(controller.signal),controller.signal),expected))throw Error("Ревизия изменилась. Обновите редактор.");
      if(controller.signal.aborted)throw Error("Экспорт отменён.");
      const mp4=await renderSavedCut(expected,controller.signal,n=>{if(alive.current)setDone(n);});
      if(!same(await abortable(api.syntheticCut(controller.signal),controller.signal),expected))throw Error("Ревизия изменилась во время экспорта. Результат отброшен.");
      if(alive.current&&!controller.signal.aborted){setFile(mp4);setMessage("Тестовый MP4 сформирован.");}
    }catch(e){if(alive.current)setMessage(controller.signal.aborted?"Экспорт отменён.":e instanceof Error?e.message:"Экспорт не выполнен.");}
    finally{clearTimeout(timer);current.current=null;if(alive.current)setBusy(false);}
  }
  return <section className="saved-cut-export" aria-label="Экспорт сохранённой тестовой нарезки">
    <h3>{compact?"Сохранить видео":"Локальный экспорт тестовой нарезки"}</h3>
    <p className="secondary">{compact?"Только встроенные материалы. Переходы и слои включены.":<>Ревизия {view.revision} · H.264, 96×160, 30 кадров/с. Только встроенный исходник и тестовые визуальные материалы. Переходы и слои включены. Не экспорт рабочего проекта.</>} {plan?.soundtrack?"Фоновый WAV → нативный AAC-LC; без речи и без подмены звука.":"Без звука."}</p>
    {reason&&<p role="status">{reason}</p>}
    {disabled&&<p className="secondary">Сначала завершите или отмените несохранённые правки.</p>}
    <button className={url&&file?"v2-button":"v2-primary"} type="button" aria-label="Сформировать MP4 этой ревизии" disabled={busy||disabled||!plan} onClick={()=>void run()}>{url&&file?"Сформировать заново":compact?"Сформировать MP4":"Сформировать MP4 этой ревизии"}</button>
    {busy&&<><progress max={plan?.frames.length??1} value={done} aria-label="Кадры локального экспорта"/>
      <button type="button" onClick={()=>{current.current?.abort();setMessage("Экспорт отменяется…");}}>Отменить локальный экспорт</button></>}
    {message&&<p role="status">{message}</p>}
    {url&&file&&plan&&!disabled&&<p><a className="v2-primary export-download" aria-label="Скачать MP4 этой ревизии" href={url} download={"autoreels-test-r"+plan.revision+"-"+plan.sha.slice(0,8)+".mp4"}>{compact?"Скачать MP4":"Скачать MP4 этой ревизии"}</a> · {plan.duration.toFixed(2)} с</p>}
  </section>;
}
