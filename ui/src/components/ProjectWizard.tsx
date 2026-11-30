import {useEffect,useState} from "react";
import {useQuery} from "@tanstack/react-query";
import {api,type RenderMode} from "../api/client";
const modes=[
  {id:"auto",label:"Автомонтаж",detail:"Предложения коротких роликов из длинного видео."},
  {id:"manual",label:"Ручной монтаж",detail:"Самостоятельный выбор фрагментов."},
  {id:"clean",label:"Очистка длинного видео",detail:"Предложения удалить повторы и неудачные дубли."}
] as const;
const targetLabels={desktop:"Mac / ПК",remote:"Доверенный сервер",mobile:"Телефон"} as const;
type TargetKind=RenderMode["kind"];
type VideoMetadata={width:number;height:number;duration:number};
type LocalSource={file:File;url:string;metadata:VideoMetadata|null;failed:boolean};
const validFile=(file:File)=>file.size>0&&file.name.length<=240&&!/[\u0000-\u001f\u007f]/.test(file.name)&&/\.(mp4|mov|webm)$/i.test(file.name);
function durationLabel(seconds:number){
  const n=Math.floor(seconds),h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=n%60;
  return (h?h+":":"")+String(m).padStart(2,"0")+":"+String(s).padStart(2,"0");
}
export function ProjectWizard({onClose}:{onClose:()=>void}){
  const [step,setStep]=useState(0),[file,setFile]=useState<File|null>(null);
  const [source,setSource]=useState<LocalSource|null>(null),[selectionError,setSelectionError]=useState(false);
  useEffect(()=>{
    if(!file)return;
    const url=URL.createObjectURL(file);
    setSource({file,url,metadata:null,failed:false});
    return ()=>URL.revokeObjectURL(url);
  },[file]);
  const pending=!!file&&(!source||source.file!==file||(!source.metadata&&!source.failed));
  const active=source?.file===file?source:null;
  const ready=!!active?.metadata&&!active.failed;
  useEffect(()=>{
    if(!active||active.metadata||active.failed)return;
    const url=active.url;
    const timer=window.setTimeout(()=>setSource(old=>old?.url===url&&!old.metadata?{...old,failed:true}:old),15000);
    return ()=>window.clearTimeout(timer);
  },[active]);
  function loaded(video:HTMLVideoElement,url:string){
    const metadata={width:video.videoWidth,height:video.videoHeight,duration:video.duration};
    const valid=metadata.width>0&&metadata.height>0&&Number.isFinite(metadata.duration)&&metadata.duration>0;
    setSource(old=>old?.url===url&&!old.failed?{...old,metadata:valid?metadata:null,failed:!valid}:old);
  }
  function failed(url:string){
    setSource(old=>old?.url===url?{...old,metadata:null,failed:true}:old);
  }
  const [mode,setMode]=useState<(typeof modes)[number]["id"]>("auto");
  const [targetKind,setTargetKind]=useState<TargetKind|"">("");
  const [targetId,setTargetId]=useState("");
  const inventory=useQuery({queryKey:["render-targets"],queryFn:api.renderTargets,enabled:step===2,retry:false});
  const inventoryValid=!inventory.isError&&!inventory.isFetching&&inventory.data?.schema_version===1;
  const matching=inventoryValid?inventory.data?.targets.filter(t=>t.kind===targetKind)??[]:[];
  const available=matching.filter(t=>t.authorized&&t.availability==="ready"&&t.capabilities.includes("render")&&
    matching.filter(other=>other.target_id===t.target_id).length===1);
  const selected=available.find(t=>t.target_id===targetId);
  function chooseTarget(kind:TargetKind){setTargetKind(kind);setTargetId("");}
  return <section className="v2-panel" aria-label="Создание проекта">
    <div className="wizard-heading"><h2>Создание проекта</h2><button className="v2-button" type="button" onClick={onClose}>Закрыть</button></div>
    <ol className="wizard-steps">{["Видео","Режим","Проверка"].map((n,i)=><li key={n} aria-current={i===step?"step":undefined}>{i+1}. {n}</li>)}</ol>
    {step===0&&<><label className="wizard-file">Выбрать видео<input aria-label="Выбрать видео" className="v2-input" type="file" accept=".mp4,.mov,.webm,video/mp4,video/quicktime,video/webm" onChange={e=>{
      const chosen=e.currentTarget.files?.[0];
      if(!chosen)return;
      e.currentTarget.value="";
      const valid=validFile(chosen);
      setSelectionError(!valid);setSource(null);setFile(valid?chosen:null);setTargetKind("");setTargetId("");
    }}/></label>
    {file&&<p className="wizard-source-name">{file.name} · {(file.size/1048576).toFixed(2)} МиБ</p>}
    {selectionError&&<p role="alert">Выберите непустой файл MP4, MOV или WebM.</p>}
    {active&&!active.failed&&<video key={active.url} aria-label="Локальный предпросмотр видео" className="wizard-video"
      src={active.url} preload="metadata" playsInline controls onLoadedMetadata={e=>loaded(e.currentTarget,active.url)} onError={()=>failed(active.url)}/>}
    {pending&&<p role="status">Читаем метаданные на устройстве…</p>}
    {ready&&active?.metadata&&<p role="status">Видео проверено: {active.metadata.width}×{active.metadata.height} · {durationLabel(active.metadata.duration)}</p>}
    {active?.failed&&<p role="alert">Не удалось открыть видео. Формат или кодек не поддерживается браузером, либо файл повреждён.</p>}
    <p className="secondary">Предпросмотр и метаданные остаются на устройстве. Видео не загружается на сервер.</p></>}
    {step===1&&<fieldset className="wizard-mode"><legend>Как обработать видео?</legend>{modes.map(m=><label key={m.id}><input type="radio" name="project-mode" checked={mode===m.id} onChange={()=>setMode(m.id)}/><span><strong>{m.label}</strong><small>{m.detail}</small></span></label>)}</fieldset>}
    {step===2&&<><h3>Локальный черновик</h3><p>{file?.name} · {modes.find(m=>m.id===mode)?.label}</p>
      {active?.metadata&&<p>{active.metadata.width}×{active.metadata.height} · {durationLabel(active.metadata.duration)}</p>}{/* source metadata confirmed before entering this step */}<p className="secondary">Файл выбран на этом устройстве.</p>
      <fieldset className="wizard-mode"><legend>Где обработать видео?</legend>
        {(Object.keys(targetLabels) as TargetKind[]).map(kind=><label key={kind}><input type="radio" name="source-target-kind" checked={targetKind===kind} onChange={()=>chooseTarget(kind)}/><span><strong>{targetLabels[kind]}</strong><small>{kind==="desktop"?"На компьютере владельца":kind==="remote"?"Только явно выбранный узел; без автоматической передачи":"На самом телефоне, при наличии поддерживаемого исполнителя"}</small></span></label>)}
      </fieldset>
      {inventory.isFetching&&<p role="status">Проверяем список исполнителей…</p>}
      {(inventory.isError||(!inventory.isFetching&&inventory.data?.schema_version!==1))&&<p role="alert">Список исполнителей недоступен. <button type="button" onClick={()=>void inventory.refetch()}>Повторить</button></p>}
      {inventoryValid&&targetKind&&<div className="wizard-mode">
        {available.length?<label>Конкретный исполнитель<select aria-label="Конкретный исполнитель" value={selected?.target_id??""} onChange={e=>setTargetId(e.target.value)}>
          <option value="">Не выбран</option>{available.map(t=><option key={t.target_id} value={t.target_id}>{t.target_id} · {t.platform}</option>)}
        </select></label>:<p role="status">Нет подтверждённых исполнителей этого типа.</p>}
        {selected&&<p>Выбран: {selected.target_id}. Наличие файла на исполнителе ещё не проверено.</p>}
        {!inventory.data?.execution_enabled&&<p className="secondary">Запуск обработки на исполнителях пока выключен.</p>}
      </div>}
      <p className="secondary">Импорт пока недоступен. Выбор исполнителя — только черновик, не перенос файла. Черновик существует только до выхода или перезагрузки.</p>
      <button className="v2-primary" disabled type="button">Начать обработку</button></>}
    <div className="wizard-actions">
      <button className="v2-button" type="button" onClick={()=>step?setStep(s=>s-1):onClose()}>{step?"Назад":"Отменить"}</button>
      {step<2?<button className="v2-primary" disabled={!ready} type="button" onClick={()=>{if(ready)setStep(s=>s+1);}}>Продолжить</button>:
        <button className="v2-button" type="button" onClick={onClose}>Закрыть черновик</button>}
    </div>
  </section>;
}
