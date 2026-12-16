import {useEffect,useRef,useState} from "react";
import {useQueryClient} from "@tanstack/react-query";
import {api,ApiResponseError} from "../api/client";
import {localIntakeKey,useLocalIntake,LocalIntakeCard} from "./LocalIntakeCard";
import {localLibraryKey,useLocalLibrary} from "./LocalLibrary";
import {navigate} from "../lib/route";

// Browser preview is optional; the explicit local admission verifies the file.
// A browser decode result is not a trusted file/codec integrity check.
type VideoMetadata={width:number;height:number;duration:number};
type LocalSource={file:File;url:string;metadata:VideoMetadata|null;status:"loading"|"ready"|"timeout"|"unsupported"};
const validFile=(file:File)=>file.size>0&&file.name.length<=240&&!/[\u0000-\u001f\u007f]/.test(file.name)&&/\.(mp4|mov|webm)$/i.test(file.name);
function durationLabel(seconds:number){
  const n=Math.floor(seconds),h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=n%60;
  return (h?h+":":"")+String(m).padStart(2,"0")+":"+String(s).padStart(2,"0");
}
export function ProjectWizard({onClose}:{onClose:()=>void}){
  const [file,setFile]=useState<File|null>(null);
  const intake=useLocalIntake(),qc=useQueryClient();
  const controller=useRef<AbortController|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState<string|null>(null);
  const intakeEnabled=intake.data?.enabled===true&&!intake.isError;
  const library=useLocalLibrary(intakeEnabled);
  const libraryMode=Array.isArray(library.data);
  const enabled=intakeEnabled&&library.isSuccess&&!library.isError;
  const saved=enabled&&!libraryMode&&!!intake.data?.source_id;
  const requestId=useRef<string|null>(null);
  function finishLibrary(){
    void qc.invalidateQueries({queryKey:localLibraryKey});
    setFile(null);setSource(null);
    navigate({name:"sources"},true);
  }
  async function recover(){
    if(!libraryMode||!requestId.current){const r=await intake.refetch();if(r.isSuccess&&r.data.enabled)setError(null);return;}
    try{
      const matches=await api.localLibrary(requestId.current);
      if(matches?.length===1&&matches[0].source_id){finishLibrary();return;}
      if(matches?.length===0)setError(null);
    }catch{setError("Не удалось подтвердить состояние импорта. Повторите проверку.");}
  }
  useEffect(()=>()=>controller.current?.abort(),[]);
  async function importFile(){
    if(!file||!enabled||saved||controller.current||error||file.size>(intake.data?.max_bytes??0))return;
    const c=new AbortController();controller.current=c;setBusy(true);
    try{
      const id=libraryMode?(requestId.current??=crypto.randomUUID()):crypto.randomUUID();
      const result=await api.admitLocalFile(file,id,c.signal);
      if(!result.enabled||!result.source_id||result.filename!==file.name||result.size_bytes!==file.size||!result.source_sha256||!result.preview_sha256)throw Error("import receipt mismatch");
      if(!c.signal.aborted){
        if(libraryMode)finishLibrary();
        else{qc.setQueryData(localIntakeKey,result);setFile(null);setSource(null);}
      }
    }catch(e){
      if(!c.signal.aborted)setError(e instanceof ApiResponseError&&e.status===422?
        "Не удалось проверить видео или создать совместимый предпросмотр.":e instanceof ApiResponseError&&e.status===507?
        "Недостаточно свободного места на компьютере.":"Добавление не подтверждено. Проверьте состояние перед повтором.");
    }finally{
      if(controller.current===c)controller.current=null;
      if(!c.signal.aborted)setBusy(false);
    }
  }
  const [source,setSource]=useState<LocalSource|null>(null),[selectionError,setSelectionError]=useState(false);
  useEffect(()=>{
    // Release the browser decoder and object URL while transferring the file.
    // Keep the File itself for admission and recovery; recreate preview on failure.
    if(!file||busy){setSource(null);return;}
    const url=URL.createObjectURL(file);
    setSource({file,url,metadata:null,status:"loading"});
    return ()=>URL.revokeObjectURL(url);
  },[file,busy]);
  const active=source?.file===file?source:null;
  useEffect(()=>{
    if(!active||active.status!=="loading")return;
    const url=active.url;
    const timer=window.setTimeout(()=>setSource(old=>old?.url===url&&old.status==="loading"?{...old,status:"timeout"}:old),15000);
    return ()=>window.clearTimeout(timer);
  },[active]);
  function loaded(video:HTMLVideoElement,url:string){
    const metadata={width:video.videoWidth,height:video.videoHeight,duration:video.duration};
    const valid=metadata.width>0&&metadata.height>0&&Number.isFinite(metadata.duration)&&metadata.duration>0;
    setSource(old=>old?.url===url?{...old,metadata:valid?metadata:null,status:valid?"ready":"unsupported"}:old);
  }
  function failed(url:string){
    setSource(old=>old?.url===url?{...old,metadata:null,status:"unsupported"}:old);
  }
  return <section className="v2-panel" aria-label="Добавление видео">
    <div className="wizard-heading"><h2>Добавить видео</h2><button className="v2-button" type="button" disabled={busy} onClick={onClose}>Закрыть</button></div>
    {saved&&intake.data?<LocalIntakeCard state={intake.data}/>:<>
    {intakeEnabled&&!library.isSuccess&&<p role="status">Проверяем доступность локального импорта… {library.isError&&<button onClick={()=>void library.refetch()}>Повторить</button>}</p>}
    {enabled?<p role="status">Тестовый импорт на этот компьютер. Выбирайте только синтетические видео. В облако файл не передаётся.</p>:
      <p role="status">Пока доступен только просмотр файла. Обработка собственных видео ещё не подключена.</p>}
    <label className="wizard-file wizard-file-picker"><span className="v2-button">{file?"Заменить видео":"Выбрать видео"}</span><input aria-label="Выбрать видео" type="file" disabled={busy||(libraryMode&&!!error)} accept=".mp4,.mov,.webm,video/mp4,video/quicktime,video/webm" onChange={e=>{
      const chosen=e.currentTarget.files?.[0];if(!chosen)return;
      e.currentTarget.value="";
      const valid=validFile(chosen);
      requestId.current=null;setSelectionError(!valid);setSource(null);setFile(valid?chosen:null);
    }}/></label>
    {file?<p className="wizard-source-name">Выбрано: {file.name} · {(file.size/1048576).toFixed(2)} МиБ</p>:<p className="secondary">Видео ещё не выбрано.</p>}
    {selectionError&&<p role="alert">Выберите непустой файл MP4, MOV или WebM.</p>}
    {!busy&&active&&active.status!=="unsupported"&&<video key={active.url} aria-label="Локальный предпросмотр видео" className="wizard-video"
      src={active.url} preload="metadata" playsInline controls onLoadedMetadata={e=>loaded(e.currentTarget,active.url)} onError={()=>failed(active.url)}/>}
    {!busy&&file&&(!active||active.status==="loading")&&<p role="status">Открываем предпросмотр…</p>}
    {!busy&&active?.status==="ready"&&active.metadata&&<p role="status">Предпросмотр доступен: {active.metadata.width}×{active.metadata.height} · {durationLabel(active.metadata.duration)}</p>}
    {!busy&&active?.status==="timeout"&&<p role="status">Предпросмотр загружается дольше обычного. Можно подождать или выбрать другое видео. Это не означает, что файл повреждён.</p>}
    {!busy&&active?.status==="unsupported"&&<p role="alert">Браузер не смог открыть предпросмотр. Сам файл не проверен. Можно выбрать другое видео.</p>}
    {enabled&&file&&file.size>(intake.data?.max_bytes??0)&&<p role="alert">Размер файла превышает 4 ГиБ.</p>}
    {enabled&&<><p className="secondary">Создаётся отдельная локальная копия и короткий предпросмотр. Исходный файл не изменяется.</p>
      <button type="button" className="v2-primary" disabled={!file||busy||!!error||file.size>(intake.data?.max_bytes??0)} onClick={()=>void importFile()}>Добавить на компьютер</button>
      {busy&&<p role="status">Копируем и проверяем видео…</p>}
      {error&&<p role="alert">{error} <button type="button" onClick={()=>void recover()}>Проверить состояние</button></p>}
    </>}
    {!enabled&&<p className="secondary">Файл остаётся на устройстве. После закрытия выбор не сохраняется.</p>}
    </>}
  </section>;
}
